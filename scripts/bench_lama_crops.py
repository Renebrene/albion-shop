#!/usr/bin/env python3
"""Замер LaMa на кропах щитов (для сравнения с детектором, 4.3).

Важно: LaMa — это **inpainter** (заполняет пиксели по маске), а не детектор.
Она не находит щит и не возвращает bbox/четырёхугольник; для работы ей уже
нужна маска и кроп. Скрипт измеряет время инпейнтинга LaMa на кропах щитов
из YOLO-разметки (bbox + 2% поля, опционально уменьшенные до `--max-side`),
чтобы честно сравнить «сколько стоит LaMa на кропе» со временем детектора
(`scripts/eval_detector.py`).

Запуск в окружении с torch + simple_lama_inpainting:
    python scripts/bench_lama_crops.py --limit 20 --max-sides 512,768
    CUDA_VISIBLE_DEVICES=0 python scripts/bench_lama_crops.py --device cuda

Пример запуска без установки в основной venv (если пакет есть в uv-кэше и
torch — в другом venv):
    PYTHONPATH=/home/alexice/.cache/uv/archive-v0/mN_dfY-rWSUDjXW0 \\
      /home/alexice/ComfyUI/venv/bin/python scripts/bench_lama_crops.py
"""

from __future__ import annotations

import argparse
import json
import math
import statistics
import sys
import time
from pathlib import Path
from typing import Any

import cv2
import numpy as np
from PIL import Image

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.eval_detector import (  # noqa: E402
    DEFAULT_DATASET,
    bbox_area,
    collect_images,
    percentile,
    read_ground_truth,
    resolve_dataset,
)


def make_mask(width: int, height: int) -> np.ndarray:
    """Маска «объекта» в центре кропа (прямоугольник ~12%×8% площади)."""
    mask = np.zeros((height, width), np.uint8)
    x1, x2 = int(width * 0.38), max(int(width * 0.38) + 4, int(width * 0.62))
    y1, y2 = int(height * 0.40), max(int(height * 0.40) + 4, int(height * 0.60))
    mask[y1:y2, x1:x2] = 255
    return mask


def crop_shield(
    image_path: Path, labels_dir: Path | None, max_side: int
) -> tuple[Image.Image, np.ndarray, tuple[int, int]] | None:
    """Кроп крупнейшего щита по GT (padding 2%) → RGB PIL, маска, размер."""
    img = cv2.imread(str(image_path))
    if img is None:
        return None
    h, w = img.shape[:2]
    gt = read_ground_truth(image_path, labels_dir, w, h)
    if not gt:
        return None
    x1, y1, x2, y2 = max(gt, key=bbox_area)
    pad_x, pad_y = (x2 - x1) * 0.02, (y2 - y1) * 0.02
    cx1 = max(0, int(math.floor(x1 - pad_x)))
    cy1 = max(0, int(math.floor(y1 - pad_y)))
    cx2 = min(w, int(math.ceil(x2 + pad_x)))
    cy2 = min(h, int(math.ceil(y2 + pad_y)))
    crop = img[cy1:cy2, cx1:cx2]
    if crop.size == 0:
        return None
    ch, cw = crop.shape[:2]
    if max_side > 0 and max(cw, ch) > max_side:
        scale = max_side / max(cw, ch)
        crop = cv2.resize(
            crop,
            (max(8, round(cw * scale)), max(8, round(ch * scale))),
            interpolation=cv2.INTER_AREA,
        )
        ch, cw = crop.shape[:2]
    rgb = cv2.cvtColor(crop, cv2.COLOR_BGR2RGB)
    return Image.fromarray(rgb), make_mask(cw, ch), (cw, ch)


