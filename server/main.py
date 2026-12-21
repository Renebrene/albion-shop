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
import logging
import threading
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

import cv2
import numpy as np
from fastapi import APIRouter, FastAPI, File, HTTPException, Request, UploadFile
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, field_validator
from starlette.background import BackgroundTask
from starlette.concurrency import run_in_threadpool

from . import history, pipeline
from .comfy import ComfyUI
from .config import Settings
from .sessions import Session, SessionStore

log = logging.getLogger("server")

ROOT = Path(__file__).resolve().parent.parent
WEB_DIR = ROOT / "web"
ALLOWED_FILES = frozenset(
    {"source.png", "cleaned.png", "replacement.png", "preview.jpg", "mask.png"}
)


# --------------------------------------------------------------------------- #
# Схемы запросов (Pydantic): невалидный JSON/числа/quad → 422, не 500
# --------------------------------------------------------------------------- #
class InpaintBody(BaseModel):
    mask: str
    dilate: int = Field(6, ge=0, le=40)
    engine: Literal["opencv", "lama"] = "opencv"


class PromptBody(BaseModel):
    prompt: str = Field(min_length=1, max_length=2000)
    mask: str | None = None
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
    color: float = Field(70, ge=0, le=100)
    light: float = Field(55, ge=0, le=100)
    grain: float = Field(30, ge=0, le=100)
    blur: float = Field(0.6, ge=0, le=8)
    feather: float = Field(6, ge=0, le=60)
    opacity: float = Field(100, ge=0, le=100)


class ComposeBody(BaseModel):
    quad: list[list[float]]
    params: ComposeParams = ComposeParams()

    @field_validator("quad")
    @classmethod
    def _valid_quad(cls, v: list[list[float]]) -> list[list[float]]:
        return pipeline.validate_quad(v)


class ExportBody(ComposeBody):
    fmt: Literal["png", "jpeg"] = "png"
    base: Literal["current", "source", "cleaned"] = "current"


@dataclass
class AppServices:
    settings: Settings
    store: SessionStore
    comfy: ComfyUI
    compose_sem: threading.BoundedSemaphore
    inpaint_sem: threading.BoundedSemaphore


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
    router = APIRouter()

    @router.get("/caps")
    async def api_caps(force: int = 0) -> dict[str, Any]:
        lama = await run_in_threadpool(pipeline.lama_status)
        cuda = await run_in_threadpool(pipeline.cuda_ready)
        comfy_ok = await svc.comfy.alive(force=bool(force))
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
        }

    @router.post("/s")
    def api_create(file: UploadFile = File(...)) -> dict[str, Any]:
        raw = _read_upload(file, settings)
        s = store.create()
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
        return {
            "sid": s.sid,
            "width": w,
            "height": h,
            "dir": s.sid,
            "url": f"/files/{s.sid}/" + _bust("source.png"),
        }

    @router.post("/s/{sid}/repl")
    def api_repl(sid: str, file: UploadFile = File(...)) -> dict[str, Any]:
        s = store.get(sid)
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
        return {"width": w, "height": h, "url": f"/files/{sid}/" + _bust("replacement.png")}

    @router.post("/s/{sid}/inpaint")
    def api_inpaint(sid: str, body: InpaintBody) -> dict[str, Any]:
        s = store.get(sid)
        with s.lock:
            base = pipeline.imread(s.base_path())
            mask = pipeline.decode_mask(body.mask, base.shape)
            mask = pipeline.dilate_mask(mask, body.dilate)
            if not mask.any():
                raise HTTPException(422, "Маска пуста — закрасьте то, что нужно убрать")
            t0 = time.perf_counter()
            with svc.inpaint_sem:
                out, used, note = pipeline.inpaint(
                    base, mask, body.engine, lama_side=settings.STUDIO_LAMA_SIDE
                )
            ms = int((time.perf_counter() - t0) * 1000)
            pipeline.imwrite(s.dir / "mask.png", mask)
            summary = history.apply_image(
                s, out, engine=used, note=note, ms=ms, limit=settings.STUDIO_HISTORY_LIMIT
            )
        return {
            "url": f"/files/{sid}/" + _bust("cleaned.png"),
            "ms": ms,
            "engine": used,
            "note": note,
            **summary,
        }

    @router.post("/s/{sid}/inpaint-prompt")
    async def api_inpaint_prompt(sid: str, body: PromptBody) -> dict[str, Any]:
        s = store.get(sid)
        if not await svc.comfy.alive():
            raise HTTPException(
                503,
                "ComfyUI не подключён. Запустите ComfyUI и задайте COMFYUI_URL. "
                "Режим маски работает без него.",
            )
        await _acquire_async(s.lock)
        try:

            def prepare() -> tuple[bytes, bytes | None, np.ndarray | None]:
                bp = s.base_path()
                base_png = bp.read_bytes()
                mask_png: bytes | None = None
                mask_arr: np.ndarray | None = None
                if body.mask:
                    base = pipeline.imread(bp)
                    mask = pipeline.decode_mask(body.mask, base.shape)
                    mask = pipeline.dilate_mask(mask, body.dilate)
                    if mask.any():
                        mask_arr = mask
                        ok, buf = cv2.imencode(".png", mask)
                        if not ok:
                            raise ValueError("Не удалось закодировать маску")
                        mask_png = buf.tobytes()
                return base_png, mask_png, mask_arr

            base_png, mask_png, mask_arr = await run_in_threadpool(prepare)
            t0 = time.perf_counter()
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

            def commit() -> tuple[int, int, dict[str, Any]]:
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
                if mask_arr is not None:
                    pipeline.imwrite(s.dir / "mask.png", mask_arr)
                summary = history.apply_image(
                    s, img, engine="comfyui", note=None, ms=ms, limit=settings.STUDIO_HISTORY_LIMIT
                )
                return int(img.shape[1]), int(img.shape[0]), summary

            w, h, summary = await run_in_threadpool(commit)
            return {
                "url": f"/files/{sid}/" + _bust("cleaned.png"),
                "ms": ms,
                "width": w,
                "height": h,
                "engine": "comfyui",
                "note": None,
                **summary,
            }
        finally:
            s.lock.release()

    @router.post("/s/{sid}/compose")
    def api_compose(sid: str, body: ComposeBody) -> dict[str, Any]:
        s = store.get(sid)
        params = body.params.model_dump()
        with s.lock:
            rp = s.dir / "replacement.png"
            if not rp.is_file():
                raise HTTPException(409, "Сначала загрузите фото для замены")
            base = pipeline.imread(s.base_path())
            repl = pipeline.imread(rp)
            s.quad = body.quad
            s.params = params
            t0 = time.perf_counter()
            with svc.compose_sem:
                try:
                    out = pipeline.compose_preview(
                        base, repl, body.quad, params, settings.STUDIO_PREVIEW
                    )
                except ValueError as exc:
                    raise HTTPException(422, str(exc)) from exc
            pipeline.imwrite(s.dir / "preview.jpg", out, [cv2.IMWRITE_JPEG_QUALITY, 88])
        return {
            "url": f"/files/{sid}/" + _bust("preview.jpg"),
            "ms": int((time.perf_counter() - t0) * 1000),
        }

    @router.post("/s/{sid}/export")
    def api_export(sid: str, body: ExportBody) -> FileResponse:
        s = store.get(sid)
        params = body.params.model_dump()
        with s.lock:
            rp = s.dir / "replacement.png"
            if not rp.is_file():
                raise HTTPException(409, "Сначала загрузите фото для замены")
            base = pipeline.imread(_base_file(s, body.base))
            repl = pipeline.imread(rp)
            t0 = time.perf_counter()
            with svc.compose_sem:
                try:
                    out = pipeline.compose(base, repl, body.quad, params, scale=1.0)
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
    def api_export_cleaned(sid: str) -> FileResponse:
        s = store.get(sid)
        p = s.dir / "cleaned.png"
        if not p.is_file():
            raise HTTPException(409, "Очистка ещё не выполнялась")
        return FileResponse(p, filename=f"cleaned_{sid}.png", media_type="image/png")

    @router.get("/s/{sid}/history")
    def api_history(sid: str) -> dict[str, Any]:
        s = store.get(sid)
        with s.lock:
            return history.public_state(s)

    @router.post("/s/{sid}/undo-clean")
    def api_undo_clean(sid: str) -> dict[str, Any]:
        s = store.get(sid)
        with s.lock:
            try:
                st = history.undo(s)
            except history.HistoryError as exc:
                raise HTTPException(409, str(exc)) from exc
        cleaned = st["index"] > 0
        return {
            **st,
            "cleaned": cleaned,
            "url": f"/files/{sid}/" + _bust("cleaned.png") if cleaned else None,
        }

    @router.post("/s/{sid}/redo-clean")
    def api_redo_clean(sid: str) -> dict[str, Any]:
        s = store.get(sid)
        with s.lock:
            try:
                st = history.redo(s)
            except history.HistoryError as exc:
                raise HTTPException(409, str(exc)) from exc
        cleaned = st["index"] > 0
        return {
            **st,
            "cleaned": cleaned,
            "url": f"/files/{sid}/" + _bust("cleaned.png"),
        }

    return router


