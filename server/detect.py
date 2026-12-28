"""Автопоиск щита (план 4.3): ML-детектор на ONNX через OpenCV DNN + контурный fallback.

ML-путь не требует torch/ultralytics: достаточно `opencv-python-headless` и
ONNX-файла YOLO-World (по умолчанию `models/billboard-yolov8s-worldv2.onnx`,
в репозитории не хранится — экспортируется `scripts/export_detector.py` из
`albion-photobase`). Модель даёт bbox щита в координатах исходника; затем
bbox уточняется до четырёхугольника по доминирующим прямым сторонам (LSD).

Если ONNX-файла нет или движок задан `classic`, работает эвристический
контурный детектор: он рассчитан на чистые сцены/синтетику, на городских
фото его точность ограничена (см. docs/IMPLEMENTATION_PLAN.md, 4.3).

Все координаты наружу — нормализованные [0..1], углы [TL, TR, BR, BL] по
часовой стрелке; результат проходит `pipeline.order_quad`/`validate_quad`.
"""

from __future__ import annotations

import logging
import math
import threading
import time
from pathlib import Path
from typing import Any

import cv2
import numpy as np

from .pipeline import QuadError, order_quad

log = logging.getLogger("server.detect")

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_MODEL = ROOT / "models" / "billboard-yolov8s-worldv2.onnx"
INPUT_SIZE = 640
NMS_IOU = 0.45
# Оставляем крупнейший щит и сравнимые с ним (как в albion-photobase: второй
# кадр/фоновая вывеска меньше 12% площади главного — шум).
MIN_CANDIDATE_RATIO = 0.12
CLASSES = ("billboard", "digital billboard screen", "advertising screen")

Box = list[float]  # [x1, y1, x2, y2] в пикселях исходника
Quad = list[list[float]]  # 4×[x, y] в долях кадра


class DetectorError(RuntimeError):
    """Детектор недоступен: нет/битая ONNX-модель или ошибка инференса."""


_models: dict[str, Any] = {}
_models_lock = threading.Lock()
_infer_lock = threading.Lock()


def resolve_model_path(model_path: str | Path | None) -> Path:
    """Абсолютный путь к ONNX-модели (относительные пути — от корня проекта)."""
    p = Path(model_path) if model_path else DEFAULT_MODEL
    if not p.is_absolute():
        p = ROOT / p
    return p


def _model_exists(path: Path) -> bool:
    try:
        return path.is_file() and path.stat().st_size > 1024
    except OSError:
        return False


def status(
    model_path: str | Path | None = None,
    *,
    engine: str = "auto",
    conf: float = 0.4,
) -> dict[str, Any]:
    """Состояние детектора для /caps (без загрузки модели в память)."""
    path = resolve_model_path(model_path)
    has_model = _model_exists(path)
    if engine == "classic":
        active: str | None = "classic"
    elif engine == "ml":
        active = "ml-onnx" if has_model else None
    else:
        active = "ml-onnx" if has_model else "classic"
    return {
        "engine": engine,
        "active": active,
        "ml": has_model,
        "classic": True,
        "model": path.name,
        "conf": round(float(conf), 2),
        "classes": list(CLASSES),
    }


# --------------------------------------------------------------------------- #
# ML-путь: YOLO-World ONNX (OpenCV DNN)
# --------------------------------------------------------------------------- #
def _load_net(path: Path) -> Any:
    key = str(path.resolve())
    with _models_lock:
        net = _models.get(key)
        if net is None:
            try:
                net = cv2.dnn.readNetFromONNX(key)
            except cv2.error as exc:
                raise DetectorError(f"Не удалось загрузить модель детектора: {path.name}") from exc
            _models[key] = net
        return net


def _letterbox(img: np.ndarray, size: int = INPUT_SIZE) -> tuple[np.ndarray, float, int, int]:
    """Пропорциональное вписывание в квадрат size×size (серые поля 114)."""
    h, w = img.shape[:2]
    r = min(size / max(1, w), size / max(1, h))
    nw, nh = max(1, round(w * r)), max(1, round(h * r))
    interp = cv2.INTER_AREA if r < 1 else cv2.INTER_LINEAR
    resized = cv2.resize(img, (nw, nh), interpolation=interp)
    canvas = np.full((size, size, 3), 114, np.uint8)
    dx, dy = (size - nw) // 2, (size - nh) // 2
    canvas[dy : dy + nh, dx : dx + nw] = resized
    return canvas, r, dx, dy


def _box_area(box: Any) -> float:
    x1, y1, x2, y2 = (float(v) for v in box)
    return max(0.0, x2 - x1) * max(0.0, y2 - y1)


