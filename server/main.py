from __future__ import annotations

import base64
import io
import re
import shutil
import time
import uuid
from datetime import datetime
from pathlib import Path

import cv2
import numpy as np
from PIL import Image
from fastapi import Body, FastAPI, File, HTTPException, UploadFile
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from starlette.concurrency import run_in_threadpool

from . import comfy, pipeline

ROOT = Path(__file__).resolve().parent.parent
WEB_DIR = ROOT / "web"
import os
TEMP = Path(os.environ.get("STUDIO_TEMP", str(ROOT / "temp")))
TEMP.mkdir(parents=True, exist_ok=True)
PREVIEW_SIDE = int(os.environ.get("STUDIO_PREVIEW", "1400"))
MAX_UPLOAD = 40 * 1024 * 1024
SID_RE = re.compile(r"^[0-9A-Za-z_\-]+$")
ALLOWED = {"source.png", "cleaned.png", "replacement.png", "preview.jpg", "mask.png"}

SESSIONS: dict[str, dict] = {}
app = FastAPI(title="Щит·Студия", docs_url=None, redoc_url=None)


def sess(sid: str) -> dict:
    if not SID_RE.match(sid) or sid not in SESSIONS:
        raise HTTPException(404, "Сессия не найдена — загрузите фото заново")
    return SESSIONS[sid]


def base_path(s: dict) -> Path:
    p = s["dir"] / "cleaned.png"
    return p if p.exists() else s["dir"] / "source.png"


def read_upload(file: UploadFile) -> bytes:
    raw = file.file.read()
    if len(raw) == 0:
        raise HTTPException(422, "Пустой файл")
    if len(raw) > MAX_UPLOAD:
        raise HTTPException(413, "Файл больше 40 МБ")
    return raw


def decode_mask(data_url: str, shape) -> np.ndarray:
    if not data_url or "," not in data_url:
        raise HTTPException(422, "Некорректная маска")
    raw = base64.b64decode(data_url.split(",", 1)[1])
    m = np.array(Image.open(io.BytesIO(raw)).convert("L"))
    m = cv2.resize(m, (shape[1], shape[0]), interpolation=cv2.INTER_LINEAR)
    return (m > 127).astype(np.uint8) * 255


def clean_quad(q) -> list:
    if not isinstance(q, list) or len(q) != 4:
        raise HTTPException(422, "Нужны 4 угла щита")
    out = []
    for pt in q:
        if not isinstance(pt, (list, tuple)) or len(pt) != 2:
            raise HTTPException(422, "Некорректный угол")
        out.append([max(-1.0, min(2.0, float(pt[0]))), max(-1.0, min(2.0, float(pt[1])))])
    return out


def clean_params(p: dict | None) -> dict:
    p = p or {}
    lim = {"color": (0, 100), "light": (0, 100), "grain": (0, 100),
           "blur": (0, 8), "feather": (0, 60), "opacity": (0, 100)}
    out = dict(pipeline.DEFAULT_PARAMS)
    for k, (lo, hi) in lim.items():
        if k in p:
            out[k] = max(lo, min(hi, float(p[k])))
    return out


def bust(name: str) -> str:
    return f"{name}?t={int(time.time() * 1000)}"


@app.get("/api/caps")
async def api_caps(force: int = 0):
    lama = await run_in_threadpool(pipeline.lama_ready)
    cuda = await run_in_threadpool(pipeline.cuda_ready)
    comfy_ok = await comfy.alive(force=bool(force))
    model = None
    if comfy_ok:
        try:
            model = await comfy.pick_model()
        except Exception:
            model = None
    return {"lama": lama, "cuda": cuda, "comfyui": comfy_ok,
            "comfyui_model": model, "comfyui_url": comfy.URL}


