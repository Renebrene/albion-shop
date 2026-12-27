from __future__ import annotations

import base64
import contextlib
import importlib.util
import io
import math
import os
import shutil
import subprocess
import threading
import uuid
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import cv2
import numpy as np
from PIL import Image, ImageOps

MAX_SIDE = 4096
LAMA_SIDE = 2048
MAX_PIXELS = 60_000_000
# MPO — многокадровый JPEG камер (Pillow отдаёт формат MPO); берём основной кадр.
ALLOWED_FORMATS = frozenset({"JPEG", "MPO", "PNG", "WEBP"})
MASK_MAX_BYTES = 30 * 1024 * 1024
MASK_MAX_PIXELS = 60_000_000

_LAMA = None
_LAMA_LOCK = threading.Lock()
_CUDA_CACHE: bool | None = None


class ImageValidationError(ValueError):
    """Файл не является поддерживаемым изображением или превышает лимиты."""


class MaskError(ValueError):
    """Маска не декодируется или имеет неверный формат."""


class QuadError(ValueError):
    """Координаты углов щита некорректны."""


# --------------------------------------------------------------------------- #
# Файловый ввод-вывод (атомарная запись, чтобы параллельные читатели не видели
# недописанный файл)
# --------------------------------------------------------------------------- #
def imread(path: str | Path) -> np.ndarray:
    data = np.fromfile(str(path), dtype=np.uint8)
    img = cv2.imdecode(data, cv2.IMREAD_COLOR)
    if img is None:
        raise ValueError(f"Не удалось прочитать изображение: {path}")
    return img


def imwrite(path: str | Path, img: np.ndarray, params: Sequence[int] | None = None) -> None:
    path = Path(path)
    ext = "." + str(path).rsplit(".", 1)[-1]
    try:
        ok, buf = cv2.imencode(ext, img, list(params) if params else [])
    except cv2.error as exc:
        raise ValueError(f"Не удалось закодировать {path}") from exc
    if not ok:
        raise ValueError(f"Не удалось закодировать {path}")
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        buf.tofile(str(tmp))
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


# --------------------------------------------------------------------------- #
# Загрузка и нормализация изображений
# --------------------------------------------------------------------------- #
def _prepare_image(raw: bytes, *, max_side: int, max_pixels: int) -> Image.Image:
    """Проверяет формат/размеры до декодирования и возвращает RGB-Pillow."""
    if not raw:
        raise ImageValidationError("Пустой файл")
    src: Image.Image | None = None
    try:
        src = Image.open(io.BytesIO(raw))
        fmt = (src.format or "").upper()
        if fmt not in ALLOWED_FORMATS:
            raise ImageValidationError("Поддерживаются только JPG/MPO, PNG и WebP")
        w, h = src.size
        if w < 1 or h < 1:
            raise ImageValidationError("Некорректный размер изображения")
        if w * h > max_pixels:
            raise ImageValidationError(
                f"Слишком большое изображение: {w}×{h} (лимит {max_pixels / 1_000_000:.0f} Мп)"
            )
        src.load()
        try:
            transposed = ImageOps.exif_transpose(src)
            if transposed is not src:
                src = transposed
        except Exception:
            pass  # битый EXIF не должен ломать загрузку
        if src.mode in ("RGBA", "LA", "P"):
            rgba = src.convert("RGBA")
            bg = Image.new("RGB", rgba.size, (255, 255, 255))
            bg.paste(rgba, mask=rgba.split()[-1])
            out = bg
        else:
            out = src.convert("RGB")
        w, h = out.size
        if max(w, h) > max_side:
            s = max_side / max(w, h)
            resample = Image.Resampling.LANCZOS
            out = out.resize((max(1, round(w * s)), max(1, round(h * s))), resample)
        return out
    except ImageValidationError:
        raise
    except Exception as exc:  # noqa: BLE001 — любые ошибки Pillow превращаем в 422
        raise ImageValidationError("Это не изображение или формат не поддерживается") from exc
    finally:
        if src is not None:
            with contextlib.suppress(Exception):
                src.close()


