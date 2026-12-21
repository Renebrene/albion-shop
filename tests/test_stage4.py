"""Этап 4: слой «Оставить поверх» (окклюзии) и геометрия."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import numpy as np
from fastapi.testclient import TestClient

from server.main import create_app

from .conftest import decode_image, make_image_bytes, make_mask_data_url, make_settings

QUAD = [[0.05, 0.05], [0.95, 0.05], [0.95, 0.95], [0.05, 0.95]]


def _gradient_png(w: int = 160, h: int = 120) -> bytes:
    """Плавный градиент: реалистичен для JPEG-предпросмотра (в отличие от шума)."""
    import cv2

    x = np.linspace(0, 255, w, dtype=np.float32)
    y = np.linspace(0, 255, h, dtype=np.float32)
    img = np.zeros((h, w, 3), np.uint8)
    img[..., 0] = np.tile(x, (h, 1))
    img[..., 1] = np.tile(y[:, None], (1, w))
    img[..., 2] = 128
    ok, buf = cv2.imencode(".png", img)
    assert ok
    return buf.tobytes()


def _upload(client: TestClient) -> dict[str, Any]:
    r = client.post(
        "/api/v1/s",
        files={"file": ("photo.png", _gradient_png(), "image/png")},
    )
    assert r.status_code == 200, r.text
    up = r.json()
    r = client.post(
        f"/api/v1/s/{up['sid']}/repl",
        files={"file": ("repl.png", make_image_bytes(color=(0, 200, 0)), "image/png")},
    )
    assert r.status_code == 200, r.text
    return up


def test_occluder_keeps_original_pixels_in_export(tmp_path: Path) -> None:
    with TestClient(create_app(make_settings(tmp_path))) as c:
        up = _upload(c)
        sid = up["sid"]
        src = decode_image(c.get(f"/files/{sid}/source.png").content)
        occluder = make_mask_data_url(160, 120, [(20, 20, 60, 60)])
        r = c.post(
            f"/api/v1/s/{sid}/export",
            json={
                "quad": QUAD,
                "params": {},
                "fmt": "png",
                "base": "source",
                "occluder": occluder,
            },
        )
        assert r.status_code == 200, r.text
        out = decode_image(r.content)
        # Под окклюдером (провод/ветка) остаются ровно исходные пиксели.
        assert np.array_equal(out[20:60, 20:60], src[20:60, 20:60])
        # А вне него щит заменён зелёной рекламой.
        assert out[80, 80][1] > 150


def test_occluder_preview_and_invalid_mask(tmp_path: Path) -> None:
    with TestClient(create_app(make_settings(tmp_path))) as c:
        up = _upload(c)
        sid = up["sid"]
        src = decode_image(c.get(f"/files/{sid}/source.png").content)
        occluder = make_mask_data_url(160, 120, [(20, 20, 60, 60)])
        r = c.post(
            f"/api/v1/s/{sid}/compose",
            json={"quad": QUAD, "params": {}, "occluder": occluder},
        )
        assert r.status_code == 200, r.text
        preview = decode_image(c.get(r.json()["url"]).content)
        # preview.jpg сжат с потерями (шум — худший случай для JPEG), поэтому
        # сравниваем средние цвета: под окклюдером они близки к исходнику,
        # а не к зелёной замене.
        src_mean = src[25:55, 25:55].reshape(-1, 3).mean(axis=0)
        prev_mean = preview[25:55, 25:55].reshape(-1, 3).mean(axis=0)
        assert np.abs(src_mean - prev_mean).max() < 25, (src_mean, prev_mean)
        # Битая маска окклюдера → 422, не 500.
        bad = c.post(f"/api/v1/s/{sid}/compose", json={"quad": QUAD, "occluder": "bad"})
        assert bad.status_code == 422


def test_export_reuses_session_spec_and_matches_preview(tmp_path: Path) -> None:
    import cv2

    with TestClient(create_app(make_settings(tmp_path))) as c:
        up = _upload(c)
        sid = up["sid"]
        quad = [[0.1, 0.1], [0.9, 0.1], [0.9, 0.9], [0.1, 0.9]]
        occ = make_mask_data_url(160, 120, [(30, 30, 70, 70)])
        r = c.post(
            f"/api/v1/s/{sid}/compose",
            json={"quad": quad, "params": {"color": 40}, "occluder": occ},
        )
        assert r.status_code == 200, r.text
        preview = decode_image(c.get(r.json()["url"]).content)
        # Экспорт без quad/params/occluder повторяет спецификацию предпросмотра.
        r = c.post(f"/api/v1/s/{sid}/export", json={"fmt": "png", "base": "source"})
        assert r.status_code == 200, r.text
        full = decode_image(r.content)
        small = cv2.resize(full, (preview.shape[1], preview.shape[0]), interpolation=cv2.INTER_AREA)
        mae = np.abs(small.astype(int) - preview.astype(int)).mean()
        assert mae < 12, mae
        # Окклюдер сохранён в сессии и доступен как файл.
        assert c.get(f"/files/{sid}/occluder.png").status_code == 200


def test_export_without_spec_returns_422(tmp_path: Path) -> None:
    with TestClient(create_app(make_settings(tmp_path))) as c:
        up = _upload(c)
        r = c.post(f"/api/v1/s/{up['sid']}/export", json={"fmt": "png"})
        assert r.status_code == 422
        assert "углы" in r.json()["detail"]
