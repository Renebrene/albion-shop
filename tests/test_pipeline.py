from __future__ import annotations

import base64
import io
import sys
import types
from pathlib import Path

import cv2
import numpy as np
import pytest
from PIL import Image

from server import pipeline
from tests.conftest import make_image_bytes, make_mask_data_url


# --------------------------------------------------------------------------- #
# validate_quad
# --------------------------------------------------------------------------- #
def test_validate_quad_accepts_convex_and_clamps() -> None:
    q = pipeline.validate_quad([[0.1, 0.2], [0.9, 0.2], [0.9, 0.8], [0.1, 0.8]])
    assert len(q) == 4
    assert all(isinstance(v, float) for p in q for v in p)

    clamped = pipeline.validate_quad([[-5, 0], [9, 0], [9, 9], [-5, 9]])
    assert clamped == [[-1.0, 0.0], [2.0, 0.0], [2.0, 2.0], [-1.0, 2.0]]


@pytest.mark.parametrize(
    "quad",
    [
        [[0, 0], [1, 0], [1, 1]],
        [[0, 0], [1, 0], [1, 1], [0, 1], [0.5, 0.5]],
        [[0, 0], [1, 0], [1, "x"], [0, 1]],
        [[0, 0], [1, 0], [1, 1], [0]],
        [[0, 0], [0.5, 0.5], [1, 1], [0, 1]],  # вырожденный (нулевая площадь)
        [[0, 0], [1, 1], [1, 0], [0, 1]],  # самопересечение (бант)
        [[0, float("nan")], [1, 0], [1, 1], [0, 1]],
        "not-a-quad",
        None,
    ],
)
def test_validate_quad_rejects_bad_geometry(quad: object) -> None:
    with pytest.raises(pipeline.QuadError):
        pipeline.validate_quad(quad)


# --------------------------------------------------------------------------- #
# decode_mask / dilate_mask
# --------------------------------------------------------------------------- #
def test_decode_mask_and_dilate() -> None:
    url = make_mask_data_url(20, 10, [(5, 2, 10, 8)])
    mask = pipeline.decode_mask(url, (10, 20))
    assert mask.shape == (10, 20) and mask.dtype == np.uint8
    assert set(np.unique(mask)) <= {0, 255}
    assert mask[4, 7] == 255
    assert mask[0, 0] == 0

    grown = pipeline.dilate_mask(mask, 2)
    assert grown.sum() > mask.sum()
    assert set(np.unique(grown)) <= {0, 255}
    assert grown[4, 3] == 255
    assert np.array_equal(pipeline.dilate_mask(mask, 0), mask)

    # Маска другого размера приводится к размеру изображения.
    resized = pipeline.decode_mask(make_mask_data_url(4, 2, [(0, 0, 2, 2)]), (40, 80))
    assert resized.shape == (40, 80)
    assert resized[10, 20] == 255


@pytest.mark.parametrize(
    "url",
    [
        "",
        "not-a-data-url",
        "data:text/plain;base64,AAAA",
        "data:image/png;base64,@@@",
        "data:image/png;base64,AAAA",  # не PNG
    ],
)
def test_decode_mask_rejects_bad_input(url: str) -> None:
    with pytest.raises(pipeline.MaskError):
        pipeline.decode_mask(url, (10, 10))


# --------------------------------------------------------------------------- #
# save_upload / load_image_bgr
# --------------------------------------------------------------------------- #
def test_save_upload_png_alpha_and_exif(tmp_path: Path) -> None:
    rgba = Image.new("RGBA", (32, 24), (255, 0, 0, 0))
    buf = io.BytesIO()
    rgba.save(buf, "PNG")
    dst = tmp_path / "source.png"
    w, h = pipeline.save_upload(buf.getvalue(), dst)
    assert (w, h) == (32, 24)
    saved = pipeline.imread(dst)
    assert saved.shape == (24, 32, 3)
    # Прозрачный пиксель наложен на белый фон.
    assert saved[0, 0].tolist() == [255, 255, 255]
    assert list(tmp_path.glob(".*.tmp")) == []

    # EXIF orientation=6 → поворот на 90°: 40x20 становится 20x40.
    photo = make_image_bytes(40, 20, fmt="JPEG", exif_orientation=6)
    w2, h2 = pipeline.save_upload(photo, tmp_path / "photo.png")
    assert (w2, h2) == (20, 40)