def save_upload(
    raw: bytes,
    path: str | Path,
    *,
    max_side: int = MAX_SIDE,
    max_pixels: int = MAX_PIXELS,
) -> tuple[int, int]:
    """EXIF-ориентация, альфа на белом, кап разрешения, атомарная запись PNG."""
    img = _prepare_image(raw, max_side=max_side, max_pixels=max_pixels)
    path = Path(path)
    tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        size = img.size
        img.save(str(tmp), "PNG")
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)
        img.close()
    return size


def load_image_bgr(
    raw: bytes,
    *,
    max_side: int = MAX_SIDE,
    max_pixels: int = MAX_PIXELS,
) -> np.ndarray:
    """Декодирует байты (результат ComfyUI и т.п.) в BGR-массив OpenCV."""
    img = _prepare_image(raw, max_side=max_side, max_pixels=max_pixels)
    try:
        rgb = np.asarray(img, dtype=np.uint8)
        return cv2.cvtColor(rgb, cv2.COLOR_RGB2BGR)
    finally:
        img.close()


# --------------------------------------------------------------------------- #
# Валидация геометрии и маски
# --------------------------------------------------------------------------- #
def validate_quad(q: Any) -> list[list[float]]:
    """N точек (N>=4) в долях кадра. Для 4 точек — обычный quad.

    Проверяет конечность чисел, выпуклость и отсутствие самопересечений;
    координаты мягко ограничиваются диапазоном [-1, 2].
    """
    if not isinstance(q, (list, tuple)) or len(q) < 4 or len(q) > 32:
        raise QuadError("Нужно от 4 до 32 углов")
    pts: list[list[float]] = []
    for pt in q:
        if not isinstance(pt, (list, tuple)) or len(pt) != 2:
            raise QuadError("Некорректный угол щита")
        try:
            x, y = float(pt[0]), float(pt[1])
        except (TypeError, ValueError) as exc:
            raise QuadError("Некорректный угол щита") from exc
        if not (math.isfinite(x) and math.isfinite(y)):
            raise QuadError("Некорректный угол щита")
        pts.append([max(-1.0, min(2.0, x)), max(-1.0, min(2.0, y))])

    n = len(pts)
    crosses: list[float] = []
    for i in range(n):
        x1, y1 = pts[i]
        x2, y2 = pts[(i + 1) % n]
        x3, y3 = pts[(i + 2) % n]
        crosses.append((x2 - x1) * (y3 - y2) - (y2 - y1) * (x3 - x2))
    if not (all(c > 1e-9 for c in crosses) or all(c < -1e-9 for c in crosses)):
        raise QuadError(
            "Углы должны образовывать выпуклый контур без самопересечений"
        )

    area = 0.5 * abs(
        sum(pts[i][0] * pts[(i + 1) % n][1] - pts[(i + 1) % n][0] * pts[i][1] for i in range(n))
    )
    if area < 1e-4:
        raise QuadError("Область щита слишком мала")
    return pts


def decode_mask(data_url: str, shape: Sequence[int]) -> np.ndarray:
    """data-URL PNG-маски → бинарная маска 0/255 размера изображения."""
    if not isinstance(data_url, str) or "," not in data_url:
        raise MaskError("Некорректная маска")
    header, _, b64 = data_url.partition(",")
    if not header.startswith("data:image/"):
        raise MaskError("Некорректная маска")
    try:
        raw = base64.b64decode(b64, validate=True)
    except Exception as exc:
        raise MaskError("Некорректная маска") from exc
    if not raw or len(raw) > MASK_MAX_BYTES:
        raise MaskError("Некорректная маска")
    try:
        with Image.open(io.BytesIO(raw)) as m:
            if m.width < 1 or m.height < 1 or m.width * m.height > MASK_MAX_PIXELS:
                raise MaskError("Некорректная маска")
            arr = np.array(m.convert("L"))
    except MaskError:
        raise
    except Exception as exc:
        raise MaskError("Некорректная маска") from exc
    arr = cv2.resize(arr, (int(shape[1]), int(shape[0])), interpolation=cv2.INTER_LINEAR)
    return (arr > 127).astype(np.uint8) * 255


