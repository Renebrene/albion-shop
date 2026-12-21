"""Задачи (jobs) с прогрессом и отменой.

Долгие операции (удаление объектов, генерация ComfyUI) выполняются в фоне:
`POST` сразу возвращает `202 {job_id}`, клиент следит за статусом через
`GET /api/v1/jobs/{id}` или SSE `/events`, а отменить задачу можно
`POST /api/v1/jobs/{id}/cancel`.

Состояние задач хранится в SQLite и принадлежит владельцу сессии. После
рестарта незавершённые задачи помечаются ошибкой («прервано»), потому что
работающий поток/ComfyUI-запрос восстановить нельзя.

Отмена кооперативная: флаг выставляется, а исполнитель проверяет его между
этапами. Уже выполняющийся OpenCV-инпейнт или HTTP-запрос к ComfyUI не
прерывается посреди работы (это сломало бы общий GPU-слот), но результат
отменённой задачи не применяется к сессии.
"""

from __future__ import annotations

import asyncio
import inspect
import logging
import threading
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from starlette.concurrency import run_in_threadpool

from .config import Settings
from .storage import Storage

log = logging.getLogger(__name__)

ProgressFn = Callable[[float, str], None]
Runner = Callable[["JobContext"], dict[str, Any] | Awaitable[dict[str, Any]]]

TERMINAL = ("done", "error", "cancelled")


@dataclass
class JobContext:
    """То, что доступно исполнителю задачи: прогресс и флаг отмены."""

    job_id: str
    sid: str
    owner: str
    _cancel: threading.Event = field(repr=False)
    _progress: ProgressFn = field(repr=False)

    def cancelled(self) -> bool:
        return self._cancel.is_set()

    def progress(self, percent: float, stage: str = "") -> None:
        self._progress(max(0.0, min(100.0, float(percent))), stage)


