"""Этап 4.3: автопоиск четырёхугольника щита (ML ONNX + контурный fallback)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import cv2
import numpy as np
import pytest
from fastapi.testclient import TestClient

from server import detect, pipeline
from server.main import create_app

from .conftest import make_image_bytes, make_settings


def make_billboard_scene(
    width: int = 900, height: int = 600, rect: tuple[int, int, int, int] = (180, 80, 660, 360)
) -> tuple[np.ndarray, tuple[int, int, int, int]]:
    """Синтетическое «фото»: текстурированный фон и яркий щит с рамкой и «текстом»."""
    rng = np.random.default_rng(3)
    img = np.full((height, width, 3), (90, 120, 160), np.uint8)
    noise = rng.normal(0, 8, (height, width, 3)).clip(-25, 25).astype(np.int16)
    img = np.clip(img.astype(np.int16) + noise, 0, 255).astype(np.uint8)
    cv2.rectangle(img, (0, int(height * 0.63)), (width, height), (70, 75, 80), -1)
    for i in range(6):
        x = 20 + i * 150
        cv2.rectangle(
            img,
            (x, int(height * 0.2)),
            (x + 90, int(height * 0.63)),
            (60 + i * 10, 80 + i * 8, 110 + i * 6),
            -1,
        )
    x1, y1, x2, y2 = rect
    cv2.rectangle(img, (x1 - 6, y1 - 6), (x2 + 6, y2 + 6), (25, 25, 25), -1)
    cv2.rectangle(img, (x1, y1), (x2, y2), (235, 220, 180), -1)
    cv2.rectangle(img, (x1 + 20, y1 + 20), (x1 + 170, y1 + 110), (40, 40, 190), -1)
    for i in range(4):
        cv2.rectangle(
            img, (x1 + 200, y1 + 30 + i * 38), (x2 - 30, y1 + 50 + i * 38), (50, 50, 60), -1
        )
    cv2.rectangle(img, (x1 + 20, y2 - 70), (x2 - 20, y2 - 25), (30, 130, 60), -1)
    return img, rect


def _quad_bbox_iou(quad: list[list[float]], width: int, height: int, gt: Any) -> float:
    xs = [p[0] * width for p in quad]
    ys = [p[1] * height for p in quad]
    return detect._iou((min(xs), min(ys), max(xs), max(ys)), gt)


# --------------------------------------------------------------------------- #
# Контурный fallback и классический контракт
# --------------------------------------------------------------------------- #
def test_classic_finds_synthetic_billboard(tmp_path: Path) -> None:
    img, rect = make_billboard_scene()
    res = detect.detect_shield(
        img, model_path=tmp_path / "missing.onnx", engine="auto", max_candidates=3
    )
    assert res["engine"] == "classic"
    assert res["note"] and "контурный" in res["note"]
    assert res["candidates"], "щит на синтетической сцене должен находиться"
    top = res["candidates"][0]
    pipeline.validate_quad(top["quad"])  # выпуклый, без самопересечений, 4 угла
    assert _quad_bbox_iou(top["quad"], 900, 600, rect) >= 0.85
    assert 0.0 < top["score"] <= 1.0
    assert isinstance(res["ms"], int) and res["ms"] >= 0
    # Вложенная «картинка» внутри щита не должна выдаваться за второй щит.
    assert all(_quad_bbox_iou(c["quad"], 900, 600, rect) > 0.5 for c in res["candidates"])


def test_detect_on_empty_scene_returns_no_candidates(tmp_path: Path) -> None:
    img = np.full((300, 400, 3), (120, 120, 120), np.uint8)
    res = detect.detect_shield(img, model_path=tmp_path / "none.onnx", engine="auto")
    assert res["engine"] == "classic"
    assert res["candidates"] == []


def test_status_and_explicit_ml_without_model(tmp_path: Path) -> None:
    missing = tmp_path / "missing.onnx"
    st = detect.status(missing, engine="auto", conf=0.4)
    assert st["ml"] is False and st["active"] == "classic" and st["engine"] == "auto"
    assert detect.status(missing, engine="ml")["active"] is None
    assert detect.status(missing, engine="classic")["active"] == "classic"

    # Файл есть — статус обещает ML, не загружая сеть в память.
    dummy = tmp_path / "model.onnx"
    dummy.write_bytes(b"0" * 2048)
    st = detect.status(dummy, engine="ml")
    assert st["ml"] is True and st["active"] == "ml-onnx"

    img, _ = make_billboard_scene(320, 240, (80, 40, 240, 180))
    with pytest.raises(detect.DetectorError):
        detect.detect_shield(img, model_path=missing, engine="ml")
    with pytest.raises(detect.DetectorError):
        detect.detect_shield(img, engine="unknown")


def test_ml_with_broken_model_falls_back_to_classic(tmp_path: Path) -> None:
    broken = tmp_path / "broken.onnx"
    broken.write_bytes(b"not an onnx model" * 200)
    img, _ = make_billboard_scene()
    res = detect.detect_shield(img, model_path=broken, engine="auto")
    assert res["engine"] == "classic"
    assert res["note"]


def test_onnx_smoke_if_model_installed() -> None:
    model = detect.resolve_model_path(None)
    if not model.is_file():
        pytest.skip("ONNX-модель детектора не установлена (gitignored models/)")
    img, _ = make_billboard_scene()
    res = detect.detect_shield(img, model_path=model, engine="ml")
    assert res["engine"] == "ml-onnx"
    assert isinstance(res["candidates"], list)
    assert res["ms"] >= 0


# --------------------------------------------------------------------------- #
# Разбор выхода YOLO-World / выбор кандидатов
# --------------------------------------------------------------------------- #
def test_decode_predictions_maps_letterbox_and_nms() -> None:
    # Оригинал 1000×500 → letterbox 640: r=0.64, dx=0, dy=160, nh=320.
    r, dx, dy = 0.64, 0, 160
    width, height = 1000, 500

    def row(box: tuple[int, int, int, int], scores: tuple[float, float, float]) -> list[float]:
        x1, y1, x2, y2 = box
        cx = ((x1 + x2) / 2.0) * r + dx
        cy = ((y1 + y2) / 2.0) * r + dy
        bw = (x2 - x1) * r
        bh = (y2 - y1) * r
        return [cx, cy, bw, bh, *scores]

    a = row((100, 100, 500, 300), (0.05, 0.95, 0.1))  # класс 1
    a_dup = row((105, 102, 505, 302), (0.05, 0.85, 0.1))  # тот же щит, ниже score
    c = row((650, 60, 900, 220), (0.05, 0.1, 0.88))  # класс 2, сравнимый по площади
    nested = row((150, 120, 350, 240), (0.6, 0.3, 0.1))  # часть A
    tiny = row((10, 10, 60, 40), (0.05, 0.05, 0.7))  # слишком маленький
    low = row((700, 400, 900, 480), (0.2, 0.2, 0.2))  # ниже conf
    arr = np.array([[a, a_dup, c, nested, tiny, low]], dtype=np.float32).transpose(0, 2, 1)
    assert arr.shape == (1, 7, 6)

    items = detect.decode_predictions(
        arr, scale=r, dx=dx, dy=dy, width=width, height=height, conf=0.4
    )
    labels = [it["label"] for it in items]
    assert "digital billboard screen" in labels and "advertising screen" in labels
    assert all(it["score"] >= 0.4 for it in items)
    # Дубликат A подавлен NMS, но остались A, C, вложенный (класс 0) и tiny.
    assert len(items) == 4
    assert sum(1 for it in items if it["label"] == "billboard") == 1
    top_a = next(it for it in items if it["label"] == "digital billboard screen")
    assert top_a["box"] == pytest.approx([100, 100, 500, 300], abs=0.5)
    assert top_a["score"] == pytest.approx(0.95, abs=1e-4)

    selected = detect.select_candidates(items, max_candidates=3, min_ratio=0.12)
    assert [it["label"] for it in selected] == ["digital billboard screen", "advertising screen"]
    assert selected[0]["box"] == pytest.approx([100, 100, 500, 300], abs=0.5)
    assert selected[1]["box"] == pytest.approx([650, 60, 900, 220], abs=0.5)


def test_decode_predictions_rejects_bad_shape() -> None:
    with pytest.raises(detect.DetectorError):
        detect.decode_predictions(
            np.zeros((1, 2, 10), dtype=np.float32),
            scale=1.0,
            dx=0,
            dy=0,
            width=100,
            height=100,
            conf=0.4,
        )


def test_refine_quad_follows_perspective_edges() -> None:
    rng = np.random.default_rng(1)
    img = np.full((480, 640, 3), (120, 140, 150), np.uint8)
    noise = rng.normal(0, 7, img.shape).clip(-25, 25).astype(np.int16)
    img = np.clip(img.astype(np.int16) + noise, 0, 255).astype(np.uint8)
    true_quad = np.array([[150, 100], [500, 70], [520, 330], [120, 360]], np.float32)
    cv2.fillPoly(img, [true_quad.astype(np.int32)], (230, 220, 190))
    cv2.polylines(img, [true_quad.astype(np.int32)], True, (20, 20, 20), 6)
    for i in range(3):
        cv2.line(img, (200, 140 + i * 50), (450, 120 + i * 50), (60, 60, 70), 10)
    refined = detect.refine_quad(img, (120, 70, 520, 360))
    assert refined.shape == (4, 2)
    # Углы совпадают с нарисованным трапециевидным щитом (без перспективы bbox дал бы >40 px).
    err = min(
        max(float(np.hypot(*(refined[(i + k) % 4] - true_quad[i]))) for i in range(4))
        for k in range(4)
    )
    assert err < 12.0, err


def test_refine_quad_falls_back_to_bbox_on_flat_image() -> None:
    img = np.full((200, 300, 3), 128, np.uint8)
    refined = detect.refine_quad(img, (50, 40, 250, 160))
    np.testing.assert_allclose(
        refined,
        [[50, 40], [250, 40], [250, 160], [50, 160]],
        atol=1e-3,
    )


# --------------------------------------------------------------------------- #
# API: POST /api/v1/s/{sid}/detect-shield
# --------------------------------------------------------------------------- #
def _upload_scene(client: TestClient) -> tuple[str, tuple[int, int, int, int], bytes]:
    img, rect = make_billboard_scene()
    ok, buf = cv2.imencode(".png", img)
    assert ok
    raw = buf.tobytes()
    r = client.post("/api/v1/s", files={"file": ("scene.png", raw, "image/png")})
    assert r.status_code == 200, r.text
    return r.json()["sid"], rect, raw


def test_api_detect_shield_classic_and_isolation(tmp_path: Path) -> None:
    with TestClient(create_app(make_settings(tmp_path))) as c:
        sid, rect, _ = _upload_scene(c)
        caps = c.get("/api/v1/caps").json()
        assert caps["shield"]["ml"] is False
        assert caps["shield"]["active"] == "classic"
        assert caps["shield"]["classes"][0] == "billboard"

        r = c.post(f"/api/v1/s/{sid}/detect-shield")
        assert r.status_code == 200, r.text
        j = r.json()
        assert j["found"] is True
        assert j["engine"] == "classic"
        assert isinstance(j["ms"], int) and j["ms"] >= 0
        pipeline.validate_quad(j["quad"])
        assert j["candidates"] and j["quad"] == j["candidates"][0]["quad"]
        assert j["label"] == "shield" and 0 < j["score"] <= 1
        assert _quad_bbox_iou(j["quad"], 900, 600, rect) >= 0.85
        for cand in j["candidates"]:
            pipeline.validate_quad(cand["quad"])
            assert set(cand) == {"quad", "score", "label"}

        # Чужая сессия/несуществующая сессия — 404, как у остальных эндпоинтов.
        assert (
            c.post(f"/api/v1/s/{sid}/detect-shield", headers={"X-Owner": "other"}).status_code
            == 404
        )
        assert c.post("/api/v1/s/nope/detect-shield").status_code == 404

        # Опциональный параметр conf не ломает пустой POST с телом {}.
        r = c.post(f"/api/v1/s/{sid}/detect-shield", json={})
        assert r.status_code == 200 and r.json()["found"] is True


def test_api_detect_shield_ml_explicit_without_model_503(tmp_path: Path) -> None:
    settings = make_settings(
        tmp_path, STUDIO_SHIELD_ENGINE="ml", STUDIO_SHIELD_MODEL=tmp_path / "none.onnx"
    )
    with TestClient(create_app(settings)) as c:
        assert c.get("/api/v1/caps").json()["shield"]["active"] is None
        sid, _, _ = _upload_scene(c)
        r = c.post(f"/api/v1/s/{sid}/detect-shield")
        assert r.status_code == 503
        assert "модель" in r.json()["detail"].lower()


def test_api_detect_shield_not_found_on_blank_scene(tmp_path: Path) -> None:
    with TestClient(create_app(make_settings(tmp_path))) as c:
        r = c.post(
            "/api/v1/s",
            files={"file": ("blank.png", make_image_bytes(320, 200), "image/png")},
        )
        assert r.status_code == 200
        sid = r.json()["sid"]
        j = c.post(f"/api/v1/s/{sid}/detect-shield").json()
        assert j["found"] is False
        assert j["quad"] is None and j["candidates"] == []
        assert j["engine"] == "classic"