def dilate_mask(mask: np.ndarray, radius: int) -> np.ndarray:
    """Расширение маски (0…40 px) эллиптическим ядром."""
    radius = max(0, min(40, int(radius)))
    if radius <= 0:
        return mask
    kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (2 * radius + 1, 2 * radius + 1))
    return cv2.dilate(mask, kernel)


# --------------------------------------------------------------------------- #
# Инпейнтинг
# --------------------------------------------------------------------------- #
def _lama_weights_candidates() -> list[Path]:
    candidates: list[Path] = []
    env_path = os.environ.get("LAMA_WEIGHTS")
    if env_path:
        candidates.append(Path(env_path))
    try:
        import torch

        candidates.append(Path(torch.hub.get_dir()) / "checkpoints" / "big-lama.pt")
    except Exception:
        pass
    candidates.append(Path.home() / ".cache" / "torch" / "hub" / "checkpoints" / "big-lama.pt")
    return candidates


def lama_status() -> dict[str, bool]:
    """Различает «пакет установлен» и «веса готовы» (без автозагрузки весов)."""
    installed = importlib.util.find_spec("simple_lama_inpainting") is not None
    weights = installed and any(p.is_file() for p in _lama_weights_candidates())
    return {"installed": installed, "weights": weights, "ready": installed and weights}


def lama_ready() -> bool:
    return bool(lama_status()["ready"])


def cuda_ready() -> bool:
    global _CUDA_CACHE
    if _CUDA_CACHE is None:
        try:
            import torch

            _CUDA_CACHE = bool(torch.cuda.is_available())
        except Exception:
            _CUDA_CACHE = False
    return _CUDA_CACHE


def gpu_info() -> dict[str, Any]:
    """Сведения о GPU для /metrics через nvidia-smi (без импорта torch/CUDA).

    Намеренно не вызывает `cuda_ready()`/torch: scraping /metrics не должен
    инициализировать CUDA-контекст и занимать VRAM. Без nvidia-smi — available=False.
    Вызывать из threadpool (запускает короткий подпроцесс с таймаутом).
    """
    smi = shutil.which("nvidia-smi")
    if not smi:
        return {"available": False}
    cmd = [
        smi,
        "--query-gpu=name,memory.total,memory.used",
        "--format=csv,noheader,nounits",
    ]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=2.0, check=False)
    except (OSError, subprocess.SubprocessError):
        return {"available": False}
    if proc.returncode != 0:
        return {"available": False}
    lines = [ln.strip() for ln in proc.stdout.splitlines() if ln.strip()]
    if not lines:
        return {"available": False}
    parts = [p.strip() for p in lines[0].split(",")]
    if len(parts) < 3:
        return {"available": False}
    try:
        total_mb = int(float(parts[1]))
        used_mb = int(float(parts[2]))
    except ValueError:
        return {"available": False}
    total = total_mb * 1024 * 1024
    used = min(total, max(0, used_mb * 1024 * 1024))
    return {
        "available": True,
        "name": parts[0],
        "total_bytes": total,
        "used_bytes": used,
        "free_bytes": total - used,
    }