def test_save_upload_caps_side_and_limits(tmp_path: Path) -> None:
    raw = make_image_bytes(100, 50)
    w, h = pipeline.save_upload(raw, tmp_path / "small.png", max_side=40, max_pixels=10_000)
    assert (w, h) == (40, 20)

    with pytest.raises(pipeline.ImageValidationError, match="Слишком большое"):
        pipeline.save_upload(raw, tmp_path / "no.png", max_pixels=1000)
    assert not (tmp_path / "no.png").exists()

    with pytest.raises(pipeline.ImageValidationError):
        pipeline.save_upload(b"", tmp_path / "empty.png")


@pytest.mark.parametrize(
    "raw",
    [
        b"plain text, not an image",
        make_image_bytes(16, 16, fmt="GIF"),
        make_image_bytes(16, 16, fmt="BMP"),
    ],
)
def test_save_upload_rejects_unsupported_formats(tmp_path: Path, raw: bytes) -> None:
    with pytest.raises(pipeline.ImageValidationError):
        pipeline.save_upload(raw, tmp_path / "bad.png")


def test_save_upload_accepts_mpo_camera_jpeg(tmp_path: Path) -> None:
    """MPO (многокадровый JPEG камер, встречается в базе фото) → основной кадр."""
    img = Image.new("RGB", (32, 20), (30, 120, 200))
    buf = io.BytesIO()
    img.save(
        buf,
        format="MPO",
        save_all=True,
        append_images=[Image.new("RGB", (32, 20), (1, 2, 3))],
    )
    raw = buf.getvalue()
    assert Image.open(io.BytesIO(raw)).format == "MPO"
    size = pipeline.save_upload(raw, tmp_path / "CAMERA.JPG")
    assert size == (32, 20)
    arr = pipeline.imread(tmp_path / "CAMERA.JPG")
    assert arr.shape[:2] == (20, 32)
    assert np.abs(arr[5, 5].astype(int) - np.array([200, 120, 30])).max() <= 3


def test_load_image_bgr_reads_webp() -> None:
    raw = make_image_bytes(20, 10, (10, 20, 30), fmt="WEBP", lossless=True)
    arr = pipeline.load_image_bgr(raw)
    assert arr.shape == (10, 20, 3)
    # RGB (10,20,30) → BGR (30,20,10)
    assert arr[5, 5].tolist() == [30, 20, 10]


# --------------------------------------------------------------------------- #
# compose / compose_preview
# --------------------------------------------------------------------------- #
def _solid(h: int, w: int, bgr: tuple[int, int, int]) -> np.ndarray:
    return np.full((h, w, 3), bgr, dtype=np.uint8)


def _params(**kw: float) -> dict[str, float]:
    p = {"color": 0, "light": 0, "grain": 0, "blur": 0, "feather": 0, "opacity": 100}
    p.update(kw)
    return p


def test_compose_warps_into_quad_and_keeps_outside() -> None:
    base = _solid(150, 200, (255, 0, 0))  # синий в BGR
    repl = _solid(40, 60, (0, 0, 255))  # красный в BGR
    quad = [[0.2, 0.2], [0.8, 0.2], [0.8, 0.8], [0.2, 0.8]]
    out = pipeline.compose(base, repl, quad, _params())
    assert out.shape == base.shape and out.dtype == np.uint8
    assert out[75, 100].tolist() == [0, 0, 255]
    assert out[5, 5].tolist() == [255, 0, 0]
    assert out[145, 195].tolist() == [255, 0, 0]


def test_compose_default_params_and_opacity_zero() -> None:
    base = _solid(100, 120, (255, 0, 0))
    repl = _solid(30, 30, (0, 255, 0))
    quad = [[0.1, 0.1], [0.9, 0.1], [0.9, 0.9], [0.1, 0.9]]
    ident = pipeline.compose(base, repl, quad, _params(opacity=0))
    assert np.array_equal(ident, base)

    styled = pipeline.compose(base, repl, quad, dict(pipeline.DEFAULT_PARAMS))
    assert styled.shape == base.shape
    assert not np.array_equal(styled, base)