@app.post("/api/s")
def api_create(file: UploadFile = File(...)):
    raw = read_upload(file)
    sid = datetime.now().strftime("%Y-%m-%d_%H-%M-%S") + "_" + uuid.uuid4().hex[:4]
    d = TEMP / sid
    d.mkdir(parents=True, exist_ok=True)
    try:
        w, h = pipeline.save_upload(raw, d / "source.png")
    except Exception:
        shutil.rmtree(d, ignore_errors=True)
        raise HTTPException(422, "Это не изображение или формат не поддерживается")
    SESSIONS[sid] = {"dir": d, "quad": None, "params": dict(pipeline.DEFAULT_PARAMS)}
    return {"sid": sid, "width": w, "height": h, "dir": sid,
            "url": f"/files/{sid}/" + bust("source.png")}


@app.post("/api/s/{sid}/repl")
def api_repl(sid: str, file: UploadFile = File(...)):
    s = sess(sid)
    raw = read_upload(file)
    try:
        w, h = pipeline.save_upload(raw, s["dir"] / "replacement.png")
    except Exception:
        raise HTTPException(422, "Это не изображение или формат не поддерживается")
    return {"width": w, "height": h, "url": f"/files/{sid}/" + bust("replacement.png")}


@app.post("/api/s/{sid}/inpaint")
def api_inpaint(sid: str, payload: dict = Body(...)):
    s = sess(sid)
    base = pipeline.imread(base_path(s))
    mask = decode_mask(payload.get("mask", ""), base.shape)
    if mask.max() == 0:
        raise HTTPException(422, "Маска пуста — закрасьте то, что нужно убрать")
    d = max(0, min(40, int(payload.get("dilate", 6))))
    if d > 0:
        mask = cv2.dilate(mask, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (2 * d + 1, 2 * d + 1)))
    engine = payload.get("engine", "opencv")
    t0 = time.time()
    out, used, note = pipeline.inpaint(base, mask, engine)
    cleaned = s["dir"] / "cleaned.png"
    if cleaned.exists():
        shutil.copy2(cleaned, s["dir"] / "cleaned.prev.png")
    pipeline.imwrite(s["dir"] / "mask.png", mask)
    pipeline.imwrite(cleaned, out)
    return {"url": f"/files/{sid}/" + bust("cleaned.png"),
            "ms": int((time.time() - t0) * 1000), "engine": used, "note": note}


@app.post("/api/s/{sid}/inpaint-prompt")
async def api_inpaint_prompt(sid: str, payload: dict = Body(...)):
    s = sess(sid)
    prompt = (payload.get("prompt") or "").strip()
    if not prompt:
        raise HTTPException(422, "Пустой промт")
    if not await comfy.alive():
        raise HTTPException(503, "ComfyUI не подключён. Запустите ComfyUI и задайте COMFYUI_URL. Режим маски работает без него.")
    bp = base_path(s)
    base_png = bp.read_bytes()
    mask_png = None
    if payload.get("mask"):
        base = await run_in_threadpool(pipeline.imread, bp)
        mask = decode_mask(payload["mask"], base.shape)
        if mask.max() > 0:
            d = max(0, min(40, int(payload.get("dilate", 6))))
            if d > 0:
                mask = cv2.dilate(mask, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (2 * d + 1, 2 * d + 1)))
            ok, buf = cv2.imencode(".png", mask)
            mask_png = buf.tobytes()
    steps = max(4, min(60, int(payload.get("steps", 24))))
    denoise = max(0.3, min(1.0, float(payload.get("denoise", 0.85))))
    seed = int(payload.get("seed", 0)) & 0xFFFFFFFF
    t0 = time.time()
    try:
        result = await comfy.generate(base_png, mask_png, prompt, steps, denoise, seed)
    except TimeoutError as e:
        raise HTTPException(504, str(e))
    except Exception as e:
        raise HTTPException(502, f"ComfyUI: {e}")
    cleaned = s["dir"] / "cleaned.png"
    if cleaned.exists():
        shutil.copy2(cleaned, s["dir"] / "cleaned.prev.png")
    w, h = await run_in_threadpool(pipeline.save_upload, result, cleaned)
    return {"url": f"/files/{sid}/" + bust("cleaned.png"),
            "ms": int((time.time() - t0) * 1000), "width": w, "height": h}