def composite_by_mask(
    base: np.ndarray,
    pred: np.ndarray,
    mask: np.ndarray,
    *,
    sigma: float = 1.5,
) -> np.ndarray:
    """Накладывает pred на base только по маске; вне маски пиксели base не меняются."""
    if base.shape != pred.shape:
        raise ValueError("Размеры base и pred не совпадают")
    ys, xs = np.nonzero(mask)
    if ys.size == 0:
        return base.copy()
    H, W = base.shape[:2]
    margin = int(math.ceil(4.0 * max(0.5, float(sigma)))) + 2
    y0 = max(0, int(ys.min()) - margin)
    y1 = min(H, int(ys.max()) + margin + 1)
    x0 = max(0, int(xs.min()) - margin)
    x1 = min(W, int(xs.max()) + margin + 1)
    mask_roi = (mask[y0:y1, x0:x1] > 127).astype(np.float32)
    a = cv2.GaussianBlur(mask_roi, (0, 0), max(0.5, float(sigma))) * mask_roi
    out = base.copy()
    one_minus = 1.0 - a
    for c in range(3):
        ch = (
            base[y0:y1, x0:x1, c].astype(np.float32) * one_minus
            + pred[y0:y1, x0:x1, c].astype(np.float32) * a
        )
        out[y0:y1, x0:x1, c] = np.clip(ch, 0, 255).astype(np.uint8)
    return out


def inpaint(
    img: np.ndarray, mask: np.ndarray, engine: str, *, lama_side: int = LAMA_SIDE
) -> tuple[np.ndarray, str, str | None]:
    """Возвращает (результат, использованный движок, предупреждение)."""
    note = None
    mask = (mask > 127).astype(np.uint8) * 255
    if engine == "lama":
        status = lama_status()
        if not status["ready"]:
            if not status["installed"]:
                note = "LaMa не установлена — использован OpenCV"
            else:
                note = "Веса LaMa не загружены — использован OpenCV"
            engine = "opencv"
        else:
            return _inpaint_lama(img, mask, lama_side=lama_side), "lama", None
    radius = max(3, int(round(max(img.shape[:2]) / 700)))
    return cv2.inpaint(img, mask, radius, cv2.INPAINT_TELEA), "opencv", note


def _inpaint_lama(img: np.ndarray, mask: np.ndarray, *, lama_side: int = LAMA_SIDE) -> np.ndarray:
    global _LAMA
    H, W = img.shape[:2]
    scale = min(1.0, lama_side / max(H, W))
    if scale < 1.0:
        small = cv2.resize(img, (round(W * scale), round(H * scale)), interpolation=cv2.INTER_AREA)
        small_m = cv2.resize(
            mask, (small.shape[1], small.shape[0]), interpolation=cv2.INTER_NEAREST
        )
    else:
        small, small_m = img, mask

    with _LAMA_LOCK:
        if _LAMA is None:
            from simple_lama_inpainting import SimpleLama

            _LAMA = SimpleLama()
        rgb = cv2.cvtColor(small, cv2.COLOR_BGR2RGB)
        out = _LAMA(Image.fromarray(rgb), Image.fromarray(small_m).convert("L"))

    out = np.array(out.convert("RGB"))
    out = cv2.cvtColor(out, cv2.COLOR_RGB2BGR)
    if scale < 1.0:
        out = cv2.resize(out, (W, H), interpolation=cv2.INTER_CUBIC)
    # Всегда возвращаем оригинальные пиксели вне маски: выход инпейнтера
    # (LaMa или диффузионной модели) может слегка менять незамаскированную область.
    return composite_by_mask(img, out, mask, sigma=1.5)


# --------------------------------------------------------------------------- #
# Композитинг
# --------------------------------------------------------------------------- #
# По умолчанию переносится только освещение/яркость (color=0): цветовая
# коррекция — опция монтажёра, чтобы новая реклама не «плыла» по оттенку.
DEFAULT_PARAMS: dict[str, Any] = {
    "color": 0,
    "light": 55,
    "grain": 30,
    "blur": 0.6,
    "feather": 6,
    "opacity": 100,
    "stats": "shield",
}
STATS_SOURCES = frozenset({"shield", "surround", "mix"})


def _quad_points(q: Any) -> list[tuple[float, float]]:
    if not isinstance(q, (list, tuple)) or len(q) != 4:
        raise QuadError("Нужны 4 угла щита")
    pts: list[tuple[float, float]] = []
    for pt in q:
        if not isinstance(pt, (list, tuple)) or len(pt) != 2:
            raise QuadError("Некорректный угол щита")
        try:
            x, y = float(pt[0]), float(pt[1])
        except (TypeError, ValueError) as exc:
            raise QuadError("Некорректный угол щита") from exc
        if not (math.isfinite(x) and math.isfinite(y)):
            raise QuadError("Некорректный угол щита")
        pts.append((x, y))
    return pts