def _iou(a: Any, b: Any) -> float:
    ax1, ay1, ax2, ay2 = (float(v) for v in a)
    bx1, by1, bx2, by2 = (float(v) for v in b)
    ix = max(0.0, min(ax2, bx2) - max(ax1, bx1))
    iy = max(0.0, min(ay2, by2) - max(ay1, by1))
    inter = ix * iy
    union = _box_area(a) + _box_area(b) - inter
    return inter / union if union > 0 else 0.0


def decode_predictions(
    output: Any,
    *,
    scale: float,
    dx: int,
    dy: int,
    width: int,
    height: int,
    conf: float,
    nms_iou: float = NMS_IOU,
) -> list[dict[str, Any]]:
    """Разбирает выход YOLO-World (1, 4+C, N) → bbox в пикселях исходника.

    Формат YOLOv8 без objectness: [cx, cy, w, h, score_класса_0 …]. Координаты
    выхода — в пикселях letterbox-входа 640×640; пересчёт обратно в оригинал:
    (v - dx) / scale. Дубликаты одного щита подавляются NMS.
    """
    arr = np.asarray(output, dtype=np.float32)
    if arr.ndim == 3:
        arr = arr[0]
    if arr.ndim != 2:
        raise DetectorError("Неожиданный формат выхода модели детектора")
    channels = 4 + len(CLASSES)
    # Обычно (4+C, N); поддерживаем и транспонированный (N, 4+C).
    if arr.shape[0] != channels and (arr.shape[1] == channels or arr.shape[0] > arr.shape[1]):
        arr = arr.T
    if arr.shape[0] < 5 or arr.shape[1] == 0:
        raise DetectorError("Неожиданный формат выхода модели детектора")

    boxes_xywh = arr[:4]
    cls_scores = arr[4:]
    if cls_scores.shape[0] > 1:
        cls_idx = np.argmax(cls_scores, axis=0)
        scores = cls_scores[cls_idx, np.arange(cls_scores.shape[1])]
    else:
        cls_idx = np.zeros(cls_scores.shape[1], dtype=np.int64)
        scores = cls_scores[0]

    picked: list[dict[str, Any]] = []
    for i in np.nonzero(scores >= conf)[0]:
        cx, cy, bw, bh = (float(v) for v in boxes_xywh[:, i])
        x1 = (cx - bw / 2.0 - dx) / scale
        y1 = (cy - bh / 2.0 - dy) / scale
        x2 = (cx + bw / 2.0 - dx) / scale
        y2 = (cy + bh / 2.0 - dy) / scale
        x1, x2 = max(0.0, min(float(width), x1)), max(0.0, min(float(width), x2))
        y1, y2 = max(0.0, min(float(height), y1)), max(0.0, min(float(height), y2))
        if x2 - x1 < 2.0 or y2 - y1 < 2.0:
            continue
        ci = int(cls_idx[i])
        picked.append(
            {
                "box": [x1, y1, x2, y2],
                "score": round(float(scores[i]), 4),
                "label": CLASSES[ci] if 0 <= ci < len(CLASSES) else f"class {ci}",
            }
        )

    picked.sort(key=lambda item: -float(item["score"]))
    kept: list[dict[str, Any]] = []
    for item in picked:
        if all(_iou(item["box"], prev["box"]) <= nms_iou for prev in kept):
            kept.append(item)
    return kept


def _containment(a: Any, b: Any) -> float:
    """Доля меньшего из двух боксов, попадающая в пересечение."""
    ax1, ay1, ax2, ay2 = (float(v) for v in a)
    bx1, by1, bx2, by2 = (float(v) for v in b)
    ix = max(0.0, min(ax2, bx2) - max(ax1, bx1))
    iy = max(0.0, min(ay2, by2) - max(ay1, by1))
    smaller = min(_box_area(a), _box_area(b))
    return (ix * iy) / smaller if smaller > 0 else 0.0


def select_candidates(
    items: list[dict[str, Any]],
    *,
    max_candidates: int = 3,
    min_ratio: float = MIN_CANDIDATE_RATIO,
) -> list[dict[str, Any]]:
    """Крупнейший щит первым + сравнимые по площади (не больше max_candidates).

    Вложенные боксы (часть того же щита) и дубли отбрасываются.
    """
    if not items:
        return []
    ranked = sorted(items, key=lambda item: -_box_area(item["box"]))
    largest = _box_area(ranked[0]["box"])
    threshold = largest * max(0.0, float(min_ratio)) if largest > 0 else 0.0
    selected: list[dict[str, Any]] = []
    for item in ranked:
        if _box_area(item["box"]) < threshold:
            continue
        if any(_containment(item["box"], prev["box"]) > 0.8 for prev in selected):
            continue
        selected.append(item)
        if len(selected) >= max(1, max_candidates):
            break
    return selected


