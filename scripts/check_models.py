#!/usr/bin/env python3
"""Проверка моделей удаления объектов (этап 3.7) на реальных весах/GPU.

Скрипт берёт три чистых фото-сцены из `docs/assets/models37` (небо, листва,
фасад), детерминированно рисует поверх них тонкие объекты (ветки, провод),
удаляет их четырьмя движками и сравнивает результат с чистым оригиналом:

- `opencv` — Telea (локальный fallback, без GPU);
- `lama` — LaMa (`simple-lama-inpainting`, GPU при наличии CUDA);
- `mat` — MAT_Places512 через ComfyUI (`comfyui-inpaint-nodes`, GPU);
- `sdxl` — SDXL + masked inpaint через адаптер `server.comfy` (GPU).

Метрики считаются только по маске удалённого объекта: PSNR и SSIM (серый,
окно 11×11, σ=1.5). Дополнительно `--big` прогоняет кадр 12 Мп (4000×3000)
через реальный API (задача `jobs/inpaint-prompt`, прескейл 1024, композит по
маске) и через LaMa, проверяя размер результата и неизменность пикселей вне
маски.

Запуск (ComfyUI должен быть доступен):
    python scripts/check_models.py --out /tmp/opencode/models37-out
    python scripts/check_models.py --engines opencv,lama --no-montage
    python scripts/check_models.py --big

Без GPU/ComfyUI скрипт честно пропускает недоступные движки и печатает причину.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import contextlib
import json
import math
import sys
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import cv2
import numpy as np

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from server import pipeline  # noqa: E402

ASSETS = ROOT / "docs" / "assets" / "models37"
SCENES: dict[str, dict[str, str]] = {
    "sky": {
        "title": "Ветка на небе",
        "prompt": "clear blue sky with soft white clouds, photograph, high detail",
    },
    "foliage": {
        "title": "Провод на листве",
        "prompt": "dense green tree leaves and branches, natural sunlight, photograph, high detail",
    },
    "building": {
        "title": "Провод и ветка на фасаде",
        "prompt": "old red brick building facade with windows, daylight, photograph, high detail",
    },
}
ENGINES = ("opencv", "lama", "mat", "sdxl")
MAT_MODEL = "MAT_Places512_G_fp16.safetensors"
BIG_SHAPE = (3000, 4000)  # 12 Мп


# --------------------------------------------------------------------------- #
# Метрики
# --------------------------------------------------------------------------- #
def psnr(a: np.ndarray, b: np.ndarray, mask: np.ndarray) -> float:
    """PSNR (дБ) по пикселям маски; бесконечность для идентичных пикселей."""
    sel = mask > 0
    if not sel.any():
        return float("nan")
    diff = a[sel].astype(np.float32) - b[sel].astype(np.float32)
    mse = float(np.mean(diff * diff))
    if mse <= 1e-12:
        return float("inf")
    return float(10.0 * math.log10(255.0 * 255.0 / mse))


def ssim(a: np.ndarray, b: np.ndarray, mask: np.ndarray) -> float:
    """SSIM (среднее по маске): серый, гауссово окно 11×11, σ=1.5."""
    ga = cv2.cvtColor(a, cv2.COLOR_BGR2GRAY).astype(np.float64)
    gb = cv2.cvtColor(b, cv2.COLOR_BGR2GRAY).astype(np.float64)
    c1 = (0.01 * 255.0) ** 2
    c2 = (0.03 * 255.0) ** 2

    def blur(x: np.ndarray) -> np.ndarray:
        return cv2.GaussianBlur(x, (11, 11), 1.5)

    mu_a, mu_b = blur(ga), blur(gb)
    sa = blur(ga * ga) - mu_a * mu_a
    sb = blur(gb * gb) - mu_b * mu_b
    sab = blur(ga * gb) - mu_a * mu_b
    smap = ((2 * mu_a * mu_b + c1) * (2 * sab + c2)) / (
        (mu_a * mu_a + mu_b * mu_b + c1) * (sa + sb + c2)
    )
    sel = mask > 0
    if not sel.any():
        return float("nan")
    return float(smap[sel].mean())


def fmt(v: float, digits: int = 2) -> str:
    if math.isinf(v):
        return "∞"
    if math.isnan(v):
        return "—"
    return f"{v:.{digits}f}"


# --------------------------------------------------------------------------- #
# Детерминированные тестовые объекты
# --------------------------------------------------------------------------- #
def _bezier(p0: tuple[float, float], p1: tuple[float, float], p2: tuple[float, float], n: int = 24):
    t = np.linspace(0.0, 1.0, n)[:, None]
    p0a, p1a, p2a = np.array(p0, float), np.array(p1, float), np.array(p2, float)
    pts = (1 - t) ** 2 * p0a + 2 * (1 - t) * t * p1a + t**2 * p2a
    return [(int(round(x)), int(round(y))) for x, y in pts]


def _stroke(mask: np.ndarray, pts: list[tuple[int, int]], th0: int, th1: int) -> None:
    n = max(1, len(pts) - 1)
    for i in range(n):
        th = max(1, int(round(th0 + (th1 - th0) * i / n)))
        cv2.line(mask, pts[i], pts[i + 1], 255, th, cv2.LINE_AA)
        if th >= 5:
            cv2.circle(mask, pts[i], max(1, th // 2), 255, -1, cv2.LINE_AA)


def make_occluder(name: str, clean: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """Рисует тонкий объект поверх сцены; возвращает (кадр с объектом, маска)."""
    H, W = clean.shape[:2]
    raw = np.zeros((H, W), np.uint8)
    if name == "sky":
        main = _bezier((-20, 0.15 * H), (0.28 * W, 0.02 * H), (0.58 * W, 0.32 * H))
        _stroke(raw, main, 10, 3)
        _stroke(
            raw, _bezier((0.22 * W, 0.14 * H), (0.30 * W, 0.05 * H), (0.38 * W, 0.02 * H)), 4, 1
        )
        _stroke(
            raw, _bezier((0.34 * W, 0.19 * H), (0.42 * W, 0.28 * H), (0.45 * W, 0.38 * H)), 4, 1
        )
        _stroke(
            raw, _bezier((0.46 * W, 0.25 * H), (0.55 * W, 0.22 * H), (0.63 * W, 0.24 * H)), 3, 1
        )
        _stroke(
            raw, _bezier((0.52 * W, 0.28 * H), (0.58 * W, 0.35 * H), (0.60 * W, 0.42 * H)), 3, 1
        )
    elif name == "foliage":
        wire = _bezier((-10, 0.30 * H), (0.50 * W, 0.56 * H), (W + 10, 0.26 * H), 32)
        _stroke(raw, wire, 5, 5)
        wire2 = _bezier((-10, 0.36 * H), (0.50 * W, 0.62 * H), (W + 10, 0.32 * H), 32)
        _stroke(raw, wire2, 3, 3)
        cv2.circle(raw, (int(0.2 * W), int(0.42 * H)), 7, 255, -1, cv2.LINE_AA)
    else:
        cable = _bezier((-10, 0.42 * H), (0.45 * W, 0.58 * H), (W + 10, 0.38 * H), 32)
        _stroke(raw, cable, 4, 4)
        branch = _bezier((W + 10, 0.62 * H), (0.72 * W, 0.55 * H), (0.45 * W, 0.80 * H))
        _stroke(raw, branch, 9, 3)
        _stroke(
            raw, _bezier((0.66 * W, 0.60 * H), (0.60 * W, 0.52 * H), (0.55 * W, 0.50 * H)), 4, 1
        )
        _stroke(
            raw, _bezier((0.57 * W, 0.70 * H), (0.52 * W, 0.75 * H), (0.48 * W, 0.86 * H)), 4, 1
        )

    alpha = cv2.GaussianBlur(raw.astype(np.float32) / 255.0, (0, 0), 0.7)
    rng = np.random.default_rng(37 + sum(ord(ch) for ch in name))
    base_color = (
        np.array([28, 40, 54], np.float32)
        if name != "foliage"
        else np.array([32, 32, 34], np.float32)
    )
    texture = rng.normal(0.0, 7.0, (H, W, 1)).astype(np.float32)
    overlay = np.clip(base_color + texture, 0, 255)
    out = clean.astype(np.float32) * (1.0 - alpha[..., None]) + overlay * alpha[..., None]
    occluded = np.clip(np.rint(out), 0, 255).astype(np.uint8)
    occluded[alpha == 0] = clean[alpha == 0]

    kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (5, 5))
    mask = cv2.dilate((alpha > 0).astype(np.uint8) * 255, kernel)
    return occluded, mask


# --------------------------------------------------------------------------- #
# Движки
# --------------------------------------------------------------------------- #
@dataclass
class EngineResult:
    name: str
    image: np.ndarray
    ms: float
    note: str | None = None


def _png(img: np.ndarray) -> bytes:
    ok, buf = cv2.imencode(".png", img)
    if not ok:
        raise RuntimeError("не удалось закодировать PNG")
    return buf.tobytes()


def run_local(engine: str, img: np.ndarray, mask: np.ndarray) -> EngineResult:
    t0 = time.perf_counter()
    out, used, note = pipeline.inpaint(img, mask, engine)
    ms = (time.perf_counter() - t0) * 1000.0
    if used != engine:
        raise RuntimeError(f"{engine} недоступен: {note}")
    return EngineResult(engine, out, ms, note)


async def _comfy_run(engine: str, img: np.ndarray, mask: np.ndarray, prompt: str) -> EngineResult:
    from server.comfy import ComfyUI
    from server.workflows import load_registry

    url = "http://127.0.0.1:8188"
    t0 = time.perf_counter()
    if engine == "sdxl":
        registry = load_registry(ROOT / "server" / "workflows")
        wf = registry["sdxl-inpaint"]
        # Чекпоинт берётся из шаблона sdxl-inpaint (SDXL-Inpaint 0.1),
        # если он есть в ComfyUI; иначе адаптер выберет первый доступный.
        comfy = ComfyUI(url=url, workflow=wf, timeout=300.0)
        out_png = await comfy.generate(
            _png(img), _png(mask), prompt, 20, wf.denoise_default, 42, timeout=300.0
        )
        out = cv2.imdecode(np.frombuffer(out_png, np.uint8), cv2.IMREAD_COLOR)
        if out.shape != img.shape:
            out = cv2.resize(out, (img.shape[1], img.shape[0]), interpolation=cv2.INTER_AREA)
        # Как в сервере: вне маски пиксели исходника не меняются.
        out = pipeline.composite_by_mask(img, out, mask)
        return EngineResult("sdxl", out, (time.perf_counter() - t0) * 1000.0)

    # MAT через comfyui-inpaint-nodes: граф без чекпоинта, только inpaint-модель.
    import httpx

    token = uuid.uuid4().hex
    async with httpx.AsyncClient(timeout=180.0) as c:
        r = await c.post(
            url + "/upload/image",
            files={"image": (f"bench_src_{token}.png", _png(img), "image/png")},
            data={"overwrite": "false"},
        )
        r.raise_for_status()
        src = r.json()["name"]
        r = await c.post(
            url + "/upload/image",
            files={"image": (f"bench_mask_{token}.png", _png(mask), "image/png")},
            data={"overwrite": "false"},
        )
        r.raise_for_status()
        msk = r.json()["name"]
        wf = {
            "1": {"class_type": "LoadImage", "inputs": {"image": src}},
            "2": {"class_type": "LoadImageMask", "inputs": {"image": msk, "channel": "red"}},
            "3": {
                "class_type": "INPAINT_LoadInpaintModel",
                "inputs": {"model_name": MAT_MODEL},
            },
            "4": {
                "class_type": "INPAINT_InpaintWithModel",
                "inputs": {
                    "inpaint_model": ["3", 0],
                    "image": ["1", 0],
                    "mask": ["2", 0],
                    "seed": 0,
                },
            },
            "5": {
                "class_type": "SaveImage",
                "inputs": {"images": ["4", 0], "filename_prefix": f"bench_mat_{token}"},
            },
        }
        r = await c.post(url + "/prompt", json={"prompt": wf, "client_id": token})
        r.raise_for_status()
        pid = str(r.json()["prompt_id"])
        try:
            deadline = time.monotonic() + 180.0
            while time.monotonic() < deadline:
                await asyncio.sleep(0.4)
                h = (await c.get(url + f"/history/{pid}")).json()
                if pid not in h:
                    continue
                entry = h[pid]
                if entry.get("status", {}).get("status_str") == "error":
                    raise RuntimeError("ComfyUI сообщил об ошибке (MAT)")
                for node_out in entry.get("outputs", {}).values():
                    for im in node_out.get("images", []):
                        v = await c.get(
                            url + "/view",
                            params={
                                "filename": im["filename"],
                                "subfolder": im.get("subfolder", ""),
                                "type": "output",
                            },
                        )
                        v.raise_for_status()
                        out = cv2.imdecode(np.frombuffer(v.content, np.uint8), cv2.IMREAD_COLOR)
                        if out.shape != img.shape:
                            out = cv2.resize(
                                out, (img.shape[1], img.shape[0]), interpolation=cv2.INTER_AREA
                            )
                        out = pipeline.composite_by_mask(img, out, mask)
                        return EngineResult("mat", out, (time.perf_counter() - t0) * 1000.0)
            raise TimeoutError("ComfyUI не завершил MAT за 180 с")
        finally:
            with contextlib.suppress(Exception):
                await c.post(url + "/history", json={"delete": [pid]})


async def engine_available(engine: str) -> tuple[bool, str]:
    if engine == "opencv":
        return True, ""
    if engine == "lama":
        status = pipeline.lama_status()
        if not status["ready"]:
            return False, f"LaMa не готова: {status}"
        return True, ""
    try:
        import httpx

        async with httpx.AsyncClient(timeout=5.0) as c:
            r = await c.get("http://127.0.0.1:8188/object_info")
            r.raise_for_status()
            info = r.json()
    except Exception as exc:
        return False, f"ComfyUI недоступен: {exc}"
    if engine == "mat":
        if "INPAINT_InpaintWithModel" not in info:
            return False, "нет comfyui-inpaint-nodes"
        opts = info.get("INPAINT_LoadInpaintModel", {}).get("input", {}).get("required", {})
        options = opts.get("model_name", [None, {}])[1].get("options", [])
        if MAT_MODEL not in options:
            return False, f"нет весов {MAT_MODEL}"
        return True, ""
    if "CheckpointLoaderSimple" not in info:
        return False, "нет CheckpointLoaderSimple"
    return True, ""


# --------------------------------------------------------------------------- #
# Монтаж и отчёт
# --------------------------------------------------------------------------- #
def make_montage(rows: list[dict[str, Any]], path: Path, engines: list[str]) -> None:
    cell_w, cell_h, pad = 384, 256, 6
    cols = 2 + len(engines)
    canvas = np.full(
        (22 + len(rows) * (cell_h + pad) + pad, cols * (cell_w + pad) + pad, 3), 24, np.uint8
    )
    labels = ["оригинал", "с объектом"] + engines
    for ci, label in enumerate(labels):
        x = pad + ci * (cell_w + pad)
        cv2.putText(
            canvas,
            label,
            (x + 4, 18),
            cv2.FONT_HERSHEY_SIMPLEX,
            0.5,
            (230, 230, 230),
            1,
            cv2.LINE_AA,
        )
    for ri, row in enumerate(rows):
        y = pad + 22 + ri * (cell_h + pad)
        imgs = [row["clean"], row["occluded"]] + [row["results"][e] for e in engines]
        for ci, im in enumerate(imgs):
            x = pad + ci * (cell_w + pad)
            canvas[y : y + cell_h, x : x + cell_w] = cv2.resize(
                im, (cell_w, cell_h), interpolation=cv2.INTER_AREA
            )
        cv2.putText(
            canvas,
            SCENES[row["scene"]]["title"],
            (pad + 4, y + cell_h - 8),
            cv2.FONT_HERSHEY_SIMPLEX,
            0.55,
            (255, 255, 255),
            2,
            cv2.LINE_AA,
        )
    cv2.imwrite(str(path), canvas, [cv2.IMWRITE_JPEG_QUALITY, 88])


# --------------------------------------------------------------------------- #
# 12 Мп через реальный API
# --------------------------------------------------------------------------- #
def run_big(out_dir: Path) -> dict[str, Any]:
    from fastapi.testclient import TestClient

    from server.config import Settings
    from server.main import create_app

    clean = cv2.imread(str(ASSETS / "sky.jpg"))
    clean_big = cv2.resize(clean, (BIG_SHAPE[1], BIG_SHAPE[0]), interpolation=cv2.INTER_CUBIC)
    occluded, mask = make_occluder("sky", clean_big)
    ok, buf = cv2.imencode(".png", occluded)
    assert ok
    ok, mbuf = cv2.imencode(".png", mask)
    assert ok
    mask_url = "data:image/png;base64," + base64.b64encode(mbuf.tobytes()).decode()

    tmp = out_dir / "big-api"
    tmp.mkdir(parents=True, exist_ok=True)
    settings = Settings(
        _env_file=None,
        STUDIO_TEMP=tmp / "temp",
        STUDIO_DB=tmp / "studio.db",
        COMFYUI_URL="http://127.0.0.1:8188",
        COMFYUI_WORKFLOW="sdxl-inpaint",
        COMFYUI_TIMEOUT=300.0,
        STUDIO_ENABLE_DOCS=False,
    )
    report: dict[str, Any] = {}
    with TestClient(create_app(settings)) as c:
        r = c.post("/api/v1/s", files={"file": ("big.png", buf.tobytes(), "image/png")})
        r.raise_for_status()
        sid = r.json()["sid"]
        t0 = time.perf_counter()
        r = c.post(
            f"/api/v1/s/{sid}/jobs/inpaint-prompt",
            json={
                "prompt": SCENES["sky"]["prompt"],
                "mask": mask_url,
                "steps": 20,
                "denoise": 1.0,
                "seed": 42,
                "dilate": 2,
            },
        )
        assert r.status_code == 202, r.text
        job_id = r.json()["id"]
        while True:
            st = c.get(f"/api/v1/jobs/{job_id}").json()
            if st["status"] in ("done", "error", "cancelled"):
                break
            time.sleep(0.5)
        elapsed = time.perf_counter() - t0
        if st["status"] != "done":
            report["sdxl"] = {"ok": False, "error": st.get("error") or st["status"]}
        else:
            res = c.get(st["result"]["url"]).content
            out = cv2.imdecode(np.frombuffer(res, np.uint8), cv2.IMREAD_COLOR)
            # Сервер расширяет маску на dilate px (как в теле задачи) и
            # композитит по ней; вне этой маски пиксели обязаны совпадать.
            outside = pipeline.dilate_mask(mask, 2) == 0
            same_outside = bool((out[outside] == occluded[outside]).all())
            report["sdxl"] = {
                "ok": out.shape[:2] == BIG_SHAPE and same_outside,
                "width": int(out.shape[1]),
                "height": int(out.shape[0]),
                "seconds": round(elapsed, 1),
                "psnr": psnr(clean_big, out, mask),
                "ssim": ssim(clean_big, out, mask),
                "outside_unchanged": same_outside,
                "job_ms": st["result"].get("ms"),
            }
            cv2.imwrite(str(out_dir / "big_sdxl.jpg"), out, [cv2.IMWRITE_JPEG_QUALITY, 90])

    t0 = time.perf_counter()
    lama_out, used, note = pipeline.inpaint(occluded, mask, "lama")
    elapsed = time.perf_counter() - t0
    outside = mask == 0
    report["lama"] = {
        "ok": used == "lama"
        and lama_out.shape[:2] == BIG_SHAPE
        and bool((lama_out[outside] == occluded[outside]).all()),
        "width": int(lama_out.shape[1]),
        "height": int(lama_out.shape[0]),
        "seconds": round(elapsed, 1),
        "psnr": psnr(clean_big, lama_out, mask),
        "ssim": ssim(clean_big, lama_out, mask),
        "outside_unchanged": bool((lama_out[outside] == occluded[outside]).all()),
        "engine": used,
        "note": note,
    }
    cv2.imwrite(str(out_dir / "big_lama.jpg"), lama_out, [cv2.IMWRITE_JPEG_QUALITY, 90])
    cv2.imwrite(str(out_dir / "big_clean.jpg"), clean_big, [cv2.IMWRITE_JPEG_QUALITY, 90])
    cv2.imwrite(str(out_dir / "big_occluded.jpg"), occluded, [cv2.IMWRITE_JPEG_QUALITY, 90])
    return report


# --------------------------------------------------------------------------- #
# main
# --------------------------------------------------------------------------- #
async def run_bench(engines: list[str], out_dir: Path) -> dict[str, Any]:
    out_dir.mkdir(parents=True, exist_ok=True)
    avail: dict[str, tuple[bool, str]] = {}
    for e in engines:
        avail[e] = await engine_available(e)
    active = [e for e in engines if avail[e][0]]
    for e in engines:
        if not avail[e][0]:
            print(f"пропуск {e}: {avail[e][1]}")

    rows: list[dict[str, Any]] = []
    for name in SCENES:
        clean = cv2.imread(str(ASSETS / f"{name}.jpg"))
        if clean is None:
            raise FileNotFoundError(f"нет {ASSETS / (name + '.jpg')}")
        occluded, mask = make_occluder(name, clean)
        row: dict[str, Any] = {
            "scene": name,
            "clean": clean,
            "occluded": occluded,
            "mask": mask,
            "results": {},
            "metrics": {},
        }
        for e in active:
            if e in ("opencv", "lama"):
                res = run_local(e, occluded, mask)
            else:
                res = await _comfy_run(e, occluded, mask, SCENES[name]["prompt"])
            row["results"][e] = res.image
            row["metrics"][e] = {
                "psnr": psnr(clean, res.image, mask),
                "ssim": ssim(clean, res.image, mask),
                "ms": round(res.ms, 1),
            }
            print(
                f"{name:8s} {e:6s} PSNR {fmt(row['metrics'][e]['psnr']):>6s} дБ "
                f"SSIM {fmt(row['metrics'][e]['ssim'], 4)} {res.ms:7.1f} мс"
            )
            cv2.imwrite(str(out_dir / f"{name}_{e}.jpg"), res.image, [cv2.IMWRITE_JPEG_QUALITY, 92])
        cv2.imwrite(str(out_dir / f"{name}_clean.jpg"), clean)
        cv2.imwrite(str(out_dir / f"{name}_occluded.jpg"), occluded)
        cv2.imwrite(str(out_dir / f"{name}_mask.png"), mask)
        rows.append(row)

    summary: dict[str, Any] = {}
    for e in active:
        summary[e] = {
            "psnr": float(np.mean([r["metrics"][e]["psnr"] for r in rows])),
            "ssim": float(np.mean([r["metrics"][e]["ssim"] for r in rows])),
            "ms": float(np.mean([r["metrics"][e]["ms"] for r in rows])),
        }
    if active:
        make_montage(rows, out_dir / "comparison.jpg", active)
    report = {
        "engines": active,
        "skipped": {e: avail[e][1] for e in engines if not avail[e][0]},
        "scenes": [
            {
                "scene": r["scene"],
                "title": SCENES[r["scene"]]["title"],
                "metrics": r["metrics"],
            }
            for r in rows
        ],
        "summary": summary,
    }
    return report


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0] if __doc__ else "")
    ap.add_argument("--engines", default=",".join(ENGINES), help="список движков через запятую")
    ap.add_argument("--out", default="/tmp/opencode/models37-out", help="каталог результатов")
    ap.add_argument("--big", action="store_true", help="прогнать кадр 12 Мп через API и LaMa")
    ap.add_argument("--json", action="store_true", help="напечатать JSON-отчёт")
    args = ap.parse_args(argv)

    engines = [e.strip() for e in args.engines.split(",") if e.strip()]
    unknown = [e for e in engines if e not in ENGINES]
    if unknown:
        ap.error(f"неизвестные движки: {unknown}")

    out_dir = Path(args.out)
    report = asyncio.run(run_bench(engines, out_dir))
    if args.big:
        print("12 Мп: запуск через API (SDXL) и LaMa…")
        report["big"] = run_big(out_dir)
        for e, m in report["big"].items():
            print(
                f"12 Мп {e:5s}: ok={m.get('ok')} {m.get('width')}×{m.get('height')} "
                f"{m.get('seconds')} с PSNR {fmt(m.get('psnr', float('nan')))} "
                f"SSIM {fmt(m.get('ssim', float('nan')), 4)} "
                f"вне маски без изменений={m.get('outside_unchanged')}"
            )
    (out_dir / "report.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    print("\nСредние по сценам:")
    for e, m in report["summary"].items():
        print(f"  {e:6s} PSNR {fmt(m['psnr']):>6s} дБ  SSIM {fmt(m['ssim'], 4)}  {m['ms']:.0f} мс")
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    print(f"отчёт: {out_dir / 'report.json'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