def _poly_points(q: Any) -> list[tuple[float, float]]:
    if not isinstance(q, (list, tuple)) or len(q) < 4 or len(q) > 32:
        raise QuadError("Нужно от 4 до 32 углов")
    pts: list[tuple[float, float]] = []
    for pt in q:
        if not isinstance(pt, (list, tuple)) or len(pt) != 2:
            raise QuadError("Некорректный угол щита")
        try:
            x, y = float(pt[0]), float(pt[1])
        except (TypeError, ValueError) as exc:
            raise QuadError("Некорректный угол щита") from exc
        if not (math.isfinite(x) and math.isfinite(y)):
            raise QuadError("Некорректный угол щита")
        pts.append((x, y))
    return pts


def order_quad(q: Any) -> list[list[float]]:
    """Автоупорядочивание углов по часовой стрелке (TL первым).

    Работает для N>=4 точек. Итог проходит validate_quad.
    """
    pts = _poly_points(q)
    n = len(pts)
    cx = sum(p[0] for p in pts) / n
    cy = sum(p[1] for p in pts) / n
    ordered = sorted(pts, key=lambda p: math.atan2(p[1] - cy, p[0] - cx))
    start = min(range(n), key=lambda i: ordered[i][0] + ordered[i][1])
    ordered = ordered[start:] + ordered[:start]
    area2 = sum(
        ordered[i][0] * ordered[(i + 1) % n][1] - ordered[(i + 1) % n][0] * ordered[i][1]
        for i in range(n)
    )
    if area2 < 0:
        ordered = [ordered[0], *reversed(ordered[1:])]
    return validate_quad([[x, y] for x, y in ordered])


def _homography_corners(pts: np.ndarray) -> np.ndarray:
    """4 точки [TL,TR,BR,BL] для гомографии из N-точечного выпуклого полигона."""
    n = len(pts)
    if n == 4:
        return pts.astype(np.float32)
    s = pts[:, 0] + pts[:, 1]
    d = pts[:, 0] - pts[:, 1]
    quad = np.array([pts[int(np.argmin(s))], pts[int(np.argmax(d))],
                     pts[int(np.argmax(s))], pts[int(np.argmin(d))]], dtype=np.float32)
    if len(np.unique(np.round(quad, 3), axis=0)) < 4:
        x1, y1 = float(pts[:, 0].min()), float(pts[:, 1].min())
        x2, y2 = float(pts[:, 0].max()), float(pts[:, 1].max())
        quad = np.array([[x1, y1], [x2, y1], [x2, y2], [x1, y2]], dtype=np.float32)
    # Упорядочиваем как TL,TR,BR,BL (по часовой, y вниз).
    c = quad.mean(axis=0)
    ang = np.arctan2(quad[:, 1] - c[1], quad[:, 0] - c[0])
    quad = quad[np.argsort(ang)]
    start = int(np.argmin(quad[:, 0] + quad[:, 1]))
    quad = np.roll(quad, -start, axis=0)
    area2 = float(sum(quad[i, 0] * quad[(i + 1) % 4, 1] - quad[(i + 1) % 4, 0] * quad[i, 1] for i in range(4)))
    if area2 < 0:
        quad = np.array([quad[0], quad[3], quad[2], quad[1]], dtype=np.float32)
    return quad.astype(np.float32)


