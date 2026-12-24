#!/usr/bin/env python3
"""Экспорт детектора щитов YOLO-World v2 в ONNX для «Щит·Студии» (4.3).

Модель нужна серверу для автопоиска щита (`POST /api/v1/s/{sid}/detect-shield`):
ONNX читается через `cv2.dnn` (opencv-python-headless), поэтому в основном
venv не нужны torch/ultralytics. Файл весов в git не коммитится (`models/` в
`.gitignore`).

Запуск из корня проекта в окружении с `ultralytics` (например, venv
`albion-photobase`, где уже есть yolov8s-worldv2.pt и экспорт проверен):

    /home/alexice/projects/albion-photobase/.venv/bin/python scripts/export_detector.py
    /home/alexice/projects/albion-photobase/.venv/bin/python scripts/export_detector.py \
        --weights data/models/yolov8s-worldv2.pt --out models/billboard-yolov8s-worldv2.onnx

Если `--weights` не найден как файл, Ultralytics пытается скачать модель по
имени (нужен интернет). Скрипт экспортирует статический вход 1×3×640×640,
raw-выход `(1, 4+C, N)` без встроенного NMS; классы фиксируются в весах.

Лицензия: Ultralytics YOLO-World (код и предобученные веса) распространяется
под AGPL-3.0; для проприетарного использования нужна коммерческая лицензия
Ultralytics. Подробности — docs/MODELS.md.
"""

from __future__ import annotations

import argparse
import hashlib
import os
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_OUT = ROOT / "models" / "billboard-yolov8s-worldv2.onnx"
DEFAULT_CLASSES = ("billboard", "digital billboard screen", "advertising screen")
DEFAULT_WEIGHTS = "yolov8s-worldv2.pt"


def parse_classes(raw: str) -> tuple[str, ...]:
    """Разбирает список классов через запятую/перенос строки."""
    parts = [part.strip() for chunk in raw.splitlines() for part in chunk.split(",")]
    classes = tuple(part for part in parts if part)
    if not classes:
        raise ValueError("Список классов пуст")
    return classes


def sha256_file(path: Path) -> str:
    """SHA-256 файла."""
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def export_onnx(
    weights: str,
    out: Path,
    *,
    classes: tuple[str, ...],
    imgsz: int,
    opset: int,
    simplify: bool,
) -> Path:
    """Загружает YOLO-World, фиксирует классы и экспортирует ONNX."""
    try:
        from ultralytics import YOLOWorld
    except ImportError as exc:  # pragma: no cover - зависит от окружения
        raise SystemExit(
            "Нужен пакет ultralytics (torch). Запустите скрипт в отдельном venv, "
            "например: /home/alexice/projects/albion-photobase/.venv/bin/python "
            "scripts/export_detector.py"
        ) from exc

    weights_path = Path(weights).expanduser().resolve()
    original_cwd = Path.cwd()

    with tempfile.TemporaryDirectory(prefix="studio-yolo-export-") as tmp:
        tmp_dir = Path(tmp)
        # Экспорт пишет ONNX рядом с весами: копируем их в temp, чтобы не
        # трогать чужие каталоги (например, albion-photobase/data/models).
        if weights_path.is_file():
            local_weights = tmp_dir / weights_path.name
            shutil.copy2(weights_path, local_weights)
        else:
            local_weights = tmp_dir / weights_path.name
        os.chdir(tmp_dir)
        try:
            model = YOLOWorld(str(local_weights))
            model.set_classes(list(classes))
            exported = model.export(
                format="onnx",
                imgsz=imgsz,
                opset=opset,
                simplify=simplify,
                dynamic=False,
                nms=False,
            )
        finally:
            os.chdir(original_cwd)
        src = Path(exported)
        if not src.is_absolute():
            src = tmp_dir / src
        if not src.is_file():
            raise SystemExit(f"Экспорт не создал файл: {exported}")
        out.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(src), str(out))
    return out


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description="Экспорт YOLO-World v2 (классы щитов) в ONNX для cv2.dnn"
    )
    ap.add_argument(
        "--weights",
        default=DEFAULT_WEIGHTS,
        help="yolov8s-worldv2.pt (путь или имя для автоскачивания Ultralytics)",
    )
    ap.add_argument(
        "--out",
        type=Path,
        default=DEFAULT_OUT,
        help=f"куда сохранить ONNX (по умолчанию {DEFAULT_OUT.relative_to(ROOT)})",
    )
    ap.add_argument(
        "--classes",
        default=", ".join(DEFAULT_CLASSES),
        help="классы zero-shot через запятую",
    )
    ap.add_argument("--imgsz", type=int, default=640, help="размер входа, px")
    ap.add_argument("--opset", type=int, default=12, help="версия ONNX opset")
    ap.add_argument("--no-simplify", action="store_true", help="не упрощать граф onnxslim")
    args = ap.parse_args(argv)
    if args.imgsz < 64 or args.imgsz % 32:
        ap.error("imgsz должно быть >= 64 и кратно 32")
    try:
        classes = parse_classes(args.classes)
    except ValueError as exc:
        ap.error(str(exc))
    out = args.out if args.out.is_absolute() else (ROOT / args.out)
    try:
        path = export_onnx(
            args.weights,
            out,
            classes=classes,
            imgsz=args.imgsz,
            opset=args.opset,
            simplify=not args.no_simplify,
        )
    except SystemExit:
        raise
    except Exception as exc:  # noqa: BLE001 - сообщение для человека
        print(f"Ошибка экспорта: {exc}", file=sys.stderr)
        return 1
    size_mb = path.stat().st_size / (1024 * 1024)
    print(f"ONNX сохранён: {path} ({size_mb:.1f} МБ)")
    print(f"Классы ({len(classes)}): {', '.join(classes)}")
    print(f"SHA-256: {sha256_file(path)}")
    print(
        "Проверка в сервере: GET /api/v1/caps → shield.ml=true, "
        "затем «Найти щит» в интерфейсе (STUDIO_SHIELD_ENGINE=auto)."
    )
    print("Лицензия Ultralytics YOLO-World: AGPL-3.0 (см. docs/MODELS.md).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