class JobService:
    def __init__(self, storage: Storage, settings: Settings) -> None:
        self.storage = storage
        self.settings = settings
        self._tasks: dict[str, asyncio.Task[None]] = {}
        self._cancel_events: dict[str, threading.Event] = {}
        self._last_progress: dict[str, float] = {}
        self._sems: dict[str, asyncio.Semaphore] = {
            "inpaint": asyncio.Semaphore(settings.STUDIO_INPAINT_CONCURRENCY),
            "prompt": asyncio.Semaphore(settings.STUDIO_COMFY_CONCURRENCY),
        }
        # Один общий GPU-слот на процесс: LaMa и ComfyUI не должны работать
        # на видеокарте одновременно.
        self._gpu = asyncio.Semaphore(settings.STUDIO_GPU_CONCURRENCY)

    # ------------------------------------------------------------------ #
    # Жизненный цикл
    # ------------------------------------------------------------------ #
    def start(self) -> None:
        interrupted = self.storage.mark_interrupted_jobs()
        if interrupted:
            log.info("Помечено прерванных задач после рестарта: %d", interrupted)

    async def stop(self) -> None:
        tasks = list(self._tasks.values())
        for t in tasks:
            t.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._tasks.clear()
        self._cancel_events.clear()

    # ------------------------------------------------------------------ #
    # API сервиса (вызывается из event loop)
    # ------------------------------------------------------------------ #
    def submit(
        self, *, sid: str, owner: str, kind: str, runner: Runner, gpu: bool = False
    ) -> dict[str, Any]:
        job_id = uuid.uuid4().hex
        self.storage.create_job(job_id, sid, owner, kind)
        if gpu and self._gpu.locked():
            self.storage.update_job(job_id, stage="в очереди: ждёт GPU")
        elif self._sems.get(kind, asyncio.Semaphore(1)).locked():
            self.storage.update_job(job_id, stage="в очереди: ждёт слот")
        cancel = threading.Event()

        def progress(percent: float, stage: str) -> None:
            if cancel.is_set():
                return
            now = time.monotonic()
            if percent < 100 and now - self._last_progress.get(job_id, 0.0) < 0.2:
                return
            self._last_progress[job_id] = now
            self.storage.update_job(job_id, progress=percent, stage=stage)

        ctx = JobContext(job_id, sid, owner, cancel, progress)
        self._cancel_events[job_id] = cancel
        task = asyncio.create_task(self._run(job_id, kind, runner, ctx, gpu))
        self._tasks[job_id] = task
        task.add_done_callback(lambda _t: self._cleanup(job_id))
        job = self.storage.get_job(job_id)
        assert job is not None
        return job

    def cancel(self, job_id: str) -> dict[str, Any] | None:
        job = self.storage.get_job(job_id)
        if job is None:
            return None
        if job["status"] not in TERMINAL:
            ev = self._cancel_events.get(job_id)
            if ev is not None:
                ev.set()
            if job["status"] == "queued":
                self.storage.update_job(
                    job_id, status="cancelled", stage="отменено", finished_at=time.time()
                )
            else:
                self.storage.update_job(job_id, stage="отмена…")
        return self.storage.get_job(job_id)

    # ------------------------------------------------------------------ #
    # Исполнение
    # ------------------------------------------------------------------ #
    def _cleanup(self, job_id: str) -> None:
        self._tasks.pop(job_id, None)
        self._cancel_events.pop(job_id, None)
        self._last_progress.pop(job_id, None)

    async def _run(
        self, job_id: str, kind: str, runner: Runner, ctx: JobContext, gpu: bool = False
    ) -> None:
        sem = self._sems.get(kind, asyncio.Semaphore(1))
        try:
            if gpu and self._gpu.locked():
                self.storage.update_job(job_id, stage="в очереди: ждёт GPU")
            elif sem.locked():
                self.storage.update_job(job_id, stage="в очереди: ждёт слот")
            async with sem:
                if not gpu:
                    await self._execute(job_id, runner, ctx)
                    return
                if self._gpu.locked():
                    # Другой клиент уже занимает видеокарту (LaMa или ComfyUI):
                    # задача ждёт общей очереди, клиент видит сообщение.
                    self.storage.update_job(job_id, stage="в очереди: ждёт GPU")
                async with self._gpu:
                    await self._execute(job_id, runner, ctx)
        except asyncio.CancelledError:
            self.storage.update_job(
                job_id, status="cancelled", stage="остановлено", finished_at=time.time()
            )
            raise

    async def _execute(self, job_id: str, runner: Runner, ctx: JobContext) -> None:
        job = self.storage.get_job(job_id)
        if job is None or job["status"] in TERMINAL or ctx.cancelled():
            if job is not None and job["status"] == "queued":
                self.storage.update_job(
                    job_id, status="cancelled", stage="отменено", finished_at=time.time()
                )
            return
        self.storage.update_job(
            job_id,
            status="running",
            stage="выполняется",
            progress=5.0,
            started_at=time.time(),
        )
        try:
            if inspect.iscoroutinefunction(runner):
                result = await runner(ctx)
            else:
                result = await run_in_threadpool(runner, ctx)
        except Exception as exc:
            if ctx.cancelled():
                self.storage.update_job(
                    job_id,
                    status="cancelled",
                    stage="отменено",
                    finished_at=time.time(),
                )
                log.info("Задача %s отменена (исполнитель завершился)", job_id)
            else:
                log.exception("Задача %s завершилась ошибкой", job_id)
                self.storage.update_job(
                    job_id,
                    status="error",
                    error=str(exc) or exc.__class__.__name__,
                    stage="ошибка",
                    finished_at=time.time(),
                )
            return
        if ctx.cancelled():
            self.storage.update_job(
                job_id, status="cancelled", stage="отменено", finished_at=time.time()
            )
        else:
            self.storage.update_job(
                job_id,
                status="done",
                progress=100.0,
                stage="готово",
                result=result,
                finished_at=time.time(),
            )