def _order_px(pts: np.ndarray) -> np.ndarray:
    """Углы в порядке TL → TR → BR → BL (для пиксельных координат)."""
    pts = np.asarray(pts, dtype=np.float32).reshape(4, 2)
    cx, cy = pts[:, 0].mean(), pts[:, 1].mean()
    order = np.argsort(np.arctan2(pts[:, 1] - cy, pts[:, 0] - cx))
    pts = pts[order]
    start = int(np.argmin(pts[:, 0] + pts[:, 1]))
    pts = np.roll(pts, -start, axis=0)
    area2 = sum(
        float(pts[i, 0] * pts[(i + 1) % 4, 1] - pts[(i + 1) % 4, 0] * pts[i, 1]) for i in range(4)
    )
    if area2 < 0:
        pts = np.array([pts[0], pts[3], pts[2], pts[1]], dtype=np.float32)
    return pts


def _quad_area(pts: np.ndarray) -> float:
    return 0.5 * abs(
        sum(
            float(pts[i, 0] * pts[(i + 1) % 4, 1] - pts[(i + 1) % 4, 0] * pts[i, 1])
            for i in range(4)
        )
    )


def _line_intersection(
    a: tuple[float, float, float, float], b: tuple[float, float, float, float]
) -> tuple[float, float] | None:
    """Пересечение двух прямых, заданных точкой и направляющим вектором (x, y, vx, vy)."""
    ax, ay, avx, avy = a
    bx, by, bvx, bvy = b
    det = avx * (-bvy) - (-bvx) * avy
    if abs(det) < 1e-8:
        return None
    t = ((bx - ax) * (-bvy) - (-bvx) * (by - ay)) / det
    return ax + t * avx, ay + t * avy


def _side_line(
    segments: list[tuple[float, float, float, float, float]],
    side: str,
    bx1: float,
    by1: float,
    bx2: float,
    by2: float,
) -> tuple[float, float, float, float] | None:
    """Прямая стороны щита по сегментам LSD рядом с соответствующей гранью bbox."""
    bw, bh = max(1.0, bx2 - bx1), max(1.0, by2 - by1)
    inliers: list[tuple[float, float, float, float, float]] = []
    for sx1, sy1, sx2, sy2, length in segments:
        dx, dy = sx2 - sx1, sy2 - sy1
        mx, my = (sx1 + sx2) / 2.0, (sy1 + sy2) / 2.0
        rel_x, rel_y = (mx - bx1) / bw, (my - by1) / bh
        ang = abs(math.degrees(math.atan2(dy, dx)))
        if side == "top":
            near = -0.16 <= rel_y <= 0.13
            aligned = ang <= 18 or ang >= 162
        elif side == "bottom":
            near = 0.87 <= rel_y <= 1.16
            aligned = ang <= 18 or ang >= 162
        elif side == "left":
            near = -0.16 <= rel_x <= 0.13
            aligned = 72 <= ang <= 108
        else:
            near = 0.87 <= rel_x <= 1.16
            aligned = 72 <= ang <= 108
        if near and aligned:
            inliers.append((sx1, sy1, sx2, sy2, length))
    if not inliers:
        return None
    pts = np.array([[p[0], p[1]] for p in inliers] + [[p[2], p[3]] for p in inliers], np.float32)
    vx, vy, x, y = cv2.fitLine(pts, cv2.DIST_HUBER, 0, 0.01, 0.01).reshape(4)
    return float(x), float(y), float(vx), float(vy)


