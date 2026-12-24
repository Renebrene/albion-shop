#!/usr/bin/env python3
"""Оценка автопоиска щита (4.3) на датасете или каталоге фото.

Скрипт прогоняет `server.detect.detect_shield` по изображениям и считает:
- время (мс) и движок (ml-onnx / classic);
- найден ли щит (`found`);
- IoU верхнего кандидата с ground-truth bbox из YOLO-разметки: с самым
  крупным щитом и с любым из щитов (hit@0.5 / hit@0.75, mean/median IoU);
- для `--compare-classic` дополнительно прогоняет контурный fallback на тех же
  фото, чтобы видеть разрыв между ML и эвристикой.

Поддерживаются:
- YOLO-датасет: `--images .../images/val --labels .../labels/val` (или путь к
  корню датасета — val/train определяются автоматически);
- обычный каталог фото без разметки (`--labels` не задан): считаются только
  время, доля найденных и распределение кандидатов;
- `--limit N --shuffle --seed 42` — детерминированная выборка из большого
  каталога (например, `/media/alexice/TEST/новаябазафото`).

Запуск:
    .venv/bin/python scripts/eval_detector.py \
        --images /home/alexice/projects/albion-photobase/data/yolo/billboard_v1 \
        --limit 100 --json /tmp/opencode/detector-val.json

    .venv/bin/python scripts/eval_detector.py \
        --images /media/alexice/TEST/новаябазафото --limit 30 --shuffle
"""

from __future__ import annotations

import argparse
import json
import math
import random
import statistics
import sys
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from server import detect, pipeline  # noqa: E402

IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp", ".bmp", ".tif", ".tiff"}
DEFAULT_DATASET = Path("/home/alexice/projects/albion-photobase/data/yolo/billboard_v1")


def resolve_dataset(images_arg: Path, labels_arg: Path | None) -> tuple[Path, Path | None]:
    """Определяет каталог изображений и (если есть) разметки YOLO."""
    path = images_arg
    if (path / "images").is_dir():
        for split in ("val", "train", "test"):
            cand = path / "images" / split
            if cand.is_dir():
                path = cand
                if labels_arg is None:
                    lab = images_arg / "labels" / split
                    if lab.is_dir():
                        labels_arg = lab
                break
    if labels_arg is None and path.parent.name == "images":
        # .../images/val → .../labels/val (если рядом есть разметка)
        cand = path.parent.parent / "labels" / path.name
        if cand.is_dir():
            labels_arg = cand
    return path, labels_arg


def collect_images(directory: Path, limit: int, shuffle: bool, seed: int) -> list[Path]:
    """Изображения каталога (рекурсивно), опционально перемешанная выборка."""
    files = sorted(
        p for p in directory.rglob("*") if p.is_file() and p.suffix.lower() in IMAGE_EXTENSIONS
    )
    if shuffle:
        random.Random(seed).shuffle(files)
    if limit > 0:
        files = files[:limit]
    return files


def read_ground_truth(
    image_path: Path, labels_dir: Path | None, width: int, height: int
) -> list[tuple[float, float, float, float]]:
    """YOLO-разметка (нормированные cx cy w h) → bbox в пикселях."""
    if labels_dir is None:
        return []
    label = labels_dir / f"{image_path.stem}.txt"
    if not label.is_file():
        return []
    boxes: list[tuple[float, float, float, float]] = []
    for line in label.read_text(encoding="utf-8", errors="replace").splitlines():
        parts = line.split()
        if len(parts) < 5:
            continue
        try:
            _cls, cx, cy, bw, bh = (float(v) for v in parts[:5])
        except ValueError:
            continue
        if bw <= 0 or bh <= 0:
            continue
        x1 = max(0.0, (cx - bw / 2.0) * width)
        y1 = max(0.0, (cy - bh / 2.0) * height)
        x2 = min(float(width), (cx + bw / 2.0) * width)
        y2 = min(float(height), (cy + bh / 2.0) * height)
        if x2 > x1 and y2 > y1:
            boxes.append((x1, y1, x2, y2))
    return boxes


def bbox_area(box: tuple[float, float, float, float]) -> float:
    return max(0.0, box[2] - box[0]) * max(0.0, box[3] - box[1])


def bbox_iou(a: tuple[float, float, float, float], b: tuple[float, float, float, float]) -> float:
    ix = max(0.0, min(a[2], b[2]) - max(a[0], b[0]))
    iy = max(0.0, min(a[3], b[3]) - max(a[1], b[1]))
    inter = ix * iy
    union = bbox_area(a) + bbox_area(b) - inter
    return inter / union if union > 0 else 0.0