def test_compose_feather_blends_edge() -> None:
    base = _solid(100, 100, (0, 0, 0))
    repl = _solid(50, 50, (255, 255, 255))
    quad = [[0.2, 0.2], [0.8, 0.2], [0.8, 0.8], [0.2, 0.8]]
    sharp = pipeline.compose(base, repl, quad, _params(feather=0))
    soft = pipeline.compose(base, repl, quad, _params(feather=8))
    # На границе щита появляются промежуточные значения.
    edge_sharp = sharp[20:80, 20:80].astype(np.int32)
    edge_soft = soft[20:80, 20:80].astype(np.int32)
    assert not np.array_equal(edge_sharp, edge_soft)
    assert all(v >= 252 for v in soft[50, 50].tolist())
    assert soft[0, 0].tolist() == [0, 0, 0]


def test_compose_rejects_tiny_or_outside_quad() -> None:
    base = _solid(100, 100, (0, 0, 0))
    repl = _solid(10, 10, (255, 255, 255))
    with pytest.raises(ValueError):
        pipeline.compose(
            base, repl, [[0.5, 0.5], [0.501, 0.5], [0.501, 0.501], [0.5, 0.501]], _params()
        )
    with pytest.raises(ValueError):
        pipeline.compose(base, repl, [[2.5, 2.5], [3, 2.5], [3, 3], [2.5, 3]], _params())


def test_compose_preview_downscales_and_matches_scale() -> None:
    base = _solid(1000, 2000, (200, 100, 50))
    repl = _solid(100, 100, (50, 200, 100))
    quad = [[0.25, 0.25], [0.75, 0.25], [0.75, 0.75], [0.25, 0.75]]
    prev = pipeline.compose_preview(base, repl, quad, _params(), preview_side=500)
    assert prev.shape == (250, 500, 3)
    # Небольшой кадр не увеличивается.
    small = _solid(80, 120, (0, 0, 0))
    same = pipeline.compose_preview(small, repl, quad, _params(), preview_side=500)
    assert same.shape == (80, 120, 3)


def test_compose_preview_matches_full_downscaled() -> None:
    rng = np.random.default_rng(7)
    base = rng.integers(0, 256, (600, 900, 3), dtype=np.uint8)
    repl = rng.integers(0, 256, (200, 300, 3), dtype=np.uint8)
    quad = [[0.1, 0.15], [0.85, 0.1], [0.9, 0.9], [0.15, 0.85]]
    params = dict(pipeline.DEFAULT_PARAMS)
    full = pipeline.compose(base, repl, quad, params, scale=1.0)
    prev = pipeline.compose_preview(base, repl, quad, params, preview_side=300)
    assert prev.shape == (200, 300, 3)
    full_small = cv2.resize(full, (300, 200), interpolation=cv2.INTER_AREA)
    diff = np.abs(full_small.astype(np.int16) - prev.astype(np.int16)).mean()
    assert diff < 20.0


def test_default_params_brightness_only() -> None:
    assert pipeline.DEFAULT_PARAMS["color"] == 0
    assert pipeline.DEFAULT_PARAMS["stats"] == "shield"
    base = _solid(100, 120, (255, 0, 0))
    repl = _solid(30, 30, (0, 0, 255))
    quad = [[0.2, 0.2], [0.8, 0.2], [0.8, 0.8], [0.2, 0.8]]
    out = pipeline.compose(base, repl, quad, dict(pipeline.DEFAULT_PARAMS))
    # Режим «только яркость»: красная замена не перекрашивается в синий фон.
    assert int(out[50, 60][2]) > int(out[50, 60][0])


def test_order_quad_orders_shuffled_corners() -> None:
    shuffled = [[0.9, 0.8], [0.1, 0.2], [0.1, 0.8], [0.9, 0.2]]
    assert pipeline.order_quad(shuffled) == [
        [0.1, 0.2],
        [0.9, 0.2],
        [0.9, 0.8],
        [0.1, 0.8],
    ]
    with pytest.raises(pipeline.QuadError):
        pipeline.order_quad([[0, 0], [1, 0], [1, 1]])
    with pytest.raises(pipeline.QuadError):
        pipeline.order_quad([[0, 0], [1, 0], [float("nan"), 1], [0, 1]])


