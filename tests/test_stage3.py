"""Этап 3: защитная маска и гарантия «вне маски ничего не меняется»."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import numpy as np
from fastapi.testclient import TestClient

from server.main import create_app

from .conftest import decode_image, make_image_bytes, make_mask_data_url, make_settings


def _upload(client: TestClient, **kwargs: Any) -> dict[str, Any]:
    r = client.post(
        "/api/v1/s", files={"file": ("photo.png", make_image_bytes(**kwargs), "image/png")}
    )
    assert r.status_code == 200, r.text
    return r.json()


def _changed(before: np.ndarray, after: np.ndarray) -> np.ndarray:
    return np.any(before != after, axis=2)


def test_protect_mask_keeps_pixels(tmp_path: Path) -> None:
    with TestClient(create_app(make_settings(tmp_path))) as c:
        up = _upload(c, noise=True)
        src = decode_image(c.get(f"/files/{up['sid']}/source.png").content)
        mask = make_mask_data_url(160, 120, [(20, 20, 120, 100)])
        protect = make_mask_data_url(160, 120, [(40, 40, 80, 80)])
        r = c.post(
            f"/api/v1/s/{up['sid']}/inpaint",
            json={"mask": mask, "protect": protect, "engine": "opencv", "dilate": 0},
        )
        assert r.status_code == 200, r.text
        cleaned = decode_image(c.get(r.json()["url"]).content)
        # Защищённая область не изменилась ни на пиксель.
        assert np.array_equal(cleaned[40:80, 40:80], src[40:80, 40:80])
        changed = _changed(src, cleaned)
        assert not changed[40:80, 40:80].any()
        # А вне защиты маска удаления сработала.
        assert changed[25:35, 25:35].any()


def test_full_protection_returns_422(tmp_path: Path) -> None:
    with TestClient(create_app(make_settings(tmp_path))) as c:
        up = _upload(c)
        rect = [(20, 20, 80, 80)]
        r = c.post(
            f"/api/v1/s/{up['sid']}/inpaint",
            json={
                "mask": make_mask_data_url(160, 120, rect),
                "protect": make_mask_data_url(160, 120, rect),
                "dilate": 0,
            },
        )
        assert r.status_code == 422
        assert "защит" in r.json()["detail"]


def test_comfyui_result_is_composited_by_mask_and_protection(tmp_path: Path) -> None:
    app = create_app(make_settings(tmp_path))
    with TestClient(app) as c:
        svc = app.state.services
        up = _upload(c, noise=True)
        src = decode_image(c.get(f"/files/{up['sid']}/source.png").content)

        async def fake_alive(force: bool = False) -> bool:
            return True

        async def fake_generate(*args: Any, **kwargs: Any) -> bytes:
            # «Модель» вернула совершенно другой кадр целиком.
            return make_image_bytes(160, 120, (220, 30, 30))

        svc.comfy.alive = fake_alive  # type: ignore[method-assign]
        svc.comfy.generate = fake_generate  # type: ignore[method-assign]

        mask = make_mask_data_url(160, 120, [(30, 30, 100, 90)])
        protect = make_mask_data_url(160, 120, [(50, 50, 70, 70)])
        r = c.post(
            f"/api/v1/s/{up['sid']}/inpaint-prompt",
            json={"prompt": "test", "mask": mask, "protect": protect, "dilate": 0},
        )
        assert r.status_code == 200, r.text
        cleaned = decode_image(c.get(r.json()["url"]).content)
        changed = _changed(src, cleaned)
        # Вне маски удаления пиксели исходника не тронуты.
        assert not changed[:28, :].any()
        assert not changed[:, :28].any()
        assert not changed[92:, :].any()
        assert not changed[:, 102:].any()
        # Внутри маски, но под защитой — тоже не тронуты.
        assert not changed[50:70, 50:70].any()
        # А внутри маски вне защиты результат модели применён.
        assert changed[35:45, 35:45].any()


def test_prompt_protect_requires_mask(tmp_path: Path) -> None:
    with TestClient(create_app(make_settings(tmp_path))) as c:
        up = _upload(c)
        r = c.post(
            f"/api/v1/s/{up['sid']}/inpaint-prompt",
            json={"prompt": "test", "protect": make_mask_data_url(160, 120)},
        )
        assert r.status_code == 422
        assert "требует основной маски" in r.json()["detail"]


def test_provider_registry() -> None:
    from server import providers

    assert providers.get("opencv").name == "opencv"
    assert providers.get("lama").name == "lama"
    # Неизвестный движок безопасно падает на OpenCV.
    assert providers.get("unknown").name == "opencv"
    assert {e["name"] for e in providers.engines()} == {"opencv", "lama"}