def build_files_router(svc: AppServices) -> APIRouter:
    store = svc.store
    router = APIRouter()

    @router.get("/files/{sid}/{name}")
    def api_files(sid: str, name: str) -> FileResponse:
        s = store.get(sid)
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
    log.setLevel(settings.STUDIO_LOG_LEVEL.upper())

    settings.STUDIO_TEMP.mkdir(parents=True, exist_ok=True)
    store = SessionStore(settings.STUDIO_TEMP, default_owner=settings.STUDIO_DEFAULT_OWNER)
    comfy = ComfyUI(
        url=settings.COMFYUI_URL,
        checkpoint=settings.COMFYUI_CHECKPOINT,
        negative=settings.COMFYUI_NEGATIVE,
        timeout=settings.COMFYUI_TIMEOUT,
        concurrency=settings.STUDIO_COMFY_CONCURRENCY,
    )
    svc = AppServices(
        settings=settings,
        store=store,
        comfy=comfy,
        compose_sem=threading.BoundedSemaphore(settings.STUDIO_COMPOSE_CONCURRENCY),
        inpaint_sem=threading.BoundedSemaphore(settings.STUDIO_INPAINT_CONCURRENCY),
    )

    app = FastAPI(
        title="Щит·Студия",
        docs_url="/docs" if settings.STUDIO_ENABLE_DOCS else None,
        redoc_url=None,
    )
    app.state.services = svc

    router = build_router(svc)
    app.include_router(router, prefix="/api/v1")
    # Временные алиасы для клиентов v0.1 (убираются в этапе 2 после перехода на /api/v1).
    app.include_router(router, prefix="/api")
    app.include_router(build_files_router(svc))

    @app.api_route("/api/{rest:path}", methods=["GET", "POST", "PUT", "PATCH", "DELETE"])
    async def api_not_found(rest: str) -> JSONResponse:
        # Неизвестные/удалённые маршруты API отвечают JSON-404, а не 405 от StaticFiles.
        return JSONResponse(status_code=404, content={"detail": "Метод API не найден"})

    @app.get("/healthz")
    async def healthz() -> dict[str, bool]:
        return {"ok": True}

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