def test_compose_stats_sources() -> None:
    base = _solid(120, 160, (0, 0, 255))  # красное окружение (BGR)
    base[30:90, 40:120] = (255, 0, 0)  # синий старый щит
    repl = _solid(40, 40, (255, 255, 255))  # белая замена
    quad = [[0.25, 0.25], [0.75, 0.25], [0.75, 0.75], [0.25, 0.75]]
    p = _params(color=100)
    out_shield = pipeline.compose(base, repl, quad, {**p, "stats": "shield"})
    out_surround = pipeline.compose(base, repl, quad, {**p, "stats": "surround"})
    out_mix = pipeline.compose(base, repl, quad, {**p, "stats": "mix"})
    y, x = 60, 80
    # Цвет щита синий → центр синий; окружение красное → центр красный.
    assert int(out_shield[y, x][0]) > int(out_shield[y, x][2])
    assert int(out_surround[y, x][2]) > int(out_surround[y, x][0])
    assert not np.array_equal(out_mix, out_shield)
    assert not np.array_equal(out_mix, out_surround)
    with pytest.raises(ValueError):
        pipeline.compose(base, repl, quad, {**p, "stats": "bogus"})


def test_compose_stats_excludes_occluder_pixels() -> None:
    base = _solid(120, 160, (255, 0, 0))  # синий фон
    base[30:90, 40:80] = (0, 0, 0)  # тёмная половина щита под маской окклюдера
    occluder = np.zeros((120, 160), np.uint8)
    occluder[30:90, 40:80] = 255
    repl = _solid(40, 40, (255, 255, 255))
    quad = [[0.25, 0.25], [0.75, 0.25], [0.75, 0.75], [0.25, 0.75]]
    p = _params(color=100)
    without = pipeline.compose(base, repl, quad, p)
    with_occ = pipeline.compose(base, repl, quad, p, occluder=occluder)
    clean_base = _solid(120, 160, (255, 0, 0))
    ref = pipeline.compose(clean_base, repl, quad, p)
    y, x = 60, 100  # вне окклюдера, внутри щита
    # При исключении окклюдера статистика такая же, как у чистого синего щита.
    assert int(with_occ[y, x][0]) > 240
    assert np.abs(with_occ[y, x].astype(int) - ref[y, x].astype(int)).max() <= 2
    # Без исключения чёрные пиксели под окклюдером заметно затемняют замену.
    assert int(without[y, x][0]) < int(with_occ[y, x][0]) - 15
    # Под самим окклюдером остаются исходные пиксели.
    assert np.array_equal(with_occ[30:90, 40:80], base[30:90, 40:80])


# --------------------------------------------------------------------------- #
# composite_by_mask / inpaint
# --------------------------------------------------------------------------- #
def test_composite_by_mask_keeps_pixels_outside_mask_exact() -> None:
    base = _solid(80, 100, (10, 20, 30))
    pred = _solid(80, 100, (250, 250, 250))
    mask = np.zeros((80, 100), np.uint8)
    mask[30:50, 40:65] = 255
    out = pipeline.composite_by_mask(base, pred, mask, sigma=3.0)
    assert np.array_equal(out[mask == 0], base[mask == 0])
    assert all(v >= 248 for v in out[40, 50].tolist())
    # Внутри у границы — мягкий переход (растушёвка внутрь).
    assert 10 < int(out[30, 50, 0]) < 250


def test_composite_by_mask_empty_and_shape_mismatch() -> None:
    base = _solid(10, 10, (1, 2, 3))
    pred = _solid(10, 10, (9, 9, 9))
    empty = np.zeros((10, 10), np.uint8)
    assert np.array_equal(pipeline.composite_by_mask(base, pred, empty), base)
    with pytest.raises(ValueError):
        pipeline.composite_by_mask(base, _solid(5, 5, (0, 0, 0)), empty)


def test_inpaint_opencv_removes_object_and_preserves_outside() -> None:
    img = _solid(120, 160, (240, 240, 240))
    img[40:70, 50:100] = (10, 10, 10)
    mask = np.zeros((120, 160), np.uint8)
    mask[40:70, 50:100] = 255
    out, used, note = pipeline.inpaint(img, mask, "opencv")
    assert used == "opencv" and note is None
    assert out.shape == img.shape
    assert np.array_equal(out[mask == 0], img[mask == 0])
    region = out[40:70, 50:100]
    assert float(region.mean()) > 150.0
    assert float(region.mean()) > float(img[40:70, 50:100].mean())