def percentile(values: list[float], pct: float) -> float:
    """Перцентиль (линейная интерполяция, как numpy.percentile)."""
    if not values:
        return 0.0
    ordered = sorted(values)
    if len(ordered) == 1:
        return float(ordered[0])
    pos = (len(ordered) - 1) * min(max(pct, 0.0), 100.0) / 100.0
    lo = math.floor(pos)
    hi = math.ceil(pos)
    if lo == hi:
        return float(ordered[lo])
    frac = pos - lo
    return float(ordered[lo] * (1.0 - frac) + ordered[hi] * frac)


def summarize(rows: list[dict[str, Any]], key_ms: str = "ms") -> dict[str, Any]:
    """Агрегаты по строкам прогона."""
    times = [float(r[key_ms]) for r in rows if r.get(key_ms) is not None]
    hits = [r for r in rows if r.get("gt")]
    summary: dict[str, Any] = {
        "n": len(rows),
        "errors": sum(1 for r in rows if r.get("error")),
        "found": sum(1 for r in rows if r.get("found")),
        "engines": {},
        "ms": {},
    }
    for row in rows:
        eng = str(row.get("engine") or "error")
        summary["engines"][eng] = summary["engines"].get(eng, 0) + 1
    if times:
        summary["ms"] = {
            "min": round(min(times), 1),
            "median": round(statistics.median(times), 1),
            "mean": round(statistics.fmean(times), 1),
            "p95": round(percentile(times, 95), 1),
            "max": round(max(times), 1),
        }
    if hits:
        ious_largest = [float(r["iou_largest"]) for r in hits]
        ious_any = [float(r["iou_any"]) for r in hits]
        summary["labeled"] = len(hits)
        summary["hit50"] = round(sum(1 for r in hits if r["iou_largest"] >= 0.5) / len(hits), 4)
        summary["hit75"] = round(sum(1 for r in hits if r["iou_largest"] >= 0.75) / len(hits), 4)
        summary["hit50_any"] = round(sum(1 for r in hits if r["iou_any"] >= 0.5) / len(hits), 4)
        summary["mean_iou"] = round(statistics.fmean(ious_largest), 4)
        summary["median_iou"] = round(statistics.median(ious_largest), 4)
        summary["mean_iou_any"] = round(statistics.fmean(ious_any), 4)
    return summary


def candidate_bbox(cand: dict[str, Any]) -> tuple[float, float, float, float] | None:
    """Bbox кандидата в пикселях: из поля box или из quad (доли кадра)."""
    box = cand.get("box")
    if isinstance(box, (list, tuple)) and len(box) == 4:
        return (float(box[0]), float(box[1]), float(box[2]), float(box[3]))
    return None


def run_one(
    image_path: Path,
    *,
    labels_dir: Path | None,
    engine: str,
    model: Path | None,
    conf: float,
) -> dict[str, Any]:
    """Декодирует фото, запускает детектор и считает IoU с разметкой."""
    row: dict[str, Any] = {
        "image": str(image_path),
        "found": False,
        "engine": None,
        "ms": None,
        "candidates": 0,
        "error": None,
        "gt": False,
    }
    try:
        img = pipeline.imread(image_path)
    except Exception as exc:  # noqa: BLE001 - отчёт по битым файлам
        row["error"] = f"decode: {exc}"
        return row
    height, width = img.shape[:2]
    row["width"], row["height"] = width, height
    gt = read_ground_truth(image_path, labels_dir, width, height)
    if gt:
        row["gt"] = True
        largest = max(gt, key=bbox_area)
        row["gt_box"] = [round(v, 1) for v in largest]
    try:
        res = detect.detect_shield(img, model_path=model, engine=engine, conf=conf)
    except Exception as exc:  # noqa: BLE001 - например, нет модели при engine=ml
        row["error"] = f"detect: {exc}"
        return row
    row["engine"] = res["engine"]
    row["ms"] = int(res["ms"])
    row["candidates"] = len(res["candidates"])
    row["found"] = bool(res["candidates"])
    top = res["candidates"][0] if res["candidates"] else None
    if top is not None:
        row["score"] = round(float(top.get("score", 0.0)), 4)
        row["label"] = top.get("label")
        box = candidate_bbox(top)
        row["box"] = [round(v, 1) for v in box] if box else None
        if gt and box is not None:
            largest = max(gt, key=bbox_area)
            row["iou_largest"] = round(bbox_iou(box, largest), 4)
            row["iou_any"] = round(max(bbox_iou(box, g) for g in gt), 4)
        elif gt:
            row["iou_largest"] = 0.0
            row["iou_any"] = 0.0
    elif gt:
        row["iou_largest"] = 0.0
        row["iou_any"] = 0.0
    return row


