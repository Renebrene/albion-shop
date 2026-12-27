"""FastAPI-приложение «Щит·Студия» (проект «Фотомонтаж»).

Архитектурные правила (в т.ч. для параллельной работы нескольких клиентов):
- всё состояние принадлежит экземпляру приложения (create_app) и сессиям;
- изменяющие операции одной сессии сериализуются её блокировкой, разные сессии
  работают параллельно;
- тяжёлые ресурсы ограничены семафорами (CPU-композит, инпейнт, ComfyUI);
- экспорт — stateless-операция по переданной спецификации {base, quad, params, fmt},
  а не по «последнему» состоянию сессии;
- ответы на невалидный ввод — 4xx с понятным JSON, без 500.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import shutil
import threading
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

import cv2
import numpy as np
from fastapi import APIRouter, Depends, FastAPI, File, HTTPException, Request, UploadFile
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, field_validator
from starlette.background import BackgroundTask
from starlette.concurrency import run_in_threadpool

from . import detect, history, pipeline, providers, workflows
from .comfy import ComfyUI
from .config import Settings
from .jobs import JobContext, JobService
from .logging_setup import (
    configure_logging,
    job_id_var,
    owner_var,
    request_id_var,
    sid_var,
)
from .maintenance import StorageManager
from .metrics import Metrics, gauge, gauge_family, process_rss_bytes
from .sessions import Session, SessionStore
from .storage import Storage

log = logging.getLogger("server")

ROOT = Path(__file__).resolve().parent.parent
WEB_DIR = ROOT / "web"
ALLOWED_FILES = frozenset(
    {"source.png", "cleaned.png", "replacement.png", "preview.jpg", "mask.png", "occluder.png"}
)
OWNER_RE = re.compile(r"^[0-9A-Za-z_.@-]{1,80}$")
JOB_TERMINAL = ("done", "error", "cancelled")
MAX_PRESETS = 20


# --------------------------------------------------------------------------- #
# Схемы запросов (Pydantic): невалидный JSON/числа/quad → 422, не 500
# --------------------------------------------------------------------------- #
class InpaintBody(BaseModel):
    mask: str
    # Защитная маска: пиксели под ней не меняются даже внутри маски удаления.
    protect: str | None = None
    dilate: int = Field(6, ge=0, le=40)
    engine: Literal["opencv", "lama"] = "opencv"


class PromptBody(BaseModel):
    prompt: str = Field(min_length=1, max_length=2000)
    mask: str | None = None
    protect: str | None = None
    dilate: int = Field(6, ge=0, le=40)
    steps: int = Field(24, ge=4, le=60)
    denoise: float = Field(0.85, ge=0.3, le=1.0)
    seed: int = Field(0, ge=0, le=0xFFFFFFFF)

    @field_validator("prompt")
    @classmethod
    def _prompt_not_blank(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("Пустой промт")
        return v


class ComposeParams(BaseModel):
    # По умолчанию переносится только яркость/освещение (color=0);
    # цветовая коррекция — осознанная опция монтажёра.
    color: float = Field(0, ge=0, le=100)
    light: float = Field(55, ge=0, le=100)
    grain: float = Field(30, ge=0, le=100)
    blur: float = Field(0.6, ge=0, le=8)
    feather: float = Field(6, ge=0, le=60)
    opacity: float = Field(100, ge=0, le=100)
    # Источник статистики цвета/света/зерна: внутри щита, вокруг или оба.
    stats: Literal["shield", "surround", "mix"] = "shield"


class HistoryGotoBody(BaseModel):
    index: int = Field(ge=0)


class PresetBody(BaseModel):
    name: str = Field(min_length=1, max_length=40)
    params: ComposeParams

    @field_validator("name")
    @classmethod
    def _valid_name(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("Пустое имя пресета")
        if any(ch in v for ch in ("/", "\\")) or any(ord(ch) < 32 for ch in v):
            raise ValueError("Имя пресета содержит недопустимые символы")
        return v


class ComposeBody(BaseModel):
    quad: list[list[float]]
    params: ComposeParams = ComposeParams()
    # Маска объектов перед щитом (провода, ветки) — остаются пиксели исходника.
    occluder: str | None = None

    @field_validator("quad")
    @classmethod
    def _valid_quad(cls, v: list[list[float]]) -> list[list[float]]:
        return pipeline.validate_quad(v)


class ExportBody(BaseModel):
    # Необязательные поля: если не переданы, экспорт использует последнюю
    # спецификацию сессии (quad/params/occluder), сохранённую compose.
    quad: list[list[float]] | None = None
    params: ComposeParams | None = None
    occluder: str | None = None
    fmt: Literal["png", "jpeg"] = "png"
    base: Literal["current", "source", "cleaned"] = "current"

    @field_validator("quad")
    @classmethod
    def _valid_quad(cls, v: list[list[float]] | None) -> list[list[float]] | None:
        return pipeline.validate_quad(v) if v is not None else None


class PinBody(BaseModel):
    pinned: bool = True


@dataclass
class AppServices:
    settings: Settings
    store: SessionStore
    storage: Storage
    maint: StorageManager
    jobs: JobService
    comfy: ComfyUI
    compose_sem: threading.BoundedSemaphore
    inpaint_sem: threading.BoundedSemaphore
    detect_sem: threading.BoundedSemaphore
    metrics: Metrics
    comfy_ready: bool | None = None


# --------------------------------------------------------------------------- #
# Вспомогательные функции
# --------------------------------------------------------------------------- #
def _bust(name: str) -> str:
    return f"{name}?t={int(time.time() * 1000)}"


def _validation_message(exc: RequestValidationError) -> str:
    errs = exc.errors()
    if not errs:
        return "Некорректные данные запроса"
    e = errs[0]
    if e.get("type") == "json_invalid":
        return "Некорректный JSON в теле запроса"
    ctx = e.get("ctx") or {}
    err = ctx.get("error")
    if isinstance(err, Exception) and str(err):
        return str(err)
    loc = ".".join(str(p) for p in e.get("loc", []) if p not in ("body", "query", "path"))
    msg = str(e.get("msg") or "Некорректные данные запроса")
    return f"{loc}: {msg}" if loc else msg


async def _acquire_async(lock: threading.RLock) -> None:
    """Неблокирующее для event loop получение threading-блокировки."""
    while not lock.acquire(blocking=False):
        await asyncio.sleep(0.02)


def _base_file(s: Session, base: str) -> Path:
    if base == "source":
        return s.dir / "source.png"
    cleaned = s.dir / "cleaned.png"
    if base == "cleaned":
        if not cleaned.is_file():
            raise HTTPException(409, "Очистка ещё не выполнялась")
        return cleaned
    return cleaned if cleaned.is_file() else s.dir / "source.png"


def resolve_owner(request: Request, settings: Settings) -> str:
    """Владелец запроса до появления аутентификации (этап 5).

    Заголовок `X-Owner` (или `?owner=`, нужен EventSource) разделяет клиентов
    в локальном режиме; это не граница безопасности, а основа для будущей
    аутентификации. Некорректное значение игнорируется.
    """
    raw = request.headers.get("x-owner") or request.query_params.get("owner")
    if raw and OWNER_RE.match(raw):
        return raw
    return settings.STUDIO_DEFAULT_OWNER


_ROUTE_S = re.compile(r"^(/api(?:/v1)?)/s/([^/]+)(/.*)?$")
_ROUTE_JOB = re.compile(r"^(/api(?:/v1)?)/jobs/([^/]+)(/.*)?$")
_ROUTE_FILE = re.compile(r"^/files/([^/]+)/([^/]+)$")


def _route_label(request: Request) -> str:
    """Шаблон маршрута для метрик (без sid/job_id/имени пресета)."""
    path = request.url.path
    route = request.scope.get("route")
    route_path = getattr(route, "path", None) if route is not None else None
    if route_path and "{rest:path}" in str(route_path):
        return "/api/{rest:path}"
    m = _ROUTE_S.match(path)
    if m:
        prefix, _sid, rest = m.groups()
        if rest and rest.startswith("/presets/") and rest != "/presets/":
            rest = "/presets/{name}"
        return f"{prefix}/s/{{sid}}{rest or ''}"
    m = _ROUTE_JOB.match(path)
    if m:
        return f"{m.group(1)}/jobs/{{job_id}}{m.group(3) or ''}"
    if _ROUTE_FILE.match(path):
        return "/files/{sid}/{name}"
    prefix = "/api/v1" if path == "/api/v1" or path.startswith("/api/v1/") else None
    if prefix is None and (path == "/api" or path.startswith("/api/")):
        prefix = "/api"
    if prefix is not None:
        rest = path[len(prefix) :] or "/"
        return prefix + rest
    if route_path:
        return str(route_path)
    if route is not None:
        return "<static>"
    return "<unmatched>"


def _file_url(s: Session, name: str) -> str | None:
    if not (s.dir / name).is_file():
        return None
    return f"/files/{s.sid}/" + _bust(name)


def _session_state(s: Session, hist: dict[str, Any] | None = None) -> dict[str, Any]:
    return {
        "sid": s.sid,
        "owner": s.owner,
        "created_at": s.created_at,
        "updated_at": s.updated_at,
        "pinned": s.pinned,
        "quad": s.quad,
        "params": s.params,
        "presets": {k: dict(v) for k, v in s.presets.items()},
        "files": {
            name: _file_url(s, name)
            for name in (
                "source.png",
                "replacement.png",
                "cleaned.png",
                "preview.jpg",
                "mask.png",
                "occluder.png",
            )
        },
        "history": hist,
    }


def _progress(ctx: JobContext | None, percent: float, stage: str) -> None:
    if ctx is not None:
        ctx.progress(percent, stage)


def _read_upload(file: UploadFile, settings: Settings) -> bytes:
    """Потоковое чтение загрузки с жёстким лимитом (без чтения всего файла в память)."""
    limit = settings.max_upload_bytes
    buf = bytearray()
    while True:
        chunk = file.file.read(1024 * 1024)
        if not chunk:
            break
        buf.extend(chunk)
        if len(buf) > limit:
            raise HTTPException(413, f"Файл больше {settings.STUDIO_MAX_UPLOAD_MB} МБ")
    if not buf:
        raise HTTPException(422, "Пустой файл")
    return bytes(buf)


# --------------------------------------------------------------------------- #
# Маршруты API
# --------------------------------------------------------------------------- #
def build_router(svc: AppServices) -> APIRouter:
    settings = svc.settings
    store = svc.store
    storage = svc.storage
    router = APIRouter()

    def owner_of(request: Request) -> str:
        return resolve_owner(request, settings)

    def job_or_404(job_id: str, owner: str) -> dict[str, Any]:
        job = storage.get_job(job_id)
        if job is None or job["owner_id"] != owner:
            raise HTTPException(404, "Задача не найдена")
        return job

    def job_payload(job: dict[str, Any]) -> dict[str, Any]:
        out = dict(job)
        position = 0
        if job["status"] == "queued":
            active = [
                j
                for j in storage.list_jobs(limit=500)
                if j["kind"] == job["kind"] and j["status"] in ("queued", "running")
            ]
            active.sort(key=lambda j: (j["created_at"], j["id"]))
            ids = [j["id"] for j in active]
            if job["id"] in ids:
                position = ids.index(job["id"]) + 1
        out["queue_position"] = position
        return out

    def resolve_occluder(s: Session, raw: str | None, shape: tuple[int, ...]) -> np.ndarray | None:
        """Окклюдер в трёх состояниях.

        - строка маски: применить и сохранить в сессии (occluder.png);
        - пустая строка: очистить сохранённый окклюдер;
        - None: использовать сохранённую спецификацию сессии.
        """
        path = s.dir / "occluder.png"
        if raw == "":
            path.unlink(missing_ok=True)
            return None
        if raw:
            occ = pipeline.decode_mask(raw, shape)
            pipeline.imwrite(path, occ)
            return occ
        if path.is_file():
            occ = pipeline.imread(path)
            if occ.ndim == 3:
                occ = cv2.cvtColor(occ, cv2.COLOR_BGR2GRAY)
            if occ.shape[:2] != tuple(shape[:2]):
                occ = cv2.resize(
                    occ, (int(shape[1]), int(shape[0])), interpolation=cv2.INTER_NEAREST
                )
            return occ
        return None

    @router.get("/caps")
    async def api_caps(force: int = 0) -> dict[str, Any]:
        lama = await run_in_threadpool(pipeline.lama_status)
        cuda = await run_in_threadpool(pipeline.cuda_ready)
        comfy_ok = await svc.comfy.alive(force=bool(force))
        svc.comfy_ready = comfy_ok
        model = None
        if comfy_ok:
            try:
                model = await svc.comfy.pick_model()
            except Exception:
                model = None
        return {
            "lama": lama["ready"],
            "lama_installed": lama["installed"],
            "lama_weights": lama["weights"],
            "cuda": cuda,
            "comfyui": comfy_ok,
            "comfyui_model": model,
            "comfyui_url": svc.comfy.url,
            "workflow": svc.comfy.workflow.name,
            "workflows": workflows.describe(svc.comfy.workflows),
            "engines": providers.engines(),
            "shield": detect.status(
                settings.STUDIO_SHIELD_MODEL,
                engine=settings.STUDIO_SHIELD_ENGINE,
                conf=settings.STUDIO_SHIELD_CONF,
            ),
        }

    @router.post("/s")
    def api_create(file: UploadFile = File(...), owner: str = Depends(owner_of)) -> dict[str, Any]:
        raw = _read_upload(file, settings)
        svc.maint.ensure_capacity()
        s = store.create(owner)
        try:
            w, h = pipeline.save_upload(
                raw,
                s.dir / "source.png",
                max_side=settings.STUDIO_MAX_SIDE,
                max_pixels=settings.STUDIO_MAX_PIXELS,
            )
        except pipeline.ImageValidationError as exc:
            store.discard(s.sid)
            raise HTTPException(422, str(exc)) from exc
        except Exception as exc:
            store.discard(s.sid)
            log.exception("Не удалось сохранить исходное изображение")
            raise HTTPException(422, "Это не изображение или формат не поддерживается") from exc
        s.params = dict(pipeline.DEFAULT_PARAMS)
        store.save_state(s)
        return {
            "sid": s.sid,
            "width": w,
            "height": h,
            "dir": s.sid,
            "url": f"/files/{s.sid}/" + _bust("source.png"),
        }

    @router.post("/s/{sid}/repl")
    def api_repl(
        sid: str, file: UploadFile = File(...), owner: str = Depends(owner_of)
    ) -> dict[str, Any]:
        s = store.get(sid, owner)
        raw = _read_upload(file, settings)
        with s.lock:
            try:
                w, h = pipeline.save_upload(
                    raw,
                    s.dir / "replacement.png",
                    max_side=settings.STUDIO_MAX_SIDE,
                    max_pixels=settings.STUDIO_MAX_PIXELS,
                )
            except pipeline.ImageValidationError as exc:
                raise HTTPException(422, str(exc)) from exc
            store.touch(s)
        return {"width": w, "height": h, "url": f"/files/{sid}/" + _bust("replacement.png")}

    def run_inpaint(s: Session, body: InpaintBody, ctx: JobContext | None = None) -> dict[str, Any]:
        _progress(ctx, 10, "чтение изображения")
        with s.lock:
            base = pipeline.imread(s.base_path())
            mask = pipeline.decode_mask(body.mask, base.shape)
            mask = pipeline.dilate_mask(mask, body.dilate)
            if body.protect:
                protect = pipeline.decode_mask(body.protect, base.shape)
                mask[protect > 127] = 0
            if not mask.any():
                raise HTTPException(
                    422,
                    "Маска пуста после защитного слоя — уменьшите защиту"
                    if body.protect
                    else "Маска пуста — закрасьте то, что нужно убрать",
                )
            _progress(ctx, 30, f"удаление объектов ({body.engine})")
            t0 = time.perf_counter()
            with svc.inpaint_sem:
                out, used, note = providers.get(body.engine).inpaint(
                    base, mask, lama_side=settings.STUDIO_LAMA_SIDE
                )
            ms = int((time.perf_counter() - t0) * 1000)
            if ctx is not None and ctx.cancelled():
                raise RuntimeError("Задача отменена")
            _progress(ctx, 90, "сохранение результата")
            pipeline.imwrite(s.dir / "mask.png", mask)
            summary = history.apply_image(
                s, out, engine=used, note=note, ms=ms, limit=settings.STUDIO_HISTORY_LIMIT
            )
            entries = history.public_state(s)["entries"]
            store.touch(s)
        return {
            "url": f"/files/{s.sid}/" + _bust("cleaned.png"),
            "ms": ms,
            "engine": used,
            "note": note,
            **summary,
            "entries": entries,
        }

    @router.post("/s/{sid}/inpaint")
    def api_inpaint(sid: str, body: InpaintBody, owner: str = Depends(owner_of)) -> dict[str, Any]:
        return run_inpaint(store.get(sid, owner), body)

    async def run_prompt(
        s: Session, body: PromptBody, ctx: JobContext | None = None
    ) -> dict[str, Any]:
        if body.protect and not body.mask:
            raise HTTPException(422, "Защитная маска требует основной маски")
        if not await svc.comfy.alive():
            raise HTTPException(
                503,
                "ComfyUI не подключён. Запустите ComfyUI и задайте COMFYUI_URL. "
                "Режим маски работает без него.",
            )
        await _acquire_async(s.lock)
        try:
            _progress(ctx, 10, "подготовка")

            def prepare() -> tuple[bytes, bytes | None, np.ndarray | None]:
                bp = s.base_path()
                base_png = bp.read_bytes()
                mask_png: bytes | None = None
                mask_arr: np.ndarray | None = None
                if body.mask:
                    base = pipeline.imread(bp)
                    mask = pipeline.decode_mask(body.mask, base.shape)
                    mask = pipeline.dilate_mask(mask, body.dilate)
                    if body.protect:
                        protect = pipeline.decode_mask(body.protect, base.shape)
                        mask[protect > 127] = 0
                        if not mask.any():
                            raise HTTPException(
                                422, "Маска пуста после защитного слоя — уменьшите защиту"
                            )
                    if mask.any():
                        mask_arr = mask
                        ok, buf = cv2.imencode(".png", mask)
                        if not ok:
                            raise ValueError("Не удалось закодировать маску")
                        mask_png = buf.tobytes()
                return base_png, mask_png, mask_arr

            base_png, mask_png, mask_arr = await run_in_threadpool(prepare)
            t0 = time.perf_counter()
            _progress(ctx, 30, "генерация ComfyUI")
            try:
                result = await svc.comfy.generate(
                    base_png,
                    mask_png,
                    body.prompt,
                    body.steps,
                    body.denoise,
                    body.seed,
                    timeout=settings.COMFYUI_TIMEOUT,
                )
            except TimeoutError as exc:
                raise HTTPException(504, str(exc)) from exc
            except HTTPException:
                raise
            except Exception as exc:
                raise HTTPException(502, f"ComfyUI: {exc}") from exc
            ms = int((time.perf_counter() - t0) * 1000)
            if ctx is not None and ctx.cancelled():
                raise RuntimeError("Задача отменена")
            _progress(ctx, 85, "постобработка")
            note = None if mask_arr is not None else "Без маски кадр перерисован целиком"

            def commit() -> tuple[int, int, dict[str, Any], list[dict[str, Any]]]:
                try:
                    img = pipeline.load_image_bgr(
                        result,
                        max_side=settings.STUDIO_MAX_SIDE,
                        max_pixels=settings.STUDIO_MAX_PIXELS,
                    )
                except pipeline.ImageValidationError as exc:
                    raise HTTPException(
                        502, f"ComfyUI вернул некорректное изображение: {exc}"
                    ) from exc
                base = pipeline.imread(s.base_path())
                if img.shape != base.shape:
                    # Модель могла работать в своём разрешении — возвращаем к базе.
                    img = cv2.resize(
                        img, (base.shape[1], base.shape[0]), interpolation=cv2.INTER_AREA
                    )
                if mask_arr is not None:
                    # Гарантия: вне маски пиксели исходника не меняются.
                    img = pipeline.composite_by_mask(base, img, mask_arr)
                if mask_arr is not None:
                    pipeline.imwrite(s.dir / "mask.png", mask_arr)
                summary = history.apply_image(
                    s, img, engine="comfyui", note=note, ms=ms, limit=settings.STUDIO_HISTORY_LIMIT
                )
                entries = history.public_state(s)["entries"]
                store.touch(s)
                return int(img.shape[1]), int(img.shape[0]), summary, entries

            w, h, summary, entries = await run_in_threadpool(commit)
            return {
                "url": f"/files/{s.sid}/" + _bust("cleaned.png"),
                "ms": ms,
                "width": w,
                "height": h,
                "engine": "comfyui",
                "note": note,
                **summary,
                "entries": entries,
            }
        finally:
            s.lock.release()

    @router.post("/s/{sid}/inpaint-prompt")
    async def api_inpaint_prompt(
        sid: str, body: PromptBody, owner: str = Depends(owner_of)
    ) -> dict[str, Any]:
        return await run_prompt(store.get(sid, owner), body)

    @router.post("/s/{sid}/detect-shield")
    async def api_detect_shield(sid: str, owner: str = Depends(owner_of)) -> dict[str, Any]:
        s = store.get(sid, owner)
        src = s.base_path()
        if not src.is_file():
            raise HTTPException(404, "Исходное фото сессии не найдено")

        def run() -> dict[str, Any]:
            img = pipeline.imread(src)
            with svc.detect_sem:
                return detect.detect_shield(
                    img,
                    model_path=settings.STUDIO_SHIELD_MODEL,
                    engine=settings.STUDIO_SHIELD_ENGINE,
                    conf=settings.STUDIO_SHIELD_CONF,
                )

        try:
            res = await run_in_threadpool(run)
        except detect.DetectorError as exc:
            raise HTTPException(503, str(exc)) from exc
        cands = [
            {"quad": c["quad"], "score": c["score"], "label": c["label"]} for c in res["candidates"]
        ]
        top = cands[0] if cands else None
        return {
            "found": top is not None,
            "quad": top["quad"] if top else None,
            "score": top["score"] if top else 0.0,
            "label": top["label"] if top else None,
            "candidates": cands,
            "engine": res["engine"],
            "ms": int(res["ms"]),
            "note": res["note"],
        }

    @router.post("/s/{sid}/detect-frame")
    async def api_detect_frame(sid: str, owner: str = Depends(owner_of)) -> dict[str, Any]:
        s = store.get(sid, owner)
        src = s.base_path()
        if not src.is_file():
            raise HTTPException(404, "Исходное фото сессии не найдено")

        def run() -> dict[str, Any]:
            img = pipeline.imread(src)
            return detect.detect_frame_quad(img)

        res = await run_in_threadpool(run)
        cands = [
            {"quad": c["quad"], "score": c["score"], "label": c["label"]} for c in res["candidates"]
        ]
        top = cands[0] if cands else None
        return {
            "found": top is not None,
            "quad": top["quad"] if top else None,
            "score": top["score"] if top else 0.0,
            "label": top["label"] if top else None,
            "candidates": cands,
            "engine": res["engine"],
            "ms": int(res["ms"]),
            "note": res.get("note"),
        }

    @router.post("/s/{sid}/compose")
    def api_compose(sid: str, body: ComposeBody, owner: str = Depends(owner_of)) -> dict[str, Any]:
        s = store.get(sid, owner)
        params = body.params.model_dump()
        with s.lock:
            rp = s.dir / "replacement.png"
            if not rp.is_file():
                raise HTTPException(409, "Сначала загрузите фото для замены")
            base = pipeline.imread(s.base_path())
            repl = pipeline.imread(rp)
            occluder = resolve_occluder(s, body.occluder, base.shape)
            t0 = time.perf_counter()
            with svc.compose_sem:
                try:
                    out = pipeline.compose_preview(
                        base,
                        repl,
                        body.quad,
                        params,
                        settings.STUDIO_PREVIEW,
                        occluder=occluder,
                    )
                except ValueError as exc:
                    raise HTTPException(422, str(exc)) from exc
            pipeline.imwrite(s.dir / "preview.jpg", out, [cv2.IMWRITE_JPEG_QUALITY, 88])
            s.quad = body.quad
            s.params = params
            store.save_state(s)
        return {
            "url": f"/files/{sid}/" + _bust("preview.jpg"),
            "ms": int((time.perf_counter() - t0) * 1000),
        }

    @router.post("/s/{sid}/export")
    def api_export(sid: str, body: ExportBody, owner: str = Depends(owner_of)) -> FileResponse:
        s = store.get(sid, owner)
        with s.lock:
            quad = body.quad if body.quad is not None else s.quad
            if quad is None:
                raise HTTPException(422, "Сначала задайте углы щита")
            params = (
                body.params.model_dump()
                if body.params is not None
                else (s.params or dict(pipeline.DEFAULT_PARAMS))
            )
            rp = s.dir / "replacement.png"
            if not rp.is_file():
                raise HTTPException(409, "Сначала загрузите фото для замены")
            base = pipeline.imread(_base_file(s, body.base))
            repl = pipeline.imread(rp)
            occluder = resolve_occluder(s, body.occluder, base.shape)
            t0 = time.perf_counter()
            with svc.compose_sem:
                try:
                    out = pipeline.compose(base, repl, quad, params, scale=1.0, occluder=occluder)
                except ValueError as exc:
                    raise HTTPException(422, str(exc)) from exc
            ms = int((time.perf_counter() - t0) * 1000)
            exp_dir = s.dir / "exports"
            exp_dir.mkdir(exist_ok=True)
            ext = "jpg" if body.fmt == "jpeg" else "png"
            path = exp_dir / f"export_{uuid.uuid4().hex}.{ext}"
            enc = [cv2.IMWRITE_JPEG_QUALITY, 95] if body.fmt == "jpeg" else []
            pipeline.imwrite(path, out, enc)
        return FileResponse(
            path,
            filename=f"shield_{sid}.{ext}",
            media_type="image/jpeg" if body.fmt == "jpeg" else "image/png",
            headers={"X-Render-Ms": str(ms)},
            background=BackgroundTask(path.unlink, missing_ok=True),
        )

    @router.get("/s/{sid}/export-cleaned")
    def api_export_cleaned(sid: str, owner: str = Depends(owner_of)) -> FileResponse:
        s = store.get(sid, owner)
        p = s.dir / "cleaned.png"
        if not p.is_file():
            raise HTTPException(409, "Очистка ещё не выполнялась")
        return FileResponse(p, filename=f"cleaned_{sid}.png", media_type="image/png")

    @router.get("/s/{sid}/history")
    def api_history(sid: str, owner: str = Depends(owner_of)) -> dict[str, Any]:
        s = store.get(sid, owner)
        with s.lock:
            return history.public_state(s)

    def clean_state(s: Session, sid: str) -> dict[str, Any]:
        """Состояние таймлайна очистки + URL текущего cleaned.png."""
        pub = history.public_state(s)
        cleaned = int(pub["index"]) > 0
        return {
            **pub,
            "cleaned": cleaned,
            "url": f"/files/{sid}/" + _bust("cleaned.png") if cleaned else None,
        }

    @router.post("/s/{sid}/undo-clean")
    def api_undo_clean(sid: str, owner: str = Depends(owner_of)) -> dict[str, Any]:
        s = store.get(sid, owner)
        with s.lock:
            try:
                history.undo(s)
            except history.HistoryError as exc:
                raise HTTPException(409, str(exc)) from exc
            store.touch(s)
            return clean_state(s, sid)

    @router.post("/s/{sid}/redo-clean")
    def api_redo_clean(sid: str, owner: str = Depends(owner_of)) -> dict[str, Any]:
        s = store.get(sid, owner)
        with s.lock:
            try:
                history.redo(s)
            except history.HistoryError as exc:
                raise HTTPException(409, str(exc)) from exc
            store.touch(s)
            return clean_state(s, sid)

    @router.post("/s/{sid}/history/goto")
    def api_history_goto(
        sid: str, body: HistoryGotoBody, owner: str = Depends(owner_of)
    ) -> dict[str, Any]:
        """Переход к любому шагу таймлайна: 0 — исходник, N — шаг N."""
        s = store.get(sid, owner)
        with s.lock:
            try:
                history.goto(s, body.index)
            except history.HistoryError as exc:
                raise HTTPException(409, str(exc)) from exc
            store.touch(s)
            return clean_state(s, sid)

    # ---------------------------------------------------------------- #
    # Пресеты параметров композита (сохраняются в сессии)
    # ---------------------------------------------------------------- #
    def presets_copy(s: Session) -> dict[str, dict[str, Any]]:
        return {k: dict(v) for k, v in s.presets.items()}

    @router.get("/s/{sid}/presets")
    def api_presets(sid: str, owner: str = Depends(owner_of)) -> dict[str, Any]:
        s = store.get(sid, owner)
        with s.lock:
            return {"presets": presets_copy(s)}

    @router.post("/s/{sid}/presets")
    def api_save_preset(
        sid: str, body: PresetBody, owner: str = Depends(owner_of)
    ) -> dict[str, Any]:
        s = store.get(sid, owner)
        with s.lock:
            if body.name not in s.presets and len(s.presets) >= MAX_PRESETS:
                raise HTTPException(422, f"Слишком много пресетов (максимум {MAX_PRESETS})")
            s.presets[body.name] = body.params.model_dump()
            store.save_presets(s)
            return {"presets": presets_copy(s)}

    @router.delete("/s/{sid}/presets/{name}")
    def api_delete_preset(sid: str, name: str, owner: str = Depends(owner_of)) -> dict[str, Any]:
        s = store.get(sid, owner)
        with s.lock:
            if name not in s.presets:
                raise HTTPException(404, "Пресет не найден")
            del s.presets[name]
            store.save_presets(s)
            return {"presets": presets_copy(s)}

    # ---------------------------------------------------------------- #
    # Сессии: список, состояние, закрепление, удаление
    # ---------------------------------------------------------------- #
    @router.get("/sessions")
    def api_sessions(owner: str = Depends(owner_of)) -> dict[str, Any]:
        items = []
        for s in store.list(owner):
            with s.lock:
                hist = history.public_state(s)
            items.append(_session_state(s, hist))
        return {"owner": owner, "sessions": items}

    @router.get("/s/{sid}")
    def api_session(sid: str, owner: str = Depends(owner_of)) -> dict[str, Any]:
        s = store.get(sid, owner)
        with s.lock:
            hist = history.public_state(s)
        return _session_state(s, hist)

    @router.post("/s/{sid}/pin")
    def api_pin(sid: str, body: PinBody, owner: str = Depends(owner_of)) -> dict[str, Any]:
        s = store.get(sid, owner)
        store.set_pinned(s, body.pinned)
        return {"sid": sid, "pinned": s.pinned}

    @router.delete("/s/{sid}")
    def api_delete_session(sid: str, owner: str = Depends(owner_of)) -> dict[str, Any]:
        svc.maint.delete_session(sid, owner)
        return {"deleted": sid}

    # ---------------------------------------------------------------- #
    # Задачи: постановка, статус, отмена, SSE
    # ---------------------------------------------------------------- #
    @router.post("/s/{sid}/jobs/inpaint", status_code=202)
    async def api_job_inpaint(
        sid: str, body: InpaintBody, owner: str = Depends(owner_of)
    ) -> dict[str, Any]:
        s = store.get(sid, owner)

        def runner(ctx: JobContext) -> dict[str, Any]:
            job_id_var.set(ctx.job_id)
            sid_var.set(sid)
            return run_inpaint(s, body, ctx)

        return svc.jobs.submit(
            sid=sid, owner=owner, kind="inpaint", runner=runner, gpu=body.engine == "lama"
        )

    @router.post("/s/{sid}/jobs/inpaint-prompt", status_code=202)
    async def api_job_prompt(
        sid: str, body: PromptBody, owner: str = Depends(owner_of)
    ) -> dict[str, Any]:
        s = store.get(sid, owner)

        async def runner(ctx: JobContext) -> dict[str, Any]:
            job_id_var.set(ctx.job_id)
            sid_var.set(sid)
            return await run_prompt(s, body, ctx)

        return svc.jobs.submit(sid=sid, owner=owner, kind="prompt", runner=runner, gpu=True)

    @router.get("/s/{sid}/jobs")
    def api_session_jobs(sid: str, owner: str = Depends(owner_of)) -> dict[str, Any]:
        store.get(sid, owner)
        return {"jobs": storage.list_jobs(sid)}

    @router.get("/jobs/{job_id}")
    def api_job(job_id: str, owner: str = Depends(owner_of)) -> dict[str, Any]:
        return job_payload(job_or_404(job_id, owner))

    @router.post("/jobs/{job_id}/cancel")
    def api_job_cancel(job_id: str, owner: str = Depends(owner_of)) -> dict[str, Any]:
        job_or_404(job_id, owner)
        job = svc.jobs.cancel(job_id)
        assert job is not None
        return job_payload(job)

    @router.get("/jobs/{job_id}/events")
    async def api_job_events(job_id: str, owner: str = Depends(owner_of)) -> StreamingResponse:
        job_or_404(job_id, owner)

        async def events() -> AsyncIterator[str]:
            last: str | None = None
            while True:
                job = storage.get_job(job_id)
                if job is None:
                    break
                payload = job_payload(job)
                payload = {
                    k: payload[k]
                    for k in (
                        "id",
                        "status",
                        "progress",
                        "stage",
                        "error",
                        "result",
                        "queue_position",
                    )
                }
                text = json.dumps(payload, ensure_ascii=False)
                if text != last:
                    yield f"event: status\ndata: {text}\n\n"
                    last = text
                if job["status"] in JOB_TERMINAL:
                    break
                await asyncio.sleep(0.5)

        return StreamingResponse(
            events(), media_type="text/event-stream", headers={"Cache-Control": "no-store"}
        )

    # ---------------------------------------------------------------- #
    # Система: хранилище, очистка
    # ---------------------------------------------------------------- #
    @router.get("/system/storage")
    def api_storage(owner: str = Depends(owner_of)) -> dict[str, Any]:
        usage = svc.maint.usage()
        usage["owner"] = owner
        return usage

    @router.post("/system/cleanup")
    def api_cleanup(owner: str = Depends(owner_of)) -> dict[str, Any]:
        result = svc.maint.cleanup()
        result["owner"] = owner
        return result

    return router


def build_files_router(svc: AppServices) -> APIRouter:
    store = svc.store
    router = APIRouter()

    def owner_of(request: Request) -> str:
        return resolve_owner(request, svc.settings)

    @router.get("/files/{sid}/{name}")
    def api_files(sid: str, name: str, owner: str = Depends(owner_of)) -> FileResponse:
        s = store.get(sid, owner)
        if name not in ALLOWED_FILES:
            raise HTTPException(404, "Нет такого файла")
        p = s.dir / name
        if not p.is_file():
            raise HTTPException(404, "Файл ещё не создан")
        mt = "image/jpeg" if name.endswith(".jpg") else "image/png"
        return FileResponse(p, media_type=mt, headers={"Cache-Control": "no-store"})

    return router


# --------------------------------------------------------------------------- #
# Фабрика приложения
# --------------------------------------------------------------------------- #
def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or Settings()
    configure_logging(settings.STUDIO_LOG_LEVEL)

    settings.STUDIO_TEMP.mkdir(parents=True, exist_ok=True)
    storage = Storage(settings.db_path)
    store = SessionStore(
        settings.STUDIO_TEMP, default_owner=settings.STUDIO_DEFAULT_OWNER, storage=storage
    )
    maint = StorageManager(settings=settings, store=store)
    jobs = JobService(storage, settings)
    registry = workflows.load_registry(settings.COMFYUI_WORKFLOWS_DIR)
    comfy = ComfyUI(
        url=settings.COMFYUI_URL,
        checkpoint=settings.COMFYUI_CHECKPOINT,
        negative=settings.COMFYUI_NEGATIVE,
        timeout=settings.COMFYUI_TIMEOUT,
        concurrency=settings.STUDIO_COMFY_CONCURRENCY,
        workflow=workflows.get(settings.COMFYUI_WORKFLOW, registry),
        workflows=registry,
    )
    metrics = Metrics()
    svc = AppServices(
        settings=settings,
        store=store,
        storage=storage,
        maint=maint,
        jobs=jobs,
        comfy=comfy,
        compose_sem=threading.BoundedSemaphore(settings.STUDIO_COMPOSE_CONCURRENCY),
        inpaint_sem=threading.BoundedSemaphore(settings.STUDIO_INPAINT_CONCURRENCY),
        detect_sem=threading.BoundedSemaphore(settings.STUDIO_SHIELD_CONCURRENCY),
        metrics=metrics,
    )

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        jobs.start()
        stop = asyncio.Event()

        async def maintenance_loop() -> None:
            while not stop.is_set():
                try:
                    await run_in_threadpool(maint.cleanup)
                except Exception:
                    log.exception("Очистка хранилища не удалась")
                try:
                    await asyncio.wait_for(stop.wait(), timeout=3600)
                except TimeoutError:
                    continue

        task = asyncio.create_task(maintenance_loop())
        try:
            yield
        finally:
            stop.set()
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            await jobs.stop()
            storage.close()

    app = FastAPI(
        title="Фотомонтаж",
        description="Удаление объектов и замена рекламы на щите (Щит·Студия)",
        docs_url="/docs" if settings.STUDIO_ENABLE_DOCS else None,
        redoc_url=None,
        lifespan=lifespan,
    )
    app.state.services = svc

    router = build_router(svc)
    app.include_router(router, prefix="/api/v1")
    # Временные алиасы для клиентов v0.1 (убираются после перехода на /api/v1).
    app.include_router(router, prefix="/api")
    app.include_router(build_files_router(svc))

    @app.api_route("/api/{rest:path}", methods=["GET", "POST", "PUT", "PATCH", "DELETE"])
    async def api_not_found(rest: str) -> JSONResponse:
        # Неизвестные/удалённые маршруты API отвечают JSON-404, а не 405 от StaticFiles.
        return JSONResponse(status_code=404, content={"detail": "Метод API не найден"})

    @app.get("/healthz")
    async def healthz() -> dict[str, bool]:
        return {"ok": True}

    @app.get("/readyz")
    async def readyz() -> JSONResponse:
        db_ok = await run_in_threadpool(storage.ping)
        disk_ok = True
        try:
            probe = settings.STUDIO_TEMP / f".ready-{uuid.uuid4().hex}"
            probe.write_bytes(b"ok")
            probe.unlink()
        except OSError:
            disk_ok = False
        ready = db_ok and disk_ok
        return JSONResponse(
            status_code=200 if ready else 503,
            content={"ready": ready, "db": db_ok, "storage": disk_ok, "comfyui": svc.comfy_ready},
        )

    @app.get("/metrics", include_in_schema=False)
    async def prometheus_metrics() -> Response:
        """Prometheus text 0.0.4: HTTP-метрики + gauges хранилища/очереди/ресурсов."""

        def collect() -> list[str]:
            usage = svc.maint.usage()
            disk = shutil.disk_usage(settings.STUDIO_TEMP)
            job_rows = storage.job_counts()
            lama = pipeline.lama_status()
            gpu = pipeline.gpu_info()
            gauges: list[str] = [
                gauge(
                    "process_resident_memory_bytes",
                    "Текущий RSS процесса, байты.",
                    process_rss_bytes(),
                ),
                gauge(
                    "studio_storage_bytes",
                    "Занято каталогом сессий, байты.",
                    usage["total_bytes"],
                ),
                gauge(
                    "studio_storage_max_bytes",
                    "Квота каталога сессий, байты (0 — без квоты).",
                    usage["max_bytes"],
                ),
                gauge("studio_sessions", "Число сессий в хранилище.", usage["sessions"]),
                gauge(
                    "studio_disk_free_bytes",
                    "Свободно на ФС каталога сессий, байты.",
                    disk.free,
                ),
                gauge(
                    "studio_disk_total_bytes",
                    "Размер ФС каталога сессий, байты.",
                    disk.total,
                ),
                gauge(
                    "studio_disk_used_ratio",
                    "Доля занятого места ФС каталога сессий, 0..1.",
                    (disk.used / disk.total) if disk.total else 0.0,
                ),
                gauge(
                    "studio_lama_ready",
                    "LaMa установлена и веса на месте (1/0).",
                    1 if lama["ready"] else 0,
                ),
                gauge(
                    "studio_gpu_available",
                    "CUDA-устройство доступно (1/0).",
                    1 if gpu.get("available") else 0,
                ),
            ]
            gauges.extend(
                gauge_family(
                    "studio_jobs",
                    "Задачи по виду и статусу (queued/running/done/error/cancelled).",
                    [({"kind": kind, "status": status}, count) for kind, status, count in job_rows],
                )
            )
            active: dict[str, int] = {}
            for kind, status, count in job_rows:
                if status in ("queued", "running"):
                    active[kind] = active.get(kind, 0) + count
            gauges.extend(
                gauge_family(
                    "studio_job_queue_depth",
                    "Активные (queued + running) задачи по виду.",
                    [
                        ({"kind": kind}, active.get(kind, 0))
                        for kind in sorted({"inpaint", "prompt"} | set(active))
                    ],
                )
            )
            if gpu.get("available"):
                gauges.append(
                    gauge(
                        "studio_gpu_memory_used_bytes",
                        "Занято памяти GPU (torch), байты.",
                        gpu["used_bytes"],
                    )
                )
                gauges.append(
                    gauge(
                        "studio_gpu_memory_total_bytes",
                        "Всего памяти GPU (torch), байты.",
                        gpu["total_bytes"],
                    )
                )
            if svc.comfy_ready is not None:
                gauges.append(
                    gauge(
                        "studio_comfyui_up",
                        "Последний известный статус ComfyUI (1/0).",
                        1 if svc.comfy_ready else 0,
                    )
                )
            return gauges

        gauge_lines = await run_in_threadpool(collect)
        return Response(
            content=metrics.render(gauge_lines),
            media_type="text/plain; version=0.0.4; charset=utf-8",
        )

    @app.middleware("http")
    async def body_limit_middleware(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        cl = request.headers.get("content-length")
        if cl is not None:
            try:
                length = int(cl)
            except ValueError:
                length = -1
            if length >= 0:
                path = request.url.path
                is_upload = request.method == "POST" and (
                    path in ("/api/v1/s", "/api/s") or path.endswith("/repl")
                )
                limit = (
                    settings.max_upload_bytes + 1024 * 1024
                    if is_upload
                    else settings.max_json_bytes
                )
                if length > limit:
                    detail = (
                        f"Файл больше {settings.STUDIO_MAX_UPLOAD_MB} МБ"
                        if is_upload
                        else "Слишком большой запрос"
                    )
                    return JSONResponse(status_code=413, content={"detail": detail})
        return await call_next(request)

    @app.middleware("http")
    async def observability_middleware(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        rid = request.headers.get("x-request-id") or uuid.uuid4().hex[:16]
        owner = resolve_owner(request, settings)
        request_id_var.set(rid)
        owner_var.set(owner)
        t0 = time.perf_counter()
        status = 500
        record = request.url.path != "/metrics"
        if record:
            svc.metrics.request_started()
        try:
            response = await call_next(request)
            status = response.status_code
            response.headers["X-Request-ID"] = rid
            return response
        finally:
            ms = (time.perf_counter() - t0) * 1000.0
            if record:
                label = _route_label(request)
                svc.metrics.request_finished(request.method, label, status, ms / 1000.0)
            log.info(
                "request",
                extra={
                    "method": request.method,
                    "path": request.url.path,
                    "status": status,
                    "ms": round(ms, 1),
                },
            )
            request_id_var.set(None)
            owner_var.set(None)

    @app.exception_handler(RequestValidationError)
    async def validation_error_handler(
        request: Request, exc: RequestValidationError
    ) -> JSONResponse:
        return JSONResponse(status_code=422, content={"detail": _validation_message(exc)})

    @app.exception_handler(pipeline.ImageValidationError)
    @app.exception_handler(pipeline.MaskError)
    @app.exception_handler(pipeline.QuadError)
    async def pipeline_input_error_handler(request: Request, exc: Exception) -> JSONResponse:
        return JSONResponse(status_code=422, content={"detail": str(exc)})

    @app.exception_handler(Exception)
    async def unhandled_error_handler(request: Request, exc: Exception) -> JSONResponse:
        log.exception("Необработанная ошибка на %s %s", request.method, request.url.path)
        return JSONResponse(status_code=500, content={"detail": "Внутренняя ошибка сервера"})

    app.mount("/", StaticFiles(directory=str(WEB_DIR), html=True), name="web")
    return app


app = create_app()
