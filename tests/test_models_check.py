from __future__ import annotations

import json
import math
from pathlib import Path

import numpy as np
import pytest

from scripts import check_models as cm


def _gradient(h: int = 80, w: int = 120) -> np.ndarray:
    x = np.linspace(0, 255, w, dtype=np.float32)
    y = np.linspace(0, 255, h, dtype=np.float32)
    img = np.zeros((h, w, 3), np.uint8)
    img[..., 0] = np.tile(x, (h, 1))
    img[..., 1] = np.tile(y[:, None], (1, w))
    img[..., 2] = 128
    return img


def test_metrics_identical_and_degraded() -> None:
    img = _gradient()
    mask = np.zeros(img.shape[:2], np.uint8)
    mask[20:50, 30:80] = 255
    assert math.isinf(cm.psnr(img, img, mask))
    assert cm.ssim(img, img, mask) == pytest.approx(1.0, abs=1e-6)

    noisy = img.copy()
    rng = np.random.default_rng(1)
    noisy[mask > 0] = rng.integers(0, 256, (int((mask > 0).sum()), 3), dtype=np.uint8)
    assert 0 < cm.psnr(img, noisy, mask) < 25
    assert 0 < cm.ssim(img, noisy, mask) < 0.95
    # Вне маски PSNR не видит изменений: портим только пиксели вне маски.
    outside = img.copy()
    outside[mask == 0] = 0
    assert math.isinf(cm.psnr(img, outside, mask))


@pytest.mark.parametrize("name", ["sky", "foliage", "building"])
def test_make_occluder_deterministic_and_masked(name: str) -> None:
    clean = np.full((160, 240, 3), 210, np.uint8)
    occ1, mask1 = cm.make_occluder(name, clean)
    occ2, mask2 = cm.make_occluder(name, clean)
    assert np.array_equal(occ1, occ2)
    assert np.array_equal(mask1, mask2)
    assert occ1.shape == clean.shape
    assert mask1.dtype == np.uint8 and int(mask1.max()) == 255
    share = float((mask1 > 0).mean())
    assert 0.005 < share < 0.35
    # Вне маски исходник не тронут, под маской объект реально нарисован.
    assert np.array_equal(occ1[mask1 == 0], clean[mask1 == 0])
    assert not np.array_equal(occ1[mask1 > 0], clean[mask1 > 0])


def test_check_models_cli_opencv_only(tmp_path: Path) -> None:
    out = tmp_path / "out"
    assert cm.main(["--engines", "opencv", "--out", str(out)]) == 0
    assert (out / "report.json").is_file()
    assert (out / "comparison.jpg").is_file()
    for name in ("sky", "foliage", "building"):
        assert (out / f"{name}_mask.png").is_file()
        assert (out / f"{name}_opencv.jpg").is_file()
    report = json.loads((out / "report.json").read_text(encoding="utf-8"))
    assert report["engines"] == ["opencv"]
    assert len(report["scenes"]) == 3
    for scene in report["scenes"]:
        m = scene["metrics"]["opencv"]
        assert m["psnr"] > 0 and 0 < m["ssim"] < 1
        assert m["ms"] > 0