def print_summary(title: str, summary: dict[str, Any]) -> None:
    """Печатает компактную сводку в stdout."""
    ms = summary.get("ms", {})
    print(f"\n== {title} ==")
    print(
        f"фото: {summary['n']} · ошибок: {summary['errors']} · "
        f"найдено: {summary['found']} ({summary['found'] / max(1, summary['n']) * 100:.1f}%) · "
        f"движки: {summary['engines']}"
    )
    if ms:
        print(
            f"время, мс: медиана {ms['median']} · среднее {ms['mean']} · "
            f"p95 {ms['p95']} · min {ms['min']} · max {ms['max']}"
        )
    if "labeled" in summary:
        print(
            f"разметка ({summary['labeled']}): hit@0.5 {summary['hit50'] * 100:.1f}% · "
            f"hit@0.75 {summary['hit75'] * 100:.1f}% · "
            f"hit@0.5(любой) {summary['hit50_any'] * 100:.1f}% · "
            f"IoU mean {summary['mean_iou']:.3f} / median {summary['median_iou']:.3f}"
        )


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Оценка автопоиска щита (4.3)")
    ap.add_argument(
        "--images",
        type=Path,
        default=DEFAULT_DATASET,
        help="каталог фото или корень YOLO-датасета",
    )
    ap.add_argument("--labels", type=Path, default=None, help="каталог YOLO-разметки (*.txt)")
    ap.add_argument("--limit", type=int, default=100, help="сколько фото взять (0 — все)")
    ap.add_argument("--shuffle", action="store_true", help="перемешать выборку")
    ap.add_argument("--seed", type=int, default=42, help="seed для --shuffle")
    ap.add_argument(
        "--engine",
        choices=("auto", "ml", "classic"),
        default="auto",
        help="режим детектора",
    )
    ap.add_argument(
        "--model",
        type=Path,
        default=None,
        help="путь к ONNX-модели (по умолчанию models/billboard-yolov8s-worldv2.onnx)",
    )
    ap.add_argument("--conf", type=float, default=0.4, help="порог уверенности")
    ap.add_argument(
        "--compare-classic",
        action="store_true",
        help="дополнительно прогнать классический детектор на тех же фото",
    )
    ap.add_argument("--json", type=Path, default=None, help="сохранить отчёт JSON")
    args = ap.parse_args(argv)

    images_dir, labels_dir = resolve_dataset(args.images, args.labels)
    if not images_dir.is_dir():
        ap.error(f"каталог изображений не найден: {images_dir}")
    files = collect_images(images_dir, args.limit, args.shuffle, args.seed)
    if not files:
        ap.error(f"в {images_dir} нет изображений ({', '.join(sorted(IMAGE_EXTENSIONS))})")
    model = args.model
    if model is not None and not model.is_absolute():
        model = ROOT / model

    t_run = time.perf_counter()
    rows: list[dict[str, Any]] = []
    warmup_ms: int | None = None
    first = files[0]
    # Прогрев: модель загружается один раз, как в долгоживущем сервере; время
    # холодного старта фиксируем отдельно.
    warm = run_one(first, labels_dir=labels_dir, engine=args.engine, model=model, conf=args.conf)
    warmup_ms = int(warm.get("ms") or 0)
    if warm.get("error"):
        print(f"Ошибка прогона: {warm['error']}", file=sys.stderr)
        return 1
    for i, path in enumerate(files):
        row = (
            warm
            if i == 0
            else run_one(
                path, labels_dir=labels_dir, engine=args.engine, model=model, conf=args.conf
            )
        )
        rows.append(row)
        if (i + 1) % 25 == 0 and i + 1 < len(files):
            print(f"  ... {i + 1}/{len(files)}", flush=True)

    summary = summarize(rows)
    summary["warmup_ms"] = warmup_ms
    summary["images_dir"] = str(images_dir)
    summary["labels_dir"] = str(labels_dir) if labels_dir else None
    summary["engine_requested"] = args.engine
    summary["model"] = str(detect.resolve_model_path(model))
    summary["elapsed_s"] = round(time.perf_counter() - t_run, 2)

    print(
        f"Датасет: {images_dir} ({len(files)} фото)"
        + (f" · разметка: {labels_dir}" if labels_dir else " · без разметки")
    )
    print(f"Прогрев (загрузка модели + первый кадр): {warmup_ms} мс")
    print_summary(f"engine={args.engine}", summary)

    result: dict[str, Any] = {"main": summary, "rows": rows}
    if args.compare_classic and args.engine != "classic":
        classic_rows = [
            run_one(path, labels_dir=labels_dir, engine="classic", model=model, conf=args.conf)
            for path in files
        ]
        classic_summary = summarize(classic_rows)
        result["classic"] = classic_summary
        result["classic_rows"] = classic_rows
        print_summary("classic (контурный fallback)", classic_summary)

    if args.json:
        out = args.json if args.json.is_absolute() else (ROOT / args.json)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"\nJSON: {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