def refine_quad(img: np.ndarray, bbox: Any, *, pad: float = 0.07) -> np.ndarray:
    """Уточняет bbox щита до четырёхугольника по прямым сторонам (LSD).

    Ищет длинные отрезки вблизи каждой грани bbox, фитит четыре прямые и
    пересекает соседние. Если стороны не найдены или четырёхугольник
    вырожден/выходит за разумные пределы, возвращает углы самого bbox.
    """
    h, w = img.shape[:2]
    x1, y1, x2, y2 = (float(v) for v in bbox)
    fallback = np.array([[x1, y1], [x2, y1], [x2, y2], [x1, y2]], dtype=np.float32)
    bw, bh = x2 - x1, y2 - y1
    if bw < 12 or bh < 12:
        return fallback
    px, py = bw * pad, bh * pad
    cx1, cy1 = max(0, int(round(x1 - px))), max(0, int(round(y1 - py)))
    cx2, cy2 = min(w, int(round(x2 + px))), min(h, int(round(y2 + py)))
    crop = img[cy1:cy2, cx1:cx2]
    ch, cw = crop.shape[:2]
    if cw < 20 or ch < 20:
        return fallback
    gray = cv2.cvtColor(crop, cv2.COLOR_BGR2GRAY)
    gray = cv2.GaussianBlur(gray, (5, 5), 0)
    try:
        lsd = cv2.createLineSegmentDetector(cv2.LSD_REFINE_STD)
        lines = lsd.detect(gray)[0]
    except cv2.error:
        lines = None
    if lines is None:
        return fallback
    segments: list[tuple[float, float, float, float, float]] = []
    min_len = 0.17 * min(bw, bh)
    for sx1, sy1, sx2, sy2 in lines.reshape(-1, 4):
        length = math.hypot(float(sx2) - float(sx1), float(sy2) - float(sy1))
        if length >= min_len:
            segments.append((float(sx1), float(sy1), float(sx2), float(sy2), float(length)))
    if not segments:
        return fallback
    bx1, by1, bx2, by2 = x1 - cx1, y1 - cy1, x2 - cx1, y2 - cy1
    lines_by_side = {
        "top": _side_line(segments, "top", bx1, by1, bx2, by2),
        "bottom": _side_line(segments, "bottom", bx1, by1, bx2, by2),
        "left": _side_line(segments, "left", bx1, by1, bx2, by2),
        "right": _side_line(segments, "right", bx1, by1, bx2, by2),
    }
    defaults = {
        "top": (bx1, by1, 1.0, 0.0),
        "bottom": (bx1, by2, 1.0, 0.0),
        "left": (bx1, by1, 0.0, 1.0),
        "right": (bx2, by1, 0.0, 1.0),
    }
    sides = {k: (v if v is not None else defaults[k]) for k, v in lines_by_side.items()}
    tl = _line_intersection(sides["top"], sides["left"])
    tr = _line_intersection(sides["top"], sides["right"])
    br = _line_intersection(sides["bottom"], sides["right"])
    bl = _line_intersection(sides["bottom"], sides["left"])
    if any(pt is None for pt in (tl, tr, br, bl)):
        return fallback
    quad = np.array([tl, tr, br, bl], dtype=np.float32) + np.array([cx1, cy1], np.float32)
    # Выпуклость: все повороты одного знака.
    signs = []
    for i in range(4):
        ax, ay = quad[i]
        bx, by = quad[(i + 1) % 4]
        cx_, cy_ = quad[(i + 2) % 4]
        signs.append((bx - ax) * (cy_ - by) - (by - ay) * (cx_ - bx))
    if not (all(v > 1e-3 for v in signs) or all(v < -1e-3 for v in signs)):
        return fallback
    area = _quad_area(quad)
    if area < 0.6 * bw * bh or area > 1.35 * bw * bh:
        return fallback
    mx, my = bw * (pad + 0.06), bh * (pad + 0.06)
    if not all(
        (x1 - mx <= float(pt[0]) <= x2 + mx and y1 - my <= float(pt[1]) <= y2 + my) for pt in quad
    ):
        return fallback
    quad[:, 0] = np.clip(quad[:, 0], 0, w - 1)
    quad[:, 1] = np.clip(quad[:, 1], 0, h - 1)
    return _order_px(quad)


def _normalized_quad(pts_px: np.ndarray, width: int, height: int) -> Quad:
    raw = [[float(x) / width, float(y) / height] for x, y in pts_px]
    rounded = [[round(x, 5), round(y, 5)] for x, y in raw]
    try:
        return order_quad(rounded)
    except QuadError:
        return order_quad([[float(x), float(y)] for x, y in raw])


def detect_ml(
    img: np.ndarray,
    model_path: str | Path | None,
    *,
    conf: float = 0.4,
    max_candidates: int = 3,
) -> list[dict[str, Any]]:
    """YOLO-World ONNX → bbox → уточнённый quad для каждого кандидата."""
    path = resolve_model_path(model_path)
    if not _model_exists(path):
        raise DetectorError(
            f"ONNX-модель детектора не найдена: {path} "
            "(экспортируйте scripts/export_detector.py или включите classic)"
        )
    net = _load_net(path)
    h, w = img.shape[:2]
    canvas, scale, dx, dy = _letterbox(img)
    blob = cv2.dnn.blobFromImage(
        canvas, 1.0 / 255.0, (INPUT_SIZE, INPUT_SIZE), swapRB=True, crop=False
    )
    try:
        with _infer_lock:
            net.setInput(blob)
            output = net.forward()
    except cv2.error as exc:
        raise DetectorError("Ошибка инференса модели детектора") from exc
    items = decode_predictions(output, scale=scale, dx=dx, dy=dy, width=w, height=h, conf=conf)
    selected = select_candidates(items, max_candidates=max_candidates)
    result: list[dict[str, Any]] = []
    for item in selected:
        quad = _normalized_quad(refine_quad(img, item["box"]), w, h)
        result.append(
            {
                "quad": quad,
                "score": float(item["score"]),
                "label": str(item["label"]),
                "box": [round(float(v), 1) for v in item["box"]],
            }
        )
    return result


