#!/usr/bin/env python3
"""Бенчмарк композита «Щит·Студии»: время и пик RSS на 4096×2731.

Запуск:
    python scripts/bench_compose.py            # 3 итерации full + preview
    python scripts/bench_compose.py --json     # машиночитаемый вывод
    python scripts/bench_compose.py --iters 5 --preview 1400

Ориентиры этапа 1 (референсная машина): полный композит 4096×2731 —
≤ 2 с и пик RSS ≤ 500 МБ; preview 1400 px — ≤ 200 мс. Скрипт не падает
при превышении, а печатает фактические значения и предупреждение.
"""

from __future__ import annotations

import argparse
import json
import resource
import sys
import time
from pathlib import Path
from typing import Any

import numpy as np

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from server import pipeline  # noqa: E402

FULL_MS_BUDGET = 2000.0
RSS_MB_BUDGET = 500.0
PREVIEW_MS_BUDGET = 200.0


def peak_rss_mb() -> float:
    """Пиковый RSS процесса в МБ (Linux/macOS: ru_maxrss в КБ)."""
    return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024.0


def _make_inputs(width: int, height: int, seed: int = 42) -> tuple[np.ndarray, np.ndarray]:
    rng = np.random.default_rng(seed)
    base = rng.integers(0, 256, (height, width, 3), dtype=np.uint8)
    repl_h = max(64, min(1024, height // 3))
    repl_w = max(64, min(1536, width // 3))
    repl = rng.integers(0, 256, (repl_h, repl_w, 3), dtype=np.uint8)
    return base, repl


def _bench(fn: Any, iters: int) -> list[float]:
    times: list[float] = []
    for _ in range(iters):
        t0 = time.perf_counter()
        fn()
        times.append((time.perf_counter() - t0) * 1000.0)
    return times


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Бенчмарк pipeline.compose (время и пик RSS)")
    ap.add_argument("--width", type=int, default=4096, help="ширина исходника, px")
    ap.add_argument("--height", type=int, default=2731, help="высота исходника, px")
    ap.add_argument("--preview", type=int, default=1400, help="сторона preview, px")
    ap.add_argument("--iters", type=int, default=3, help="число замеров")
    ap.add_argument("--json", action="store_true", help="вывести JSON")
    args = ap.parse_args(argv)
    if args.iters < 1 or args.width < 64 or args.height < 64:
        ap.error("iters ≥ 1, width/height ≥ 64")

    base, repl = _make_inputs(args.width, args.height)
    quad = [[0.18, 0.2], [0.82, 0.18], [0.86, 0.8], [0.14, 0.78]]
    params = dict(pipeline.DEFAULT_PARAMS)

    # Прогрев: импорт OpenCV уже выполнен, но кэши аллокатора и кодеки — нет.
    pipeline.compose_preview(base, repl, quad, params, args.preview)

    preview_ms = _bench(
        lambda: pipeline.compose_preview(base, repl, quad, params, args.preview), args.iters
    )
    full_ms = _bench(
        lambda: pipeline.compose(base, repl, quad, params, scale=1.0),
        args.iters,
    )
    rss = peak_rss_mb()

    full_med = sorted(full_ms)[len(full_ms) // 2]
    prev_med = sorted(preview_ms)[len(preview_ms) // 2]
    warnings: list[str] = []
    if full_med > FULL_MS_BUDGET:
        warnings.append(f"полный композит {full_med:.0f} мс > {FULL_MS_BUDGET:.0f} мс")
    if rss > RSS_MB_BUDGET:
        warnings.append(f"пик RSS {rss:.0f} МБ > {RSS_MB_BUDGET:.0f} МБ")
    if prev_med > PREVIEW_MS_BUDGET:
        warnings.append(f"preview {prev_med:.0f} мс > {PREVIEW_MS_BUDGET:.0f} мс")

    result: dict[str, Any] = {
        "width": args.width,
        "height": args.height,
        "preview_side": args.preview,
        "iters": args.iters,
        "preview_ms": [round(v, 1) for v in preview_ms],
        "preview_median_ms": round(prev_med, 1),
        "full_ms": [round(v, 1) for v in full_ms],
        "full_median_ms": round(full_med, 1),
        "peak_rss_mb": round(rss, 1),
        "budgets": {
            "full_ms": FULL_MS_BUDGET,
            "preview_ms": PREVIEW_MS_BUDGET,
            "rss_mb": RSS_MB_BUDGET,
        },
        "warnings": warnings,
    }
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print(f"Вход: {args.width}×{args.height}, preview {args.preview} px, итераций {args.iters}")
        print(f"preview: медиана {prev_med:.1f} мс ({', '.join(f'{v:.1f}' for v in preview_ms)})")
        print(f"full:    медиана {full_med:.1f} мс ({', '.join(f'{v:.1f}' for v in full_ms)})")
        print(f"пик RSS: {rss:.1f} МБ")
        for w in warnings:
            print(f"ВНИМАНИЕ: {w}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