def test_inpaint_lama_status_and_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    img = _solid(60, 60, (200, 200, 200))
    mask = np.zeros((60, 60), np.uint8)
    mask[20:40, 20:40] = 255

    monkeypatch.setattr(
        pipeline, "lama_status", lambda: {"installed": False, "weights": False, "ready": False}
    )
    out, used, note = pipeline.inpaint(img, mask, "lama")
    assert used == "opencv"
    assert note is not None and "не установлена" in note

    monkeypatch.setattr(
        pipeline, "lama_status", lambda: {"installed": True, "weights": False, "ready": False}
    )
    out2, used2, note2 = pipeline.inpaint(img, mask, "lama")
    assert used2 == "opencv"
    assert note2 is not None and "Веса LaMa" in note2

    calls: dict[str, object] = {}

    def fake_lama(im: np.ndarray, m: np.ndarray, *, lama_side: int) -> np.ndarray:
        calls["side"] = lama_side
        res = im.copy()
        res[m > 127] = (1, 2, 3)
        return res

    monkeypatch.setattr(
        pipeline, "lama_status", lambda: {"installed": True, "weights": True, "ready": True}
    )
    monkeypatch.setattr(pipeline, "_inpaint_lama", fake_lama)
    out3, used3, note3 = pipeline.inpaint(img, mask, "lama", lama_side=512)
    assert used3 == "lama" and note3 is None
    assert calls["side"] == 512
    assert out3[30, 30].tolist() == [1, 2, 3]
    assert np.array_equal(out3[mask == 0], img[mask == 0])


def test_lama_status_detects_installed_and_weights(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(pipeline.importlib.util, "find_spec", lambda name: None)
    st = pipeline.lama_status()
    assert st == {"installed": False, "weights": False, "ready": False}
    assert pipeline.lama_ready() is False

    monkeypatch.setattr(pipeline.importlib.util, "find_spec", lambda name: object())
    monkeypatch.setattr(pipeline, "_lama_weights_candidates", lambda: [tmp_path / "missing.pt"])
    st2 = pipeline.lama_status()
    assert st2 == {"installed": True, "weights": False, "ready": False}

    weights = tmp_path / "big-lama.pt"
    weights.write_bytes(b"w")
    monkeypatch.setattr(pipeline, "_lama_weights_candidates", lambda: [weights])
    st3 = pipeline.lama_status()
    assert st3 == {"installed": True, "weights": True, "ready": True}
    assert pipeline.lama_ready() is True


def test_cuda_ready_cached(monkeypatch: pytest.MonkeyPatch) -> None:
    fake_torch = types.ModuleType("torch")
    fake_cuda = types.SimpleNamespace(is_available=lambda: True)
    fake_torch.cuda = fake_cuda  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "torch", fake_torch)
    monkeypatch.setattr(pipeline, "_CUDA_CACHE", None)
    assert pipeline.cuda_ready() is True
    assert pipeline._CUDA_CACHE is True

    fake_cuda_false = types.SimpleNamespace(is_available=lambda: False)
    fake_torch2 = types.ModuleType("torch")
    fake_torch2.cuda = fake_cuda_false  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "torch", fake_torch2)
    monkeypatch.setattr(pipeline, "_CUDA_CACHE", None)
    assert pipeline.cuda_ready() is False


def test_imwrite_atomic_and_encode_error(tmp_path: Path) -> None:
    path = tmp_path / "out.png"
    arr = _solid(8, 8, (1, 2, 3))
    pipeline.imwrite(path, arr)
    assert pipeline.imread(path).shape == (8, 8, 3)
    assert list(tmp_path.glob(".*.tmp")) == []
    with pytest.raises(ValueError):
        pipeline.imwrite(tmp_path / "out.unknown", arr)


def test_mask_data_url_helper_roundtrip() -> None:
    url = make_mask_data_url(10, 10, [(0, 0, 10, 10)])
    assert url.startswith("data:image/png;base64,")
    raw = base64.b64decode(url.split(",", 1)[1])
    with Image.open(io.BytesIO(raw)) as im:
        assert im.size == (10, 10)