# --------------------------------------------------------------------------- #
# Контурный fallback (без модели)
# --------------------------------------------------------------------------- #
def _edge_support(
    p1: np.ndarray, p2: np.ndarray, edges_d: np.ndarray, width: int, height: int
) -> float:
    length = float(np.hypot(float(p2[0] - p1[0]), float(p2[1] - p1[1])))
    n = max(6, int(length / 6))
    hits = 0
    for i in range(n + 1):
        t = i / n
        x = int(round(float(p1[0] + (p2[0] - p1[0]) * t)))
        y = int(round(float(p1[1] + (p2[1] - p1[1]) * t)))
        if 0 <= x < width and 0 <= y < height and edges_d[y, x] > 0:
            hits += 1
    return hits / (n + 1)


def _order_and_check(quad: np.ndarray) -> np.ndarray | None:
    """Выпуклый четырёхугольник по часовой стрелке или None."""
    pts = _order_px(quad)
    signs = []
    for i in range(4):
        ax, ay = (float(v) for v in pts[i])
        bx, by = (float(v) for v in pts[(i + 1) % 4])
        cx, cy = (float(v) for v in pts[(i + 2) % 4])
        signs.append((bx - ax) * (cy - by) - (by - ay) * (cx - bx))
    if not (all(v > 1e-3 for v in signs) or all(v < -1e-3 for v in signs)):
        return None
    return pts


def detect_classic(
    img: np.ndarray, *, max_candidates: int = 3, work_side: int = 900
) -> list[dict[str, Any]]:
    """Эвристический детектор прямоугольных щитов по контурам и прямым сторонам.

    Пригоден для чистых сцен и синтетики (высококонтрастная панель с рамкой);
    на сложных городских фото часто пропускает щит или выбирает вывеску.
    """
    h0, w0 = img.shape[:2]
    k = min(1.0, work_side / max(h0, w0))
    small = (
        cv2.resize(img, (round(w0 * k), round(h0 * k)), interpolation=cv2.INTER_AREA)
        if k < 1.0
        else img
    )
    h, w = small.shape[:2]
    gray = cv2.cvtColor(small, cv2.COLOR_BGR2GRAY)
    blur = cv2.GaussianBlur(gray, (5, 5), 0)
    med = float(np.median(blur))
    e_gray = cv2.Canny(blur, max(12, int(0.6 * med)), min(255, int(1.4 * med)))
    hsv = cv2.cvtColor(small, cv2.COLOR_BGR2HSV)
    sat = cv2.GaussianBlur(hsv[:, :, 1], (5, 5), 0)
    e_sat = cv2.Canny(sat, 30, 90)
    edges = cv2.bitwise_or(e_gray, e_sat)
    edges = cv2.morphologyEx(edges, cv2.MORPH_CLOSE, np.ones((5, 5), np.uint8))
    edges_d = cv2.dilate(edges, np.ones((5, 5), np.uint8))
    contours, _ = cv2.findContours(edges, cv2.RETR_LIST, cv2.CHAIN_APPROX_SIMPLE)
    frame_area = float(w * h)
    candidates: list[tuple[float, np.ndarray]] = []

    for contour in contours:
        area = float(cv2.contourArea(contour))
        if area < frame_area * 0.004 or area > frame_area * 0.45:
            continue
        peri = float(cv2.arcLength(contour, True))
        if peri < 40:
            continue
        quad: np.ndarray | None = None
        for eps in (0.02, 0.03, 0.04, 0.055):
            approx = cv2.approxPolyDP(contour, eps * peri, True).reshape(-1, 2)
            if len(approx) == 4:
                quad = approx.astype(np.float32)
                break
        if quad is None:
            # Скруглённые углы/шум: прямоугольник минимальной площади.
            rect = cv2.minAreaRect(contour)
            rw, rh = rect[1]
            if rw < 8 or rh < 8 or area / max(1.0, rw * rh) < 0.82:
                continue
            quad = cv2.boxPoints(rect).astype(np.float32)
        ordered = _order_and_check(quad)
        if ordered is None:
            continue
        xs, ys = ordered[:, 0], ordered[:, 1]
        bw, bh = float(xs.max() - xs.min()), float(ys.max() - ys.min())
        if bw < 8 or bh < 8 or not (0.67 <= bw / bh <= 4.5):
            continue
        q_area = _quad_area(ordered)
        if q_area < frame_area * 0.004 or q_area > frame_area * 0.45:
            continue
        fill = q_area / max(1.0, bw * bh)
        if fill < 0.55:
            continue
        support = (
            sum(_edge_support(ordered[i], ordered[(i + 1) % 4], edges_d, w, h) for i in range(4))
            / 4.0
        )
        if support < 0.55:
            continue
        mask = np.zeros((h, w), np.uint8)
        cv2.fillPoly(mask, [ordered.astype(np.int32)], 255)
        x0, x1 = max(0, int(xs.min())), min(w, int(xs.max()) + 1)
        y0, y1 = max(0, int(ys.min())), min(h, int(ys.max()) + 1)
        roi = mask[y0:y1, x0:x1] > 0
        if int(roi.sum()) < 30:
            continue
        edge_density = float((edges[y0:y1, x0:x1] > 0)[roi].mean())
        kernel_size = max(3, int(0.08 * max(bw, bh)) | 1)
        ring = (cv2.dilate(mask, np.ones((kernel_size, kernel_size), np.uint8)) > 0) & (mask == 0)
        if int(ring.sum()) > 20:
            contrast = abs(float(gray[mask > 0].mean()) - float(gray[ring].mean())) / 64.0
        else:
            contrast = 0.0
        score = (
            support
            * math.sqrt(fill)
            * (0.5 + min(1.0, q_area / frame_area / 0.05))
            * (0.7 + min(0.6, edge_density * 2.0))
            * (0.7 + min(0.6, contrast))
        )
        candidates.append((score, ordered / k))

    candidates.sort(key=lambda item: -item[0])
    out: list[dict[str, Any]] = []
    for score, quad in candidates:
        bb = (
            float(quad[:, 0].min()),
            float(quad[:, 1].min()),
            float(quad[:, 0].max()),
            float(quad[:, 1].max()),
        )
        if any(_containment(bb, item["box"]) > 0.8 or _iou(bb, item["box"]) > 0.45 for item in out):
            continue
        norm = _normalized_quad(quad, w0, h0)
        out.append(
            {
                "quad": norm,
                "score": round(float(min(1.0, score)), 3),
                "label": "shield",
                "box": [round(float(v), 1) for v in bb],
            }
        )
        if len(out) >= max(1, max_candidates):
            break
    return out