def resolve_device(name: str) -> Any:
    import torch

    if name == "cpu":
        return torch.device("cpu")
    if name == "cuda" and not torch.cuda.is_available():
        raise SystemExit("CUDA недоступна в этом окружении (используйте --device cpu)")
    return torch.device("cuda" if torch.cuda.is_available() else "cpu")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Замер LaMa на кропах щитов")
    ap.add_argument("--images", type=Path, default=DEFAULT_DATASET)
    ap.add_argument("--labels", type=Path, default=None)
    ap.add_argument("--limit", type=int, default=20, help="сколько кропов взять (0 — все)")
    ap.add_argument("--shuffle", action="store_true")
    ap.add_argument("--seed", type=int, default=42)
    ap.add_argument(
        "--max-sides",
        default="512,768",
        help="стороны, до которых уменьшать кроп (через запятую; 0 — оригинал)",
    )
    ap.add_argument("--device", choices=("auto", "cuda", "cpu"), default="auto")
    ap.add_argument("--json", type=Path, default=None)
    args = ap.parse_args(argv)

    try:
        from simple_lama_inpainting import SimpleLama
    except ImportError as exc:
        print(
            "simple_lama_inpainting не установлен в этом Python. "
            "Установите server/requirements-gpu.txt или запустите скрипт в "
            "окружении с torch + simple_lama_inpainting.",
            file=sys.stderr,
        )
        raise SystemExit(2) from exc

    sizes: list[int] = []
    for part in args.max_sides.split(","):
        part = part.strip()
        if part:
            sizes.append(max(0, int(part)))
    if not sizes:
        ap.error("--max-sides пуст")

    images_dir, labels_dir = resolve_dataset(args.images, args.labels)
    if labels_dir is None:
        ap.error("нужна YOLO-разметка (--labels или датасет images/val + labels/val)")
    files = collect_images(images_dir, args.limit, args.shuffle, args.seed)
    entries = [p for p in files if read_ground_truth(p, labels_dir, 10**9, 10**9)]
    if not entries:
        ap.error("не найдено фото с разметкой")

    device = resolve_device(args.device)
    t0 = time.perf_counter()
    lama = SimpleLama(device=device)
    load_ms = (time.perf_counter() - t0) * 1000.0
    print(f"LaMa загружена на {device} за {load_ms:.0f} мс (кропов: {len(entries)})")

    report: dict[str, Any] = {
        "device": str(device),
        "load_ms": round(load_ms, 1),
        "images_dir": str(images_dir),
        "labels_dir": str(labels_dir),
        "crops": len(entries),
        "results": {},
    }
    for max_side in sizes:
        rows: list[dict[str, Any]] = []
        times: list[float] = []
        warmup_ms: float | None = None
        for idx, path in enumerate(entries):
            prepared = crop_shield(path, labels_dir, max_side)
            if prepared is None:
                continue
            image, mask, (cw, ch) = prepared
            t1 = time.perf_counter()
            lama(image, Image.fromarray(mask))
            ms = (time.perf_counter() - t1) * 1000.0
            if idx == 0:
                warmup_ms = ms
            times.append(ms)
            rows.append({"image": str(path), "w": cw, "h": ch, "ms": round(ms, 1)})
        if not times:
            continue
        label = f"max_side={max_side or 'orig'}"
        stats = {
            "n": len(times),
            "warmup_ms": round(warmup_ms or 0.0, 1),
            "median": round(statistics.median(times), 1),
            "mean": round(statistics.fmean(times), 1),
            "p95": round(percentile(times, 95), 1),
            "min": round(min(times), 1),
            "max": round(max(times), 1),
            "rows": rows,
        }
        report["results"][str(max_side)] = stats
        print(
            f"{label}: n={stats['n']} · первый {stats['warmup_ms']} мс · "
            f"медиана {stats['median']} мс · среднее {stats['mean']} мс · "
            f"p95 {stats['p95']} мс · min {stats['min']} · max {stats['max']} "
            "(это инпейнтинг по маске, не детекция)"
        )

    if args.json:
        out = args.json if args.json.is_absolute() else (ROOT / args.json)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"JSON: {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
