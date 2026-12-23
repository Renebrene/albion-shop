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


def test_compose_stats_default_and_validation(tmp_path: Path) -> None:
    with TestClient(create_app(make_settings(tmp_path))) as c:
        up = _upload(c)
        sid = up["sid"]
        r = c.post(f"/api/v1/s/{sid}/compose", json={"quad": QUAD})
        assert r.status_code == 200, r.text
        st = c.get(f"/api/v1/s/{sid}").json()
        assert st["params"]["color"] == 0 and st["params"]["stats"] == "shield"
        r = c.post(
            f"/api/v1/s/{sid}/compose",
            json={"quad": QUAD, "params": {"stats": "surround", "color": 30}},
        )
        assert r.status_code == 200, r.text
        assert c.get(f"/api/v1/s/{sid}").json()["params"]["stats"] == "surround"
        bad = c.post(f"/api/v1/s/{sid}/compose", json={"quad": QUAD, "params": {"stats": "x"}})
        assert bad.status_code == 422


def test_history_goto_api(tmp_path: Path) -> None:
    with TestClient(create_app(make_settings(tmp_path))) as c:
        up = _upload(c)
        sid = up["sid"]
        for rect in ([(15, 20, 50, 45)], [(90, 60, 130, 90)]):
            mask = make_mask_data_url(160, 120, rect)
            r = c.post(f"/api/v1/s/{sid}/inpaint", json={"mask": mask, "engine": "opencv"})
            assert r.status_code == 200, r.text
        r = c.post(f"/api/v1/s/{sid}/history/goto", json={"index": 1})
        assert r.status_code == 200, r.text
        j = r.json()
        assert j["index"] == 1 and j["cleaned"] is True and j["can_redo"] is True
        assert [e["active"] for e in j["entries"]] == [True, False]
        assert c.get(j["url"]).status_code == 200
        z = c.post(f"/api/v1/s/{sid}/history/goto", json={"index": 0})
        assert z.status_code == 200
        assert z.json()["cleaned"] is False and z.json()["url"] is None
        assert c.get(f"/files/{sid}/cleaned.png").status_code == 404
        assert c.post(f"/api/v1/s/{sid}/history/goto", json={"index": 9}).status_code == 409
        assert c.post(f"/api/v1/s/{sid}/history/goto", json={"index": -1}).status_code == 422


def test_presets_in_session(tmp_path: Path) -> None:
    with TestClient(create_app(make_settings(tmp_path))) as c:
        up = _upload(c)
        sid = up["sid"]
        assert c.get(f"/api/v1/s/{sid}/presets").json()["presets"] == {}
        body = {"name": "Тёплый вечер", "params": {"color": 42, "light": 80, "stats": "mix"}}
        r = c.post(f"/api/v1/s/{sid}/presets", json=body)
        assert r.status_code == 200, r.text
        saved = r.json()["presets"]["Тёплый вечер"]
        assert saved["color"] == 42 and saved["stats"] == "mix"
        # Пресеты входят в состояние сессии (восстановление UI).
        st = c.get(f"/api/v1/s/{sid}").json()
        assert st["presets"]["Тёплый вечер"]["light"] == 80
        # Перезапись тем же именем и удаление.
        r = c.post(
            f"/api/v1/s/{sid}/presets",
            json={"name": "Тёплый вечер", "params": {"color": 10}},
        )
        assert r.status_code == 200
        assert len(r.json()["presets"]) == 1
        assert r.json()["presets"]["Тёплый вечер"]["color"] == 10
        d = c.delete(f"/api/v1/s/{sid}/presets/" + "Тёплый вечер")
        assert d.status_code == 200 and d.json()["presets"] == {}
        assert c.delete(f"/api/v1/s/{sid}/presets/none").status_code == 404
        # Некорректное имя и владелец.
        bad = c.post(f"/api/v1/s/{sid}/presets", json={"name": "a/b", "params": {}})
        assert bad.status_code == 422
        other = c.get(f"/api/v1/s/{sid}/presets", headers={"X-Owner": "bob"})
        assert other.status_code == 404


def test_storage_migration_adds_presets_column(tmp_path: Path) -> None:
    import sqlite3

    from server.storage import SCHEMA_VERSION, Storage

    db = tmp_path / "old.db"
    con = sqlite3.connect(db)
    con.executescript(
        """
        CREATE TABLE sessions (
            sid TEXT PRIMARY KEY, owner_id TEXT NOT NULL, title TEXT NOT NULL DEFAULT '',
            created_at REAL NOT NULL, updated_at REAL NOT NULL,
            quad TEXT, params TEXT, pinned INTEGER NOT NULL DEFAULT 0
        );
        PRAGMA user_version=1;
        """
    )
    con.execute(
        "INSERT INTO sessions (sid, owner_id, created_at, updated_at) VALUES (?, ?, 1, 1)",
        ("old-session", "local"),
    )
    con.commit()
    con.close()
    st = Storage(db)
    try:
        row = st.get_session("old-session")
        assert row is not None and row["presets"] == {}
        st.update_session("old-session", presets={"p": {"color": 5}})
        assert st.get_session("old-session")["presets"] == {"p": {"color": 5}}
        con2 = sqlite3.connect(db)
        assert con2.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
        con2.close()
    finally:
        st.close()