def _projection_bbox(mask: np.ndarray, min_frac: float = 0.08) -> tuple[int, int, int, int] | None:
    """BBox содержимого по проекциям (устойчив к шуму у краёв)."""
    h, w = mask.shape[:2]
    row = (mask > 0).mean(axis=1)
    col = (mask > 0).mean(axis=0)
    thr_r = max(min_frac, float(row.max()) * 0.25)
    thr_c = max(min_frac, float(col.max()) * 0.25)
    ys = np.where(row >= thr_r)[0]
    xs = np.where(col >= thr_c)[0]
    if len(xs) < 2 or len(ys) < 2:
        return None
    return int(xs[0]), int(ys[0]), int(xs[-1]) + 1, int(ys[-1]) + 1


def _refine_edge(gray: np.ndarray, x0: int, y0: int, x1: int, y1: int) -> tuple[int, int, int, int]:
    """Уточняет bbox по максимальному градиенту в узкой полосе у каждой границы."""
    h, w = gray.shape[:2]
    blur = cv2.GaussianBlur(gray, (3, 3), 0)
    gx = cv2.Sobel(blur, cv2.CV_32F, 1, 0, ksize=3)
    gy = cv2.Sobel(blur, cv2.CV_32F, 0, 1, ksize=3)
    bw, bh = max(1, x1 - x0), max(1, y1 - y0)
    mx = max(4, int(bw * 0.06))
    my = max(4, int(bh * 0.06))

    def best_x(xc: int, sign: int) -> int:
        lo = max(0, xc - mx)
        hi = min(w - 1, xc + mx)
        if hi <= lo:
            return xc
        strip = np.abs(gx[y0:y1, lo : hi + 1]).mean(axis=0)
        if strip.size == 0:
            return xc
        # предпочитаем пик рядом с исходной позицией
        idx = int(np.argmax(strip))
        return lo + idx

    def best_y(yc: int, sign: int) -> int:
        lo = max(0, yc - my)
        hi = min(h - 1, yc + my)
        if hi <= lo:
            return yc
        strip = np.abs(gy[lo : hi + 1, x0:x1]).mean(axis=1)
        if strip.size == 0:
            return yc
        idx = int(np.argmax(strip))
        return lo + idx

    nx0 = best_x(x0, 1)
    nx1 = best_x(x1, -1)
    ny0 = best_y(y0, 1)
    ny1 = best_y(y1, -1)
    if nx1 - nx0 < bw * 0.5 or ny1 - ny0 < bh * 0.5:
        return x0, y0, x1, y1
    return nx0, ny0, nx1, ny1


