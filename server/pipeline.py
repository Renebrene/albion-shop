from __future__ import annotations

import io
import threading

import cv2
import numpy as np
from PIL import Image, ImageOps

MAX_SIDE = 4096
LAMA_SIDE = 2048

_LAMA = None
_LAMA_LOCK = threading.Lock()
_CUDA_CACHE: bool | None = None


def imread(path) -> np.ndarray:
    data = np.fromfile(str(path), dtype=np.uint8)
    img = cv2.imdecode(data, cv2.IMREAD_COLOR)
    if img is None:
        raise ValueError(f"Не удалось прочитать изображение: {path}")
    return img


def imwrite(path, img: np.ndarray, params=None) -> None:
    ext = "." + str(path).rsplit(".", 1)[-1]
    ok, buf = cv2.imencode(ext, img, params or [])
    if not ok:
        raise ValueError(f"Не удалось закодировать {path}")
    buf.tofile(str(path))


def save_upload(raw: bytes, path) -> tuple[int, int]:
    """EXIF-ориентация, альфа на белом, кап разрешения, нормализация в PNG."""
    pil = Image.open(io.BytesIO(raw))
    pil = ImageOps.exif_transpose(pil)
    if pil.mode in ("RGBA", "LA", "P"):
        pil = pil.convert("RGBA")
        bg = Image.new("RGB", pil.size, (255, 255, 255))
        bg.paste(pil, mask=pil.split()[-1])
        pil = bg
    else:
        pil = pil.convert("RGB")
    w, h = pil.size
    if max(w, h) > MAX_SIDE:
        s = MAX_SIDE / max(w, h)
        pil = pil.resize((round(w * s), round(h * s)), Image.LANCZOS)
    pil.save(str(path), "PNG")
    return pil.size


def lama_ready() -> bool:
    try:
        import simple_lama_inpainting  # noqa: F401
        return True
    except Exception:
        return False


def cuda_ready() -> bool:
    global _CUDA_CACHE
    if _CUDA_CACHE is None:
        try:
            import torch
            _CUDA_CACHE = bool(torch.cuda.is_available())
        except Exception:
            _CUDA_CACHE = False
    return _CUDA_CACHE


def inpaint(img: np.ndarray, mask: np.ndarray, engine: str) -> tuple[np.ndarray, str, str | None]:
    """Возвращает (результат, использованный движок, предупреждение)."""
    note = None
    if engine == "lama":
        if not lama_ready():
            engine, note = "opencv", "LaMa не установлена — использован OpenCV"
        else:
            return _inpaint_lama(img, mask), "lama", None
    radius = max(3, int(round(max(img.shape[:2]) / 700)))
    return cv2.inpaint(img, mask, radius, cv2.INPAINT_TELEA), "opencv", note


def _inpaint_lama(img: np.ndarray, mask: np.ndarray) -> np.ndarray:
    global _LAMA
    H, W = img.shape[:2]
    scale = min(1.0, LAMA_SIDE / max(H, W))
    if scale < 1.0:
        small = cv2.resize(img, (round(W * scale), round(H * scale)), interpolation=cv2.INTER_AREA)
        small_m = cv2.resize(mask, (small.shape[1], small.shape[0]), interpolation=cv2.INTER_NEAREST)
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
        # вне маски сохраняем оригинальные пиксели, шов прячем растушёвкой 1.5px
        a = cv2.GaussianBlur(mask.astype(np.float32) / 255.0, (0, 0), 1.5)[..., None]
        out = np.clip(img.astype(np.float32) * (1 - a) + out.astype(np.float32) * a, 0, 255).astype(np.uint8)
    return out


DEFAULT_PARAMS = {"color": 70, "light": 55, "grain": 30, "blur": 0.6, "feather": 6, "opacity": 100}


def compose(base: np.ndarray, repl: np.ndarray, quad: list, p: dict, scale: float = 1.0) -> np.ndarray:
    """quad — 4 нормализованные точки [TL,TR,BR,BL]; scale — preview/full для px-параметров."""
    H, W = base.shape[:2]
    dst = np.float32([[float(x) * W, float(y) * H] for x, y in quad])
    if cv2.contourArea(dst) < 25:
        raise ValueError("Область щита слишком мала или вырождена")
    rh, rw = repl.shape[:2]
    src = np.float32([[0, 0], [rw - 1, 0], [rw - 1, rh - 1], [0, rh - 1]])
    M = cv2.getPerspectiveTransform(src, dst)
    warped = cv2.warpPerspective(repl, M, (W, H), flags=cv2.INTER_LINEAR)

    qm = np.zeros((H, W), np.uint8)
    cv2.fillPoly(qm, [dst.astype(np.int32)], 255)
    sel = qm > 0
    if not sel.any():
        raise ValueError("Область щита вне кадра")

    k_color = float(p.get("color", 0)) / 100.0
    k_light = float(p.get("light", 0)) / 100.0
    lab_w = cv2.cvtColor(warped, cv2.COLOR_BGR2LAB).astype(np.float32)
    lab_b = None
    if k_color > 0 or k_light > 0:
        lab_b = cv2.cvtColor(base, cv2.COLOR_BGR2LAB).astype(np.float32)

    if k_color > 0:  # перенос статистики цвета (Reinhard, LAB) по области щита
        for c in range(3):
            wv, bv = lab_w[..., c][sel], lab_b[..., c][sel]
            mw, sw = float(wv.mean()), float(wv.std()) + 1e-6
            mb, sb = float(bv.mean()), float(bv.std()) + 1e-6
            gain = (1 - k_color) + k_color * (sb / sw)
            lab_w[..., c] = (lab_w[..., c] - mw) * gain + mw + k_color * (mb - mw)

    if k_light > 0:  # перенос локального освещения (затенения) со старого щита
        Lb = lab_b[..., 0]
        m = sel.astype(np.float32)
        sigma = max(W, H) / 45.0
        num = cv2.GaussianBlur(Lb * m, (0, 0), sigma)
        den = cv2.GaussianBlur(m, (0, 0), sigma) + 1e-6
        shade = np.clip(Lb / (num / den + 1e-6), 0.45, 1.7)
        lab_w[..., 0] *= (1 - k_light) + k_light * shade

    warped = cv2.cvtColor(np.clip(lab_w, 0, 255).astype(np.uint8), cv2.COLOR_LAB2BGR)

    b = float(p.get("blur", 0)) * scale
    if b > 0.05:
        warped = cv2.GaussianBlur(warped, (0, 0), b)

    g = float(p.get("grain", 0)) / 100.0
    if g > 0:
        gray = cv2.cvtColor(base, cv2.COLOR_BGR2GRAY).astype(np.float32)
        ref = gray - cv2.GaussianBlur(gray, (0, 0), 1.2)
        sigma_n = g * float(np.clip(ref[sel].std(), 1.5, 10.0))
        noise = np.random.default_rng(7).normal(0, sigma_n, (H, W, 1)).astype(np.float32)
        warped = np.clip(warped.astype(np.float32) + noise, 0, 255).astype(np.uint8)

    alpha = qm.astype(np.float32) / 255.0
    f = float(p.get("feather", 0)) * scale
    if f > 0.3:
        alpha = cv2.GaussianBlur(alpha, (0, 0), f)
    alpha = np.clip(alpha * (float(p.get("opacity", 100)) / 100.0), 0, 1)[..., None]

    out = base.astype(np.float32) * (1 - alpha) + warped.astype(np.float32) * alpha
    return np.clip(out, 0, 255).astype(np.uint8)