def compose(
    base: np.ndarray,
    repl: np.ndarray,
    quad: Sequence[Sequence[float]],
    p: Mapping[str, Any],
    scale: float = 1.0,
    occluder: np.ndarray | None = None,
) -> np.ndarray:
    """Вставка replacement в quad (гомография) с цветокоррекцией и растушёвкой.

    quad — 4+ нормализованные точки (выпуклый полигон); для гомографии
    берутся 4 крайних угла, для маски — весь полигон.
    scale — preview/full для px-параметров.
    occluder — маска 0/255 объектов перед щитом (провода, ветки): там альфа
    обнуляется, и остаются пиксели исходника.
    stats — откуда брать статистику цвета/света/зерна: «shield» (внутри щита,
    по умолчанию), «surround» (кольцо вокруг щита) или «mix» (щит + окружение).
    Обработка идёт только по ROI (bbox quad + отступ под растушёвку/освещение),
    поэтому память и время не зависят от площади всего кадра.
    """
    H, W = base.shape[:2]
    poly_dst = np.array([[float(x) * W, float(y) * H] for x, y in quad], dtype=np.float32)
    if len(poly_dst) < 4 or not np.isfinite(poly_dst).all() or cv2.contourArea(poly_dst) < 25:
        raise ValueError("Область щита слишком мала или вырождена")
    dst = _homography_corners(poly_dst)

    opacity = max(0.0, min(1.0, float(p.get("opacity", 100)) / 100.0))
    if opacity <= 0.0:
        return base.copy()

    k_color = max(0.0, min(1.0, float(p.get("color", 0)) / 100.0))
    k_light = max(0.0, min(1.0, float(p.get("light", 0)) / 100.0))
    f = max(0.0, float(p.get("feather", 0)) * scale)
    sigma_light = max(W, H) / 45.0
    blur_px = max(0.0, float(p.get("blur", 0)) * scale)
    grain = max(0.0, min(1.0, float(p.get("grain", 0)) / 100.0))
    stats = str(p.get("stats", "shield"))
    if stats not in STATS_SOURCES:
        raise ValueError(f"Неизвестный источник статистики: {stats}")

    bbox_w = max(1.0, float(poly_dst[:, 0].max() - poly_dst[:, 0].min()))
    bbox_h = max(1.0, float(poly_dst[:, 1].max() - poly_dst[:, 1].min()))
    # Ширина кольца окружения для stats=surround/mix (в пикселях кадра).
    ring_px = 0
    if stats != "shield":
        ring_px = max(6, min(160, int(round(0.08 * max(bbox_w, bbox_h)))))

    # Отступ ROI: гауссианы в OpenCV используют ядро радиуса ~4σ.
    margin = 2
    if ring_px:
        margin = max(margin, ring_px + 2)
    if f > 0.3:
        margin = max(margin, int(math.ceil(4.0 * f)) + 2)
    if k_light > 0:
        margin = max(margin, int(math.ceil(4.0 * sigma_light)) + 2)
    x0 = max(0, int(math.floor(float(poly_dst[:, 0].min()))) - margin)
    x1 = min(W, int(math.ceil(float(poly_dst[:, 0].max()))) + margin)
    y0 = max(0, int(math.floor(float(poly_dst[:, 1].min()))) - margin)
    y1 = min(H, int(math.ceil(float(poly_dst[:, 1].max()))) + margin)
    if x1 <= x0 or y1 <= y0:
        raise ValueError("Область щита вне кадра")
    rw, rh = x1 - x0, y1 - y0
    # Окклюдер (провода/ветки поверх щита) готовим один раз по ROI:
    # он и обнуляет альфу, и исключается из статистики цвета/освещения.
    occ_alpha = None
    if occluder is not None:
        occ = occluder
        if occ.ndim == 3:
            occ = cv2.cvtColor(occ, cv2.COLOR_BGR2GRAY)
        if occ.shape[:2] != (H, W):
            occ = cv2.resize(occ, (W, H), interpolation=cv2.INTER_NEAREST)
        occ_alpha = np.clip(occ[y0:y1, x0:x1].astype(np.float32) / 255.0, 0.0, 1.0)

    # Префильтрация замены, если она заметно крупнее целевого щита:
    # убирает алиасинг предпросмотра и ускоряет warp.
    target_w = 0.5 * (float(np.hypot(*(dst[1] - dst[0]))) + float(np.hypot(*(dst[2] - dst[3]))))
    target_h = 0.5 * (float(np.hypot(*(dst[3] - dst[0]))) + float(np.hypot(*(dst[2] - dst[1]))))
    repl_work = repl
    oh, ow = repl.shape[:2]
    max_w = max(8, int(math.ceil(target_w * 2.0)))
    max_h = max(8, int(math.ceil(target_h * 2.0)))
    if ow > max_w or oh > max_h:
        nw, nh = min(ow, max_w), min(oh, max_h)
        if nw != ow or nh != oh:
            repl_work = cv2.resize(repl, (nw, nh), interpolation=cv2.INTER_AREA)
            oh, ow = nh, nw

    src = np.array([[0, 0], [ow - 1, 0], [ow - 1, oh - 1], [0, oh - 1]], dtype=np.float32)
    M = cv2.getPerspectiveTransform(src, dst)
    T = np.array([[1.0, 0.0, -float(x0)], [0.0, 1.0, -float(y0)], [0.0, 0.0, 1.0]])
    warped = cv2.warpPerspective(
        repl_work, T @ M.astype(np.float64), (rw, rh), flags=cv2.INTER_LINEAR
    )

    qm = np.zeros((rh, rw), np.uint8)
    dst_roi = poly_dst - np.array([x0, y0], dtype=np.float32)
    cv2.fillPoly(qm, [dst_roi.astype(np.int32)], 255)
    sel = qm > 0
    if not sel.any():
        raise ValueError("Область щита вне кадра")
    # Статистика цвета/освещения/зерна не учится на проводах и ветках поверх
    # щита. Источник: сам щит (shield), кольцо вокруг него (surround) или оба (mix).
    stats_sel = sel
    if stats != "shield":
        kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (2 * ring_px + 1, 2 * ring_px + 1))
        ring = (cv2.dilate(qm, kernel) > 0) & ~sel
        if occ_alpha is not None:
            ring &= occ_alpha <= 0.5
        stats_sel = ring if stats == "surround" else (sel | ring)
    if occ_alpha is not None:
        stats_sel = stats_sel & (occ_alpha <= 0.5)
    if not stats_sel.any():
        stats_sel = sel

    base_roi = np.ascontiguousarray(base[y0:y1, x0:x1])

    if k_color > 0:
        # Перенос статистики цвета (Reinhard, LAB) по области щита.
        lab_w = cv2.cvtColor(warped, cv2.COLOR_BGR2LAB)
        lab_b = cv2.cvtColor(base_roi, cv2.COLOR_BGR2LAB)
        for c in range(3):
            wv = lab_w[..., c][stats_sel]
            bv = lab_b[..., c][stats_sel]
            mw = float(wv.mean())
            sw = float(wv.std()) + 1e-6
            mb = float(bv.mean())
            sb = float(bv.std()) + 1e-6
            gain = (1.0 - k_color) + k_color * (sb / sw)
            chan = lab_w[..., c].astype(np.float32)
            chan = (chan - mw) * gain + mw + k_color * (mb - mw)
            lab_w[..., c] = np.clip(chan, 0, 255).astype(np.uint8)
            del chan
        warped = cv2.cvtColor(lab_w, cv2.COLOR_LAB2BGR)
        del lab_w, lab_b

    if k_light > 0:
        # Перенос локального освещения (затенения) со старого щита.
        base_lab = cv2.cvtColor(base_roi, cv2.COLOR_BGR2LAB)
        Lb = base_lab[..., 0].astype(np.float32)
        del base_lab
        shade_mask = sel
        if occ_alpha is not None:
            shade_mask = sel & (occ_alpha <= 0.5)
            if not shade_mask.any():
                shade_mask = sel
        m = shade_mask.astype(np.float32)
        # sigma_light — низкочастотное поле (≈ сторона кадра / 45). Считаем его
        # на уменьшенной копии ROI, чтобы ядро в сотни пикселей не тормозило
        # полный композит; результат масштабируется обратно билинейно.
        down = max(1, min(8, int(sigma_light / 4.0)))
        if down > 1:
            small_w, small_h = max(1, rw // down), max(1, rh // down)
            sig_s = sigma_light / down
            num_s = cv2.resize(Lb * m, (small_w, small_h), interpolation=cv2.INTER_AREA)
            den_s = cv2.resize(m, (small_w, small_h), interpolation=cv2.INTER_AREA)
            num = cv2.resize(
                cv2.GaussianBlur(num_s, (0, 0), sig_s), (rw, rh), interpolation=cv2.INTER_LINEAR
            )
            den = cv2.resize(
                cv2.GaussianBlur(den_s, (0, 0), sig_s), (rw, rh), interpolation=cv2.INTER_LINEAR
            )
            del num_s, den_s
        else:
            num = cv2.GaussianBlur(Lb * m, (0, 0), sigma_light)
            den = cv2.GaussianBlur(m, (0, 0), sigma_light)
        shade = np.clip(Lb / (num / (den + 1e-6) + 1e-6), 0.45, 1.7)
        del Lb, m, num, den
        wlab = cv2.cvtColor(warped, cv2.COLOR_BGR2LAB)
        L = wlab[..., 0].astype(np.float32)
        L *= (1.0 - k_light) + k_light * shade
        wlab[..., 0] = np.clip(L, 0, 255).astype(np.uint8)
        warped = cv2.cvtColor(wlab, cv2.COLOR_LAB2BGR)
        del wlab, L, shade

    if blur_px > 0.05:
        warped = cv2.GaussianBlur(warped, (0, 0), blur_px)

    if grain > 0:
        gray = cv2.cvtColor(base_roi, cv2.COLOR_BGR2GRAY).astype(np.float32)
        ref = gray - cv2.GaussianBlur(gray, (0, 0), 1.2)
        sigma_n = grain * float(np.clip(ref[stats_sel].std(), 1.5, 10.0))
        rng = np.random.default_rng(7)
        noise = np.asarray(rng.normal(0, sigma_n, (rh, rw)), dtype=np.float32)
        for c in range(3):
            ch = warped[..., c].astype(np.float32) + noise
            warped[..., c] = np.clip(ch, 0, 255).astype(np.uint8)
            del ch
        del gray, ref, noise

    alpha: np.ndarray = qm.astype(np.float32) / 255.0
    del qm
    if f > 0.3:
        alpha = np.asarray(cv2.GaussianBlur(alpha, (0, 0), f), dtype=np.float32)
    if opacity < 1.0:
        alpha *= opacity
    if occ_alpha is not None:
        alpha *= 1.0 - occ_alpha
        del occ_alpha

    out = base.copy()
    out_roi = out[y0:y1, x0:x1]
    one_minus = 1.0 - alpha
    for c in range(3):
        ch = (
            base_roi[..., c].astype(np.float32) * one_minus
            + warped[..., c].astype(np.float32) * alpha
        )
        out_roi[..., c] = np.clip(ch, 0, 255).astype(np.uint8)
        del ch
    return out


def compose_preview(
    base: np.ndarray,
    repl: np.ndarray,
    quad: Sequence[Sequence[float]],
    p: Mapping[str, Any],
    preview_side: int = 1400,
    occluder: np.ndarray | None = None,
) -> np.ndarray:
    """Живой предпросмотр: тот же compose(), но на уменьшенном кадре (scale)."""
    H, W = base.shape[:2]
    k = min(1.0, preview_side / max(H, W))
    if k < 1.0:
        size = (max(1, round(W * k)), max(1, round(H * k)))
        base = cv2.resize(base, size, interpolation=cv2.INTER_AREA)
        if occluder is not None:
            occluder = cv2.resize(occluder, size, interpolation=cv2.INTER_NEAREST)
    return compose(base, repl, quad, p, scale=k, occluder=occluder)
