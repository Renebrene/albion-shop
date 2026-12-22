#!/usr/bin/env python3
"""Загрузка весов LaMa (~200 МБ) для локального удаления объектов.

Кладёт `big-lama.pt` туда же, где его ищет `server/pipeline.py`:
`LAMA_WEIGHTS` (если задан) или `~/.cache/torch/hub/checkpoints/big-lama.pt`.
Поддерживает докачку: недокачанный файл хранится как `big-lama.pt.part`.

Запуск:
    python scripts/download_models.py
    python scripts/download_models.py --dest /app/.cache/torch/hub/checkpoints/big-lama.pt
    python scripts/download_models.py --force

Проверить готовность: `GET /api/v1/caps` → `lama_installed`, `lama_weights`.
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

import httpx

LAMA_URL = (
    "https://github.com/enesmsahin/simple-lama-inpainting/releases/download/v0.1.0/big-lama.pt"
)
# Официальный файл весов ~205 МБ; порог отсекает HTML-страницы ошибок и обрывы.
LAMA_MIN_SIZE = 190_000_000


def default_destination() -> Path:
    env = os.environ.get("LAMA_WEIGHTS")
    if env:
        return Path(env)
    try:
        import torch

        base = Path(torch.hub.get_dir())
    except Exception:
        base = Path.home() / ".cache" / "torch" / "hub"
    return base / "checkpoints" / "big-lama.pt"


def download(
    url: str,
    dest: Path,
    *,
    force: bool = False,
    min_size: int = LAMA_MIN_SIZE,
    timeout: float = 60.0,
) -> Path:
    """Скачивает файл с докачкой; возвращает путь к готовым весам."""
    dest = Path(dest)
    if dest.is_file() and dest.stat().st_size >= min_size and not force:
        return dest
    dest.parent.mkdir(parents=True, exist_ok=True)
    part = dest.with_suffix(dest.suffix + ".part")
    if force:
        part.unlink(missing_ok=True)
    offset = part.stat().st_size if part.is_file() else 0
    headers = {"Range": f"bytes={offset}-"} if offset else {}
    with httpx.stream(
        "GET",
        url,
        headers=headers,
        follow_redirects=True,
        timeout=httpx.Timeout(30.0, read=timeout),
    ) as r:
        if r.status_code == 416 and offset:
            # .part уже содержит весь файл — просто проверим размер ниже.
            mode = None
        else:
            r.raise_for_status()
            if offset and r.status_code != 206:
                offset = 0  # сервер не умеет Range — качаем заново
            mode = "ab" if offset else "wb"
            if mode is not None:
                with open(part, mode) as f:
                    for chunk in r.iter_bytes(1 << 20):
                        f.write(chunk)
    size = part.stat().st_size if part.is_file() else 0
    if size < min_size:
        raise RuntimeError(f"Файл весов меньше ожидаемого ({size} < {min_size} байт): {url}")
    part.replace(dest)
    return dest


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Загрузка весов LaMa (big-lama.pt)")
    ap.add_argument("--dest", type=Path, default=None, help="куда сохранить веса")
    ap.add_argument("--url", default=LAMA_URL, help="URL весов")
    ap.add_argument("--force", action="store_true", help="скачать заново")
    args = ap.parse_args(argv)
    dest = args.dest or default_destination()
    print(f"LaMa → {dest}")
    try:
        path = download(args.url, dest, force=args.force)
    except Exception as exc:
        print(f"Не удалось скачать веса LaMa: {exc}", file=sys.stderr)
        return 1
    print(f"Готово: {path} ({path.stat().st_size / 1e6:.1f} МБ)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