def detect_frame(
    img: np.ndarray, *, max_candidates: int = 3, work_side: int = 1200
) -> list[dict[str, Any]]:
    """Находит углы изображения внутри рамки по краям кадра.

    Рамка может быть чёрной, серой или однотонной: ищет контрастную границу
    между краем кадра (рамкой) и содержимым по цвету/яркости/градиенту.
    Возвращает кандидаты с нормализованным quad.
    """
    h0, w0 = img.shape[:2]
    if h0 < 20 or w0 < 20:
        return []
    k = min(1.0, work_side / max(h0, w0))
    small = (
        cv2.resize(img, (round(w0 * k), round(h0 * k)), interpolation=cv2.INTER_AREA)
        if k < 1.0
        else img
    )
    h, w = small.shape[:2]
    gray = cv2.cvtColor(small, cv2.COLOR_BGR2GRAY)

    # Рамка — полосы по краям (толщина адаптивная).
    band = max(4, int(min(h, w) * 0.04))
    border = np.concatenate(
        [small[:band, :, :].reshape(-1, 3), small[-band:, :, :].reshape(-1, 3),
         small[:, :band, :].reshape(-1, 3), small[:, -band:, :].reshape(-1, 3)],
        axis=0,
    )
    border_med = np.median(border, axis=0).astype(np.float32)
    border_mad = float(np.median(np.max(np.abs(border.astype(np.float32) - border_med), axis=1)))

    # Цветовое/яркостное отличие от рамки.
    diff = np.max(np.abs(small.astype(np.float32) - border_med[None, None, :]), axis=2)
    thr = max(14.0, min(80.0, border_mad * 2.2 + 16.0))
    mask_color = (diff > thr).astype(np.uint8) * 255

    # Градиент (граница баннера внутри рамки).
    blur = cv2.GaussianBlur(gray, (5, 5), 0)
    gx = cv2.Sobel(blur, cv2.CV_32F, 1, 0, ksize=3)
    gy = cv2.Sobel(blur, cv2.CV_32F, 0, 1, ksize=3)
    mag = cv2.magnitude(gx, gy)
    mag_u8 = cv2.normalize(mag, None, 0, 255, cv2.NORM_MINMAX).astype(np.uint8)
    _, mask_edge = cv2.threshold(mag_u8, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
    mask_edge = cv2.morphologyEx(mask_edge, cv2.MORPH_CLOSE, np.ones((9, 9), np.uint8), iterations=2)
    contours_e, _ = cv2.findContours(mask_edge, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    mask_fill = np.zeros((h, w), np.uint8)
    for c in contours_e:
        if cv2.contourArea(c) > (h * w) * 0.01:
            cv2.drawContours(mask_fill, [c], -1, 255, -1)

    mask = cv2.bitwise_or(mask_color, mask_fill)
    kernel = np.ones((7, 7), np.uint8)
    mask = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, kernel, iterations=2)
    mask = cv2.morphologyEx(mask, cv2.MORPH_OPEN, kernel, iterations=1)

    # Убираем самую рамку по краям от рассмотрения.
    m = max(2, int(min(h, w) * 0.008))
    mask[:m, :] = 0
    mask[-m:, :] = 0
    mask[:, :m] = 0
    mask[:, -m:] = 0

    n, labels, stats, _ = cv2.connectedComponentsWithStats(mask, connectivity=8)
    if n <= 1:
        mask2 = cv2.morphologyEx(cv2.bitwise_or(mask_color, mask_fill), cv2.MORPH_CLOSE, kernel, iterations=2)
        n, labels, stats, _ = cv2.connectedComponentsWithStats(mask2, connectivity=8)
        if n <= 1:
            return []

    cy0, cx0 = h // 2, w // 2
    center_label = int(labels[cy0, cx0])
    if center_label == 0:
        areas = [(int(stats[i, cv2.CC_STAT_AREA]), i) for i in range(1, n)]
        if not areas:
            return []
        center_label = max(areas)[1]
    comp = (labels == center_label).astype(np.uint8) * 255

    # Приоритет: проекционный bbox (стабилен для рамок), затем уточнение градиентом.
    bbox = _projection_bbox(comp, min_frac=0.06)
    quad: np.ndarray | None = None
    if bbox is not None:
        x0, y0, x1, y1 = bbox
        # Уточнение по градиенту.
        x0, y0, x1, y1 = _refine_edge(gray, x0, y0, x1, y1)
        # Небольшой отступ внутрь/наружу не нужен, но clamp.
        x0, y0 = max(0, x0), max(0, y0)
        x1, y1 = min(w, x1), min(h, y1)
        if x1 - x0 > 20 and y1 - y0 > 20:
            quad = np.array([[x0, y0], [x1, y0], [x1, y1], [x0, y1]], dtype=np.float32)

    # Если проекция не дала результата, пробуем контур.
    if quad is None:
        contours, _ = cv2.findContours(comp, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
        if not contours:
            return []
        contour = max(contours, key=cv2.contourArea)
        area = float(cv2.contourArea(contour))
        if area < (h * w) * 0.05 or area >= (h * w) * 0.999:
            return []
        peri = float(cv2.arcLength(contour, True))
        for eps in (0.008, 0.012, 0.02, 0.03, 0.04, 0.06):
            approx = cv2.approxPolyDP(contour, eps * peri, True).reshape(-1, 2)
            if len(approx) == 4:
                quad = approx.astype(np.float32)
                break
        if quad is None:
            rect = cv2.minAreaRect(contour)
            quad = cv2.boxPoints(rect).astype(np.float32)

    ordered = _order_and_check(quad)
    if ordered is None:
        # fallback: axis-aligned bbox from mask
        bbox2 = _projection_bbox(comp, min_frac=0.05)
        if bbox2 is None:
            return []
        x0, y0, x1, y1 = bbox2
        ordered = np.array([[x0, y0], [x1, y0], [x1, y1], [x0, y1]], dtype=np.float32)

    norm = _normalized_quad(ordered / k, w0, h0)
    xs = [p[0] for p in norm]
    ys = [p[1] for p in norm]
    margin = 0.01
    if min(xs) < margin and min(ys) < margin and max(xs) > 1 - margin and max(ys) > 1 - margin:
        area_norm = _quad_area(np.array(norm, dtype=np.float32))
        if area_norm > 0.97:
            return []

    return [
        {
            "quad": norm,
            "score": 1.0,
            "label": "frame",
            "box": [
                round(float(min(xs) * w0), 1),
                round(float(min(ys) * h0), 1),
                round(float(max(xs) * w0), 1),
                round(float(max(ys) * h0), 1),
            ],
        }
    ]


def detect_frame_quad(img: np.ndarray, *, max_candidates: int = 3) -> dict[str, Any]:
    """Фасад детектора рамки: возвращает структуру как detect_shield."""
    t0 = time.perf_counter()
    candidates = detect_frame(img, max_candidates=max_candidates)
    ms = int(round((time.perf_counter() - t0) * 1000))
    return {
        "engine": "frame",
        "candidates": candidates,
        "ms": ms,
        "note": None,
        "conf": 0.0,
        "classes": ["frame"],
    }


# --------------------------------------------------------------------------- #
# Фасад
# --------------------------------------------------------------------------- #
def detect_shield(
    img: np.ndarray,
    *,
    model_path: str | Path | None = None,
    engine: str = "auto",
    conf: float = 0.4,
    max_candidates: int = 3,
) -> dict[str, Any]:
    """Находит щит на BGR-кадре. Возвращает кандидатов и метаданные запуска.

    engine: auto — ONNX-модель, если файл есть, иначе classic; ml — только ML
    (без модели DetectorError); classic — только контурный детектор.
    """
    t0 = time.perf_counter()
    note: str | None = None
    used = "classic"
    candidates: list[dict[str, Any]] = []
    if engine not in ("auto", "ml", "classic"):
        raise DetectorError(f"Неизвестный движок автопоиска: {engine}")
    if engine in ("auto", "ml"):
        path = resolve_model_path(model_path)
        if _model_exists(path):
            try:
                candidates = detect_ml(img, path, conf=conf, max_candidates=max_candidates)
                used = "ml-onnx"
            except DetectorError as exc:
                if engine == "ml":
                    raise
                note = f"ML-детектор недоступен ({exc}); использован контурный детектор"
                log.warning("shield detector fallback: %s", exc)
        elif engine == "ml":
            raise DetectorError(
                f"ONNX-модель детектора не найдена: {path} "
                "(экспортируйте scripts/export_detector.py или включите classic)"
            )
        else:
            note = "ONNX-модель не найдена — использован контурный детектор"
    if used == "classic":
        candidates = detect_classic(img, max_candidates=max_candidates)
    ms = int(round((time.perf_counter() - t0) * 1000))
    return {
        "engine": used,
        "candidates": candidates,
        "ms": ms,
        "note": note,
        "conf": round(float(conf), 2),
        "classes": list(CLASSES),
    }