@app.post("/api/s/{sid}/compose")
def api_compose(sid: str, payload: dict = Body(...)):
    s = sess(sid)
    rp = s["dir"] / "replacement.png"
    if not rp.exists():
        raise HTTPException(409, "Сначала загрузите фото для замены")
    quad = clean_quad(payload.get("quad"))
    params = clean_params(payload.get("params"))
    s["quad"], s["params"] = quad, params
    base = pipeline.imread(base_path(s))
    repl = pipeline.imread(rp)
    H, W = base.shape[:2]
    k = min(1.0, PREVIEW_SIDE / max(H, W))
    if k < 1.0:
        base = cv2.resize(base, (round(W * k), round(H * k)), interpolation=cv2.INTER_AREA)
    t0 = time.time()
    try:
        out = pipeline.compose(base, repl, quad, params, scale=k)
    except ValueError as e:
        raise HTTPException(422, str(e))
    pipeline.imwrite(s["dir"] / "preview.jpg", out, [cv2.IMWRITE_JPEG_QUALITY, 88])
    return {"url": f"/files/{sid}/" + bust("preview.jpg"), "ms": int((time.time() - t0) * 1000)}


@app.get("/api/s/{sid}/export")
def api_export(sid: str, fmt: str = "png"):
    s = sess(sid)
    rp = s["dir"] / "replacement.png"
    if not rp.exists() or not s["quad"]:
        raise HTTPException(409, "Нет результата: загрузите фото замены и задайте углы")
    base = pipeline.imread(base_path(s))
    repl = pipeline.imread(rp)
    try:
        out = pipeline.compose(base, repl, s["quad"], s["params"], scale=1.0)
    except ValueError as e:
        raise HTTPException(422, str(e))
    fmt = "jpeg" if fmt == "jpeg" else "png"
    path = s["dir"] / f"result.{fmt}"
    params = [cv2.IMWRITE_JPEG_QUALITY, 95] if fmt == "jpeg" else []
    pipeline.imwrite(path, out, params)
    return FileResponse(path, filename=f"shield_{sid}.{fmt}",
                        media_type="image/jpeg" if fmt == "jpeg" else "image/png")


@app.get("/api/s/{sid}/export-cleaned")
def api_export_cleaned(sid: str):
    s = sess(sid)
    p = s["dir"] / "cleaned.png"
    if not p.exists():
        raise HTTPException(409, "Очистка ещё не выполнялась")
    return FileResponse(p, filename=f"cleaned_{sid}.png", media_type="image/png")


@app.post("/api/s/{sid}/clean-reset")
def api_clean_reset(sid: str):
    s = sess(sid)
    p = s["dir"] / "cleaned.png"
    if p.exists():
        shutil.copy2(p, s["dir"] / "cleaned.undo.png")
        p.unlink()
    return {"ok": True}


@app.post("/api/s/{sid}/clean-undo")
def api_clean_undo(sid: str):
    s = sess(sid)
    u = s["dir"] / "cleaned.undo.png"
    if not u.exists():
        raise HTTPException(409, "Нечего возвращать")
    shutil.copy2(u, s["dir"] / "cleaned.png")
    return {"url": f"/files/{sid}/" + bust("cleaned.png")}


@app.get("/files/{sid}/{name}")
def api_files(sid: str, name: str):
    s = sess(sid)
    if name not in ALLOWED:
        raise HTTPException(404, "Нет такого файла")
    p = s["dir"] / name
    if not p.exists():
        raise HTTPException(404, "Файл ещё не создан")
    mt = "image/jpeg" if name.endswith(".jpg") else "image/png"
    return FileResponse(p, media_type=mt, headers={"Cache-Control": "no-store"})


app.mount("/", StaticFiles(directory=str(WEB_DIR), html=True), name="web")
