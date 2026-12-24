from __future__ import annotations

import asyncio
import io
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import numpy as np
import pytest
from fastapi.testclient import TestClient
from PIL import Image

from server import pipeline
from server.config import Settings
from server.main import create_app
from tests.conftest import (
    decode_image,
    make_image_bytes,
    make_mask_data_url,
    make_settings,
)

SOURCE_COLOR = (0, 0, 255)  # синий RGB
REPL_COLOR = (255, 0, 0)  # красный RGB
FULL_QUAD = [[0.0, 0.0], [1.0, 0.0], [1.0, 1.0], [0.0, 1.0]]
SMALL_QUAD = [[0.05, 0.05], [0.25, 0.05], [0.25, 0.25], [0.05, 0.25]]
ZERO_PARAMS = {"color": 0, "light": 0, "grain": 0, "blur": 0, "feather": 0, "opacity": 100}


def create_session(
    client: TestClient,
    data: bytes | None = None,
    filename: str = "source.png",
    content_type: str = "image/png",
) -> dict[str, Any]:
    raw = data if data is not None else make_image_bytes(160, 120, SOURCE_COLOR)
    r = client.post("/api/v1/s", files={"file": (filename, raw, content_type)})
    assert r.status_code == 200, r.text
    return r.json()


def upload_repl(
    client: TestClient,
    sid: str,
    data: bytes | None = None,
    filename: str = "repl.png",
    content_type: str = "image/png",
) -> dict[str, Any]:
    raw = data if data is not None else make_image_bytes(80, 60, REPL_COLOR)
    r = client.post(f"/api/v1/s/{sid}/repl", files={"file": (filename, raw, content_type)})
    assert r.status_code == 200, r.text
    return r.json()


def _session_dir(services: Any, sid: str) -> Path:
    s = services.store.get(sid)
    return Path(s.dir)


# --------------------------------------------------------------------------- #
# healthz / caps / static
# --------------------------------------------------------------------------- #
def test_healthz_caps_and_static(client: TestClient) -> None:
    r = client.get("/healthz")
    assert r.status_code == 200 and r.json() == {"ok": True}

    caps = client.get("/api/v1/caps")
    assert caps.status_code == 200
    j = caps.json()
    for key in (
        "lama",
        "lama_installed",
        "lama_weights",
        "cuda",
        "comfyui",
        "comfyui_model",
        "comfyui_url",
    ):
        assert key in j
    assert j["comfyui"] is False
    assert j["comfyui_url"] == "http://127.0.0.1:9"
    assert isinstance(j["lama_installed"], bool) and isinstance(j["lama_weights"], bool)
    assert j["lama"] == (j["lama_installed"] and j["lama_weights"])
    assert client.get("/api/caps").json() == j
    assert client.get("/api/v1/caps?force=1").status_code == 200

    index = client.get("/")
    assert index.status_code == 200
    html = index.text
    assert "fonts.css" in html
    assert "fonts.googleapis.com" not in html and "fonts.gstatic.com" not in html
    assert client.get("/fonts.css").status_code == 200
    assert client.get("/js/main.js").status_code == 200
    assert client.get("/js/state.js").status_code == 200
    assert "js/main.js" in html


# --------------------------------------------------------------------------- #
# Загрузка исходника, файлы, безопасность путей
# --------------------------------------------------------------------------- #
def test_upload_source_and_file_whitelist(app_client: tuple[TestClient, Any]) -> None:
    client, services = app_client
    j = create_session(client)
    sid = j["sid"]
    assert j["width"] == 160 and j["height"] == 120 and j["dir"] == sid
    assert j["url"].startswith(f"/files/{sid}/source.png")

    img = client.get(j["url"])
    assert img.status_code == 200
    assert img.headers["content-type"] == "image/png"
    assert img.headers["cache-control"] == "no-store"
    arr = decode_image(img.content)
    assert arr.shape[:2] == (120, 160)

    # Алиас /api/s тоже работает для клиентов v0.1.
    alias = client.post(
        "/api/s",
        files={"file": ("s.png", make_image_bytes(32, 24), "image/png")},
    )
    assert alias.status_code == 200
    sid2 = alias.json()["sid"]
    assert client.get(f"/files/{sid2}/source.png").status_code == 200

    # Файл ещё не создан / не в whitelist / путь наружу (кодированные попытки обхода).
    assert client.get(f"/files/{sid}/cleaned.png").status_code == 404
    assert client.get(f"/files/{sid}/secret.txt").status_code == 404
    assert client.get(f"/files/{sid}/history.json").status_code == 404
    assert client.get(f"/files/{sid}/history/step_0001.png").status_code == 404
    assert client.get(f"/files/{sid}/%2e%2e%2f{sid2}%2fsource.png").status_code == 404
    assert client.get(f"/files/{sid}/..%2F..%2F{sid2}%2Fsource.png").status_code == 404
    assert client.get("/files/%2e%2e/source.png").status_code == 404
    assert client.get(f"/files/{sid}%2f..%2f{sid2}/source.png").status_code == 404
    assert client.get("/files/bad!sid/source.png").status_code == 404
    assert client.get("/files/lost_session/source.png").status_code == 404
    # Неизвестный маршрут API — JSON-404.
    nf = client.get("/api/v1/nope")
    assert nf.status_code == 404 and nf.json()["detail"]
    nf2 = client.post("/api/v1/s/nope/clean-reset")
    assert nf2.status_code == 404 and isinstance(nf2.json()["detail"], str)
    s = services.store.get(sid)
    assert s.owner == "local"


def test_upload_rejects_bad_files_with_422(client: TestClient, settings: Settings) -> None:
    cases: list[tuple[str, bytes, str]] = [
        ("a.txt", b"just text", "text/plain"),
        ("empty.png", b"", "image/png"),
        ("a.gif", make_image_bytes(16, 16, fmt="GIF"), "image/gif"),
        ("a.bmp", make_image_bytes(16, 16, fmt="BMP"), "image/bmp"),
        ("broken.png", b"\x89PNG\r\n\x1a\nbroken", "image/png"),
    ]
    for name, raw, ctype in cases:
        r = client.post("/api/v1/s", files={"file": (name, raw, ctype)})
        assert r.status_code == 422, (name, r.status_code, r.text)
        assert isinstance(r.json()["detail"], str) and r.json()["detail"]

    # Слишком много пикселей — отклоняется до декодирования.
    huge = make_image_bytes(2100, 2000)
    r = client.post("/api/v1/s", files={"file": ("huge.png", huge, "image/png")})
    assert r.status_code == 422
    assert "Слишком большое" in r.json()["detail"]

    # Неудачные загрузки не оставляют «мусорных» сессий на диске.
    assert list(settings.STUDIO_TEMP.iterdir()) == []


def test_upload_accepts_uppercase_and_mpo_camera_files(client: TestClient) -> None:
    """Реальная база фото: имена .JPG и MPO-контейнеры камер должны загружаться."""
    mp = Image.new("RGB", (48, 32), (30, 120, 200))
    buf = io.BytesIO()
    mp.save(
        buf,
        format="MPO",
        save_all=True,
        append_images=[Image.new("RGB", (48, 32), (10, 20, 30))],
    )
    r = client.post("/api/v1/s", files={"file": ("СТАРЫЙ_КАДР.JPG", buf.getvalue(), "image/jpeg")})
    assert r.status_code == 200, r.text
    j = r.json()
    assert (j["width"], j["height"]) == (48, 32)
    assert "/source.png" in j["url"]


def test_upload_size_limits(client: TestClient, settings: Settings) -> None:
    # Чуть больше лимита: потоковое чтение в _read_upload → 413.
    raw = b"x" * (2 * 1024 * 1024 + 10)
    r = client.post("/api/v1/s", files={"file": ("big.png", raw, "image/png")})
    assert r.status_code == 413
    assert "Файл больше 2 МБ" in r.json()["detail"]

    # Существенно больше лимита: middleware отклоняет по Content-Length.
    raw2 = b"x" * (3 * 1024 * 1024 + 1024)
    r2 = client.post("/api/v1/s", files={"file": ("bigger.png", raw2, "image/png")})
    assert r2.status_code == 413
    assert r2.json()["detail"] == "Файл больше 2 МБ"
    assert list(settings.STUDIO_TEMP.iterdir()) == []


def test_repl_upload_validation(client: TestClient, settings: Settings) -> None:
    sid = create_session(client)["sid"]
    r = client.post(f"/api/v1/s/{sid}/repl", files={"file": ("bad.txt", b"no", "text/plain")})
    assert r.status_code == 422
    assert client.get(f"/files/{sid}/replacement.png").status_code == 404

    j = upload_repl(client, sid)
    assert j["width"] == 80 and j["height"] == 60
    assert j["url"].startswith(f"/files/{sid}/replacement.png")
    assert client.get(j["url"]).status_code == 200

    # Сессия не найдена → 404.
    r2 = client.post(
        "/api/v1/s/nope/repl",
        files={"file": ("r.png", make_image_bytes(8, 8), "image/png")},
    )
    assert r2.status_code == 404


# --------------------------------------------------------------------------- #
# Compose preview
# --------------------------------------------------------------------------- #
def test_compose_preview_and_validation(app_client: tuple[TestClient, Any]) -> None:
    client, services = app_client
    sid = create_session(client)["sid"]

    # Без replacement — 409.
    r = client.post(f"/api/v1/s/{sid}/compose", json={"quad": FULL_QUAD})
    assert r.status_code == 409

    upload_repl(client, sid)
    r = client.post(
        f"/api/v1/s/{sid}/compose",
        json={"quad": FULL_QUAD, "params": dict(pipeline.DEFAULT_PARAMS)},
    )
    assert r.status_code == 200, r.text
    j = r.json()
    assert j["url"].startswith(f"/files/{sid}/preview.jpg")
    assert isinstance(j["ms"], int) and j["ms"] >= 0
    prev = client.get(j["url"])
    assert prev.status_code == 200
    assert prev.headers["content-type"] == "image/jpeg"
    assert decode_image(prev.content).shape[:2] == (120, 160)

    s = services.store.get(sid)
    assert s.quad == FULL_QUAD
    assert s.params == pipeline.DEFAULT_PARAMS

    # Некорректные данные → 422, не 500.
    bad_bodies: list[Any] = [
        {"quad": [[0, 0], [1, 0], [1, 1]]},
        {"quad": [[0, 0], [1, 1], [1, 0], [0, 1]]},
        {"quad": FULL_QUAD, "params": {"opacity": 150}},
        {"quad": FULL_QUAD, "params": {"feather": -1}},
        {"quad": FULL_QUAD, "params": {"blur": "abc"}},
        {"quad": "nope"},
        [],
        "string",
    ]
    for body in bad_bodies:
        resp = client.post(f"/api/v1/s/{sid}/compose", json=body)
        assert resp.status_code == 422, (body, resp.status_code, resp.text)
        assert isinstance(resp.json()["detail"], str)

    raw_bad = client.post(
        f"/api/v1/s/{sid}/compose",
        content=b"{not json",
        headers={"Content-Type": "application/json"},
    )
    assert raw_bad.status_code == 422
    assert "JSON" in raw_bad.json()["detail"]

    raw_nan = client.post(
        f"/api/v1/s/{sid}/compose",
        content=b'{"quad": [[NaN, 0], [1, 0], [1, 1], [0, 1]]}',
        headers={"Content-Type": "application/json"},
    )
    assert raw_nan.status_code == 422

    # Неизвестный sid и удалённый legacy-эндпоинт.
    assert client.post("/api/v1/s/unknown/compose", json={"quad": FULL_QUAD}).status_code == 404
    assert client.post(f"/api/v1/s/{sid}/clean-reset").status_code == 404
    assert client.post(f"/api/v1/s/{sid}/clean-undo").status_code == 404


# --------------------------------------------------------------------------- #
# Экспорт = спецификация (stateless)
# --------------------------------------------------------------------------- #
def test_export_uses_body_spec_not_saved_quad(
    app_client: tuple[TestClient, Any],
) -> None:
    client, services = app_client
    sid = create_session(client)["sid"]
    upload_repl(client, sid)

    # Сохраняем в сессии «маленький» quad как последний compose.
    r = client.post(f"/api/v1/s/{sid}/compose", json={"quad": SMALL_QUAD, "params": ZERO_PARAMS})
    assert r.status_code == 200
    assert services.store.get(sid).quad == SMALL_QUAD

    # Экспорт с полным quad из тела: результат обязан использовать его,
    # а не сохранённый SMALL_QUAD.
    exp = client.post(
        f"/api/v1/s/{sid}/export",
        json={"quad": FULL_QUAD, "params": ZERO_PARAMS, "fmt": "png", "base": "current"},
    )
    assert exp.status_code == 200, exp.text
    assert exp.headers["content-type"] == "image/png"
    assert int(exp.headers["x-render-ms"]) >= 0
    assert 'filename="shield_' in exp.headers["content-disposition"]
    arr = decode_image(exp.content)
    assert arr.shape[:2] == (120, 160)
    center = arr[60, 80]
    assert center[2] > 235 and center[0] < 20 and center[1] < 20  # красный repl
    corner = arr[5, 5]
    assert corner[2] > 235 and corner[0] < 20  # полный quad закрывает и угол
    # Временный файл экспорта удалён после отдачи.
    assert list((_session_dir(services, sid) / "exports").glob("*")) == []

    # JPEG + другие params из тела: opacity=0 → виден исходник (синий).
    exp2 = client.post(
        f"/api/v1/s/{sid}/export",
        json={
            "quad": FULL_QUAD,
            "params": {**ZERO_PARAMS, "opacity": 0},
            "fmt": "jpeg",
            "base": "source",
        },
    )
    assert exp2.status_code == 200
    assert exp2.headers["content-type"] == "image/jpeg"
    assert ".jpg" in exp2.headers["content-disposition"]
    arr2 = decode_image(exp2.content)
    c2 = arr2[60, 80]
    assert c2[0] > 230 and c2[2] < 30  # синий исходник

    # Ошибки ввода.
    assert (
        client.post(
            f"/api/v1/s/{sid}/export",
            json={"quad": FULL_QUAD, "fmt": "gif"},
        ).status_code
        == 422
    )
    assert (
        client.post(
            f"/api/v1/s/{sid}/export",
            json={"quad": [[0, 0], [1, 0], [1, 1]]},
        ).status_code
        == 422
    )
    # cleaned ещё не создавался.
    r_clean = client.post(
        f"/api/v1/s/{sid}/export",
        json={"quad": FULL_QUAD, "params": ZERO_PARAMS, "base": "cleaned"},
    )
    assert r_clean.status_code == 409
    assert client.get(f"/api/v1/s/{sid}/export-cleaned").status_code == 409

    # Нет replacement → 409.
    sid_new = create_session(client)["sid"]
    r_norepl = client.post(
        f"/api/v1/s/{sid_new}/export",
        json={"quad": FULL_QUAD, "params": ZERO_PARAMS},
    )
    assert r_norepl.status_code == 409


def test_export_base_cleaned_and_export_cleaned_download(
    app_client: tuple[TestClient, Any],
) -> None:
    client, services = app_client
    # Синий фон с чёрным объектом в правом нижнем углу (вне малого quad).
    base = Image.new("RGB", (160, 120), SOURCE_COLOR)
    for x in range(70, 100):
        for y in range(60, 90):
            base.putpixel((x, y), (0, 0, 0))
    buf = io.BytesIO()
    base.save(buf, "PNG")
    sid = create_session(client, buf.getvalue())["sid"]
    upload_repl(client, sid)

    mask = make_mask_data_url(160, 120, [(65, 55, 105, 95)])
    r = client.post(
        f"/api/v1/s/{sid}/inpaint", json={"mask": mask, "engine": "opencv", "dilate": 2}
    )
    assert r.status_code == 200, r.text

    # Экспорт малого quad с base=source: в углу (80,75) чёрный объект.
    exp_src = client.post(
        f"/api/v1/s/{sid}/export",
        json={"quad": SMALL_QUAD, "params": ZERO_PARAMS, "base": "source"},
    )
    assert exp_src.status_code == 200
    arr_src = decode_image(exp_src.content)
    assert arr_src[75, 80].max() < 30
    assert arr_src[15, 15][2] > 235  # внутри quad — красный repl

    # base=cleaned: объект затёрт (фон синий), а внутри quad — красный repl.
    exp_cln = client.post(
        f"/api/v1/s/{sid}/export",
        json={"quad": SMALL_QUAD, "params": ZERO_PARAMS, "base": "cleaned"},
    )
    assert exp_cln.status_code == 200
    arr_cln = decode_image(exp_cln.content)
    assert arr_cln[75, 80][0] > 200  # синий BGR: канал B
    assert arr_cln[75, 80][2] < 30
    assert arr_cln[15, 15][2] > 235  # внутри quad (5%..25%) — красный repl

    # base=current совпадает с cleaned, пока очистка активна.
    exp_cur = client.post(
        f"/api/v1/s/{sid}/export",
        json={"quad": SMALL_QUAD, "params": ZERO_PARAMS, "base": "current"},
    )
    assert exp_cur.status_code == 200
    assert np.array_equal(decode_image(exp_cur.content), arr_cln)

    dl = client.get(f"/api/v1/s/{sid}/export-cleaned")
    assert dl.status_code == 200
    assert dl.headers["content-type"] == "image/png"
    assert f"cleaned_{sid}.png" in dl.headers["content-disposition"]
    assert decode_image(dl.content).shape[:2] == (120, 160)

    # После undo очистки cleaned.png исчезает → base=cleaned снова 409.
    assert client.post(f"/api/v1/s/{sid}/undo-clean").status_code == 200
    r2 = client.post(
        f"/api/v1/s/{sid}/export",
        json={"quad": FULL_QUAD, "params": ZERO_PARAMS, "base": "cleaned"},
    )
    assert r2.status_code == 409
    assert client.get(f"/api/v1/s/{sid}/export-cleaned").status_code == 409
    # base=current откатывается к исходнику.
    exp_cur2 = client.post(
        f"/api/v1/s/{sid}/export",
        json={"quad": SMALL_QUAD, "params": ZERO_PARAMS, "base": "current"},
    )
    assert exp_cur2.status_code == 200
    assert decode_image(exp_cur2.content)[75, 80].max() < 30


# --------------------------------------------------------------------------- #
# Очистка: inpaint, история, undo/redo
# --------------------------------------------------------------------------- #
def _source_with_object() -> bytes:
    img = Image.new("RGB", (120, 90), (245, 245, 245))
    for x in range(30, 70):
        for y in range(30, 55):
            img.putpixel((x, y), (5, 5, 5))
    buf = io.BytesIO()
    img.save(buf, "PNG")
    return buf.getvalue()


def test_inpaint_history_undo_redo(app_client: tuple[TestClient, Any]) -> None:
    client, services = app_client
    sid = create_session(client, _source_with_object())["sid"]
    mask = make_mask_data_url(120, 90, [(25, 25, 75, 60)])
    src_arr = decode_image(client.get(f"/files/{sid}/source.png").content)

    r = client.post(
        f"/api/v1/s/{sid}/inpaint", json={"mask": mask, "engine": "opencv", "dilate": 4}
    )
    assert r.status_code == 200, r.text
    j = r.json()
    assert j["engine"] == "opencv" and j["note"] is None
    assert j["index"] == 1 and j["total"] == 1
    assert j["can_undo"] is True and j["can_redo"] is False
    assert isinstance(j["ms"], int)
    cleaned = decode_image(client.get(j["url"]).content)
    assert cleaned[40, 50].mean() > 150  # объект на месте маски затёрт
    assert np.array_equal(cleaned[5, 5], src_arr[5, 5])  # вне маски не изменилось

    # Второй инпейнт (другая область) → шаг 2.
    mask2 = make_mask_data_url(120, 90, [(0, 0, 15, 15)])
    r2 = client.post(
        f"/api/v1/s/{sid}/inpaint", json={"mask": mask2, "engine": "opencv", "dilate": 0}
    )
    assert r2.status_code == 200
    j2 = r2.json()
    assert j2["index"] == 2 and j2["total"] == 2

    hist = client.get(f"/api/v1/s/{sid}/history").json()
    assert hist["index"] == 2 and hist["total"] == 2
    assert len(hist["entries"]) == 2
    assert [e["active"] for e in hist["entries"]] == [True, True]

    # Undo → состояние после первого шага.
    u1 = client.post(f"/api/v1/s/{sid}/undo-clean")
    assert u1.status_code == 200
    u1j = u1.json()
    assert u1j["index"] == 1 and u1j["cleaned"] is True and u1j["can_redo"] is True
    cleaned1 = decode_image(client.get(u1j["url"]).content)
    assert cleaned1[5, 5].mean() > 150
    assert cleaned1[40, 50].mean() > 150

    # Redo → состояние после второго шага.
    rdo = client.post(f"/api/v1/s/{sid}/redo-clean")
    assert rdo.status_code == 200
    rdoj = rdo.json()
    assert rdoj["index"] == 2 and rdoj["cleaned"] is True and rdoj["can_redo"] is False
    assert client.get(rdoj["url"]).status_code == 200

    # Undo×2 → исходник, cleaned.png удалён.
    assert client.post(f"/api/v1/s/{sid}/undo-clean").json()["index"] == 1
    last = client.post(f"/api/v1/s/{sid}/undo-clean")
    assert last.status_code == 200
    lj = last.json()
    assert lj["index"] == 0 and lj["cleaned"] is False and lj["url"] is None
    assert lj["can_undo"] is False and lj["can_redo"] is True
    assert client.get(f"/files/{sid}/cleaned.png").status_code == 404

    # Undo на дне → 409; Redo возвращает очистку.
    assert client.post(f"/api/v1/s/{sid}/undo-clean").status_code == 409
    redo_all = client.post(f"/api/v1/s/{sid}/redo-clean")
    assert redo_all.status_code == 200 and redo_all.json()["index"] == 1
    assert client.post(f"/api/v1/s/{sid}/redo-clean").json()["index"] == 2
    assert client.post(f"/api/v1/s/{sid}/redo-clean").status_code == 409

    # Новый инпейнт после undo отбрасывает redo-ветку.
    client.post(f"/api/v1/s/{sid}/undo-clean")
    r3 = client.post(
        f"/api/v1/s/{sid}/inpaint", json={"mask": mask2, "engine": "opencv", "dilate": 0}
    )
    j3 = r3.json()
    assert j3["index"] == 2 and j3["total"] == 2 and j3["can_redo"] is False

    # Алиасы /api/s/...
    assert client.get(f"/api/s/{sid}/history").json()["index"] == 2
    assert client.post(f"/api/s/{sid}/undo-clean").json()["index"] == 1

    s = services.store.get(sid)
    assert (Path(s.dir) / "history.json").is_file()
    assert (Path(s.dir) / "history" / "step_0001.png").is_file()


def test_inpaint_mask_validation_and_engine_validation(client: TestClient) -> None:
    sid = create_session(client)["sid"]
    for body in (
        {"mask": "garbage", "engine": "opencv"},
        {"mask": "data:image/png;base64,AAAA", "engine": "opencv"},
        {"mask": make_mask_data_url(160, 120, []), "engine": "opencv"},  # пустая маска
        {"mask": make_mask_data_url(160, 120, [(1, 1, 5, 5)]), "engine": "nope"},
        {"mask": make_mask_data_url(160, 120, [(1, 1, 5, 5)]), "dilate": 100},
        {},
    ):
        r = client.post(f"/api/v1/s/{sid}/inpaint", json=body)
        assert r.status_code == 422, (body, r.status_code, r.text)
        assert isinstance(r.json()["detail"], str)
    assert client.get(f"/api/v1/s/{sid}/history").json()["total"] == 0


def test_inpaint_lama_fallback_and_history_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = make_settings(tmp_path, STUDIO_HISTORY_LIMIT=2)
    app = create_app(settings)
    with TestClient(app) as client:
        sid = create_session(client)["sid"]
        mask = make_mask_data_url(160, 120, [(10, 10, 30, 30)])

        monkeypatch.setattr(
            pipeline,
            "lama_status",
            lambda: {"installed": False, "weights": False, "ready": False},
        )
        r = client.post(f"/api/v1/s/{sid}/inpaint", json={"mask": mask, "engine": "lama"})
        assert r.status_code == 200
        j = r.json()
        assert j["engine"] == "opencv"
        assert "LaMa не установлена" in j["note"]

        monkeypatch.setattr(
            pipeline,
            "lama_status",
            lambda: {"installed": True, "weights": False, "ready": False},
        )
        r2 = client.post(f"/api/v1/s/{sid}/inpaint", json={"mask": mask, "engine": "lama"})
        assert "Веса LaMa не загружены" in r2.json()["note"]

        # Лимит истории 2: третий шаг вытесняет первый.
        r3 = client.post(f"/api/v1/s/{sid}/inpaint", json={"mask": mask, "engine": "opencv"})
        j3 = r3.json()
        assert j3["total"] == 2 and j3["index"] == 2
        s = app.state.services.store.get(sid)
        steps = sorted(p.name for p in (Path(s.dir) / "history").iterdir())
        assert steps == ["step_0002.png", "step_0003.png"]

        assert client.post(f"/api/v1/s/{sid}/undo-clean").json()["index"] == 1
        assert client.post(f"/api/v1/s/{sid}/undo-clean").json()["index"] == 0
        assert client.post(f"/api/v1/s/{sid}/undo-clean").status_code == 409


# --------------------------------------------------------------------------- #
# inpaint-prompt (ComfyUI): ошибки, успех, блокирующие вызовы
# --------------------------------------------------------------------------- #
def test_inpaint_prompt_comfy_errors_and_success(
    app_client: tuple[TestClient, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    client, services = app_client
    sid = create_session(client)["sid"]
    comfy = services.comfy
    alive_calls: list[bool] = []

    async def fake_alive(force: bool = False) -> bool:
        alive_calls.append(force)
        return False

    monkeypatch.setattr(comfy, "alive", fake_alive)
    body = {"prompt": "убери мусор", "steps": 8, "denoise": 0.8, "seed": 1}
    r = client.post(f"/api/v1/s/{sid}/inpaint-prompt", json=body)
    assert r.status_code == 503
    assert "ComfyUI" in r.json()["detail"]

    async def alive_yes(force: bool = False) -> bool:
        return True

    monkeypatch.setattr(comfy, "alive", alive_yes)

    async def gen_timeout(*a: Any, **kw: Any) -> bytes:
        raise TimeoutError("ComfyUI не завершил генерацию за 5 с")

    monkeypatch.setattr(comfy, "generate", gen_timeout)
    r_to = client.post(f"/api/v1/s/{sid}/inpaint-prompt", json=body)
    assert r_to.status_code == 504

    async def gen_boom(*a: Any, **kw: Any) -> bytes:
        raise RuntimeError("boom")

    monkeypatch.setattr(comfy, "generate", gen_boom)
    r_boom = client.post(f"/api/v1/s/{sid}/inpaint-prompt", json=body)
    assert r_boom.status_code == 502
    assert "ComfyUI: boom" in r_boom.json()["detail"]

    async def gen_bad_image(*a: Any, **kw: Any) -> bytes:
        return b"not an image"

    monkeypatch.setattr(comfy, "generate", gen_bad_image)
    r_bad = client.post(f"/api/v1/s/{sid}/inpaint-prompt", json=body)
    assert r_bad.status_code == 502
    assert "некорректное изображение" in r_bad.json()["detail"]

    captured: dict[str, Any] = {}
    green = make_image_bytes(160, 120, (0, 200, 0))

    async def gen_ok(
        base_png: bytes,
        mask_png: bytes | None,
        prompt: str,
        steps: int,
        denoise: float,
        seed: int,
        timeout: float | None = None,
    ) -> bytes:
        captured.update(
            base_png=base_png,
            mask_png=mask_png,
            prompt=prompt,
            steps=steps,
            denoise=denoise,
            seed=seed,
            timeout=timeout,
        )
        return green

    monkeypatch.setattr(comfy, "generate", gen_ok)
    mask = make_mask_data_url(160, 120, [(20, 20, 60, 60)])
    r_ok = client.post(
        f"/api/v1/s/{sid}/inpaint-prompt",
        json={**body, "mask": mask, "dilate": 2},
    )
    assert r_ok.status_code == 200, r_ok.text
    j = r_ok.json()
    assert j["engine"] == "comfyui" and j["index"] == 1 and j["total"] == 1
    assert j["width"] == 160 and j["height"] == 120
    assert captured["prompt"] == "убери мусор"
    assert captured["steps"] == 8 and captured["denoise"] == 0.8 and captured["seed"] == 1
    assert captured["timeout"] == 5.0
    assert captured["base_png"].startswith(b"\x89PNG")
    assert captured["mask_png"] is not None and captured["mask_png"].startswith(b"\x89PNG")
    cleaned = decode_image(client.get(j["url"]).content)
    assert cleaned[40, 40][1] > 180  # зелёный результат ComfyUI внутри маски
    # Гарантия: вне маски (с учётом dilate/растушёвки) остаётся исходник.
    src = decode_image(client.get(f"/files/{sid}/source.png").content)
    assert np.array_equal(cleaned[70:, 70:], src[70:, 70:])
    assert client.get(f"/files/{sid}/mask.png").status_code == 200
    entry = client.get(f"/api/v1/s/{sid}/history").json()["entries"][0]
    assert entry["engine"] == "comfyui"

    # Без маски: mask_png=None; пустая маска тоже трактуется как отсутствие.
    r_nomask = client.post(f"/api/v1/s/{sid}/inpaint-prompt", json=body)
    assert r_nomask.status_code == 200
    assert captured["mask_png"] is None
    empty_mask = make_mask_data_url(160, 120, [])
    r_empty = client.post(f"/api/v1/s/{sid}/inpaint-prompt", json={**body, "mask": empty_mask})
    assert r_empty.status_code == 200
    assert captured["mask_png"] is None

    # Валидация промта/параметров.
    for bad in (
        {"prompt": "   "},
        {"prompt": ""},
        {"prompt": "x", "steps": 2},
        {"prompt": "x", "denoise": 2.0},
        {"prompt": "x", "seed": -1},
        {"prompt": "x", "mask": "bad"},
    ):
        assert client.post(f"/api/v1/s/{sid}/inpaint-prompt", json=bad).status_code == 422


# --------------------------------------------------------------------------- #
# Лимит JSON-тела
# --------------------------------------------------------------------------- #
def test_json_body_limit(tmp_path: Path) -> None:
    settings = make_settings(tmp_path, STUDIO_MAX_JSON_MB=1)
    app = create_app(settings)
    with TestClient(app) as client:
        sid = create_session(client)["sid"]
        upload_repl(client, sid)
        payload = {
            "quad": FULL_QUAD,
            "params": ZERO_PARAMS,
            "padding": "a" * (1024 * 1024 + 100),
        }
        r = client.post(f"/api/v1/s/{sid}/compose", json=payload)
        assert r.status_code == 413
        assert r.json()["detail"] == "Слишком большой запрос"


# --------------------------------------------------------------------------- #
# Изоляция и параллельность нескольких клиентов/сессий
# --------------------------------------------------------------------------- #
def test_sessions_are_isolated(client: TestClient, settings: Settings) -> None:
    a = create_session(client, make_image_bytes(100, 80, (255, 0, 0)))["sid"]
    b = create_session(client, make_image_bytes(100, 80, (0, 255, 0)))["sid"]
    assert a != b
    upload_repl(client, a, make_image_bytes(40, 40, (255, 0, 0)))  # красный
    upload_repl(client, b, make_image_bytes(40, 40, (0, 255, 0)))  # зелёный

    ra = client.post(
        f"/api/v1/s/{a}/compose",
        json={"quad": FULL_QUAD, "params": {**ZERO_PARAMS, "opacity": 100}},
    )
    rb = client.post(
        f"/api/v1/s/{b}/compose",
        json={"quad": FULL_QUAD, "params": {**ZERO_PARAMS, "opacity": 100}},
    )
    assert ra.status_code == rb.status_code == 200
    pa = decode_image(client.get(ra.json()["url"]).content)
    pb = decode_image(client.get(rb.json()["url"]).content)
    assert pa[40, 50][2] > 235 and pb[40, 50][2] < 20  # у A красный, у B не красный
    assert pb[40, 50][1] > 235 and pa[40, 50][1] < 20  # у B зелёный/жёлтый

    # Очистка A не меняет историю/файлы B.
    mask = make_mask_data_url(100, 80, [(10, 10, 30, 30)])
    r = client.post(f"/api/v1/s/{a}/inpaint", json={"mask": mask, "engine": "opencv"})
    assert r.status_code == 200
    assert client.get(f"/api/v1/s/{a}/history").json()["total"] == 1
    assert client.get(f"/api/v1/s/{b}/history").json()["total"] == 0
    assert client.get(f"/files/{b}/cleaned.png").status_code == 404
    assert not (Path(settings.STUDIO_TEMP) / b / "history.json").exists()

    # Сброс A (undo до исходника) не трогает B.
    client.post(f"/api/v1/s/{a}/undo-clean")
    assert client.get(f"/files/{b}/source.png").status_code == 200
    assert client.get(f"/files/{b}/replacement.png").status_code == 200
    assert client.get(f"/files/{b}/preview.jpg").status_code == 200


def test_concurrent_inpaints_same_session_are_serialized(client: TestClient) -> None:
    img = Image.new("RGB", (100, 100), (245, 245, 245))
    for x in range(5, 25):
        for y in range(5, 25):
            img.putpixel((x, y), (10, 10, 10))
    for x in range(70, 90):
        for y in range(70, 90):
            img.putpixel((x, y), (10, 10, 10))
    buf = io.BytesIO()
    img.save(buf, "PNG")
    sid = create_session(client, buf.getvalue())["sid"]
    m1 = make_mask_data_url(100, 100, [(0, 0, 30, 30)])
    m2 = make_mask_data_url(100, 100, [(65, 65, 95, 95)])

    def hit(mask: str) -> int:
        r = client.post(f"/api/v1/s/{sid}/inpaint", json={"mask": mask, "engine": "opencv"})
        return r.status_code

    with ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(hit, m1)
        f2 = pool.submit(hit, m2)
        codes = [f1.result(timeout=30), f2.result(timeout=30)]
    assert codes == [200, 200]

    hist = client.get(f"/api/v1/s/{sid}/history").json()
    assert hist["index"] == 2 and hist["total"] == 2
    s = client.app.state.services.store.get(sid)
    step_files = sorted(p.name for p in (Path(s.dir) / "history").iterdir())
    assert step_files == ["step_0001.png", "step_0002.png"]
    # Обе области затёрты: ни одна операция не потерялась.
    cleaned = decode_image(client.get(f"/files/{sid}/cleaned.png").content)
    assert cleaned[15, 15].mean() > 150
    assert cleaned[80, 80].mean() > 150


def test_concurrent_exports_different_sessions_isolated(client: TestClient) -> None:
    sessions: list[tuple[str, tuple[int, int, int]]] = []
    for color in ((255, 0, 0), (0, 255, 0), (0, 0, 255)):
        sid = create_session(client)["sid"]
        upload_repl(client, sid, make_image_bytes(40, 40, color))
        sessions.append((sid, color))

    def export(item: tuple[str, tuple[int, int, int]]) -> tuple[int, int, int]:
        sid, color = item
        r = client.post(
            f"/api/v1/s/{sid}/export",
            json={"quad": FULL_QUAD, "params": ZERO_PARAMS, "fmt": "png"},
        )
        px = decode_image(r.content)[20, 20]
        return r.status_code, int(px[0]), int(px[2])

    with ThreadPoolExecutor(max_workers=3) as pool:
        results = list(pool.map(export, sessions))
    assert len(results) == 3
    for (_sid, (r, _g, b)), (code, bgr_b, bgr_r) in zip(sessions, results, strict=True):
        assert code == 200
        # Возвращаем BGR-каналы к RGB-цвету replacement.
        assert abs(bgr_r - r) < 25 and abs(bgr_b - b) < 25
    for sid, _ in sessions:
        s = client.app.state.services.store.get(sid)
        assert list((Path(s.dir) / "exports").glob("*")) == []


def test_inflight_request_does_not_touch_new_session(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    app = create_app(settings)
    with TestClient(app) as client_a, TestClient(app) as client_b:
        sid_a = create_session(client_a)["sid"]
        comfy = app.state.services.comfy

        async def alive_yes(force: bool = False) -> bool:
            return True

        started = threading.Event()
        release = threading.Event()
        green = make_image_bytes(160, 120, (0, 200, 0))

        async def slow_generate(*args: Any, **kwargs: Any) -> bytes:
            started.set()
            # Ждём, пока «пользователь» создаст новую сессию и начнёт работу в ней.
            while not release.is_set():
                await asyncio.sleep(0.01)
            return green

        comfy.alive = alive_yes  # type: ignore[method-assign]
        comfy.generate = slow_generate  # type: ignore[method-assign]

        result: dict[str, Any] = {}

        def run_old() -> None:
            r = client_a.post(
                f"/api/v1/s/{sid_a}/inpaint-prompt",
                json={"prompt": "убери объект", "steps": 4},
            )
            result["status"] = r.status_code
            result["json"] = r.json()

        th = threading.Thread(target=run_old)
        th.start()
        assert started.wait(timeout=10)

        # Пока старый запрос в полёте, начинаем новую сессию B и работаем в ней.
        sid_b = create_session(client_b, make_image_bytes(160, 120, SOURCE_COLOR))["sid"]
        assert sid_b != sid_a
        upload_repl(client_b, sid_b)
        rb = client_b.post(
            f"/api/v1/s/{sid_b}/compose",
            json={"quad": FULL_QUAD, "params": ZERO_PARAMS},
        )
        assert rb.status_code == 200
        assert client_b.get(f"/api/v1/s/{sid_b}/history").json()["total"] == 0
        assert not (Path(settings.STUDIO_TEMP) / sid_b / "cleaned.png").exists()

        release.set()
        th.join(timeout=20)
        assert not th.is_alive()
        assert result["status"] == 200
        assert result["json"]["index"] == 1 and result["json"]["engine"] == "comfyui"

        # Старый запрос изменил только сессию A; B осталась нетронутой.
        assert client_a.get(f"/api/v1/s/{sid_a}/history").json()["total"] == 1
        assert client_b.get(f"/api/v1/s/{sid_b}/history").json()["total"] == 0
        assert not (Path(settings.STUDIO_TEMP) / sid_b / "history").exists()
        preview_b = decode_image(client_b.get(rb.json()["url"]).content)
        assert preview_b[60, 80][2] > 200  # в B всё ещё красный repl


# --------------------------------------------------------------------------- #
# Настройки / SessionStore
# --------------------------------------------------------------------------- #
def test_settings_and_session_store(tmp_path: Path) -> None:
    settings = make_settings(tmp_path, STUDIO_DEFAULT_OWNER="tester")
    assert settings.max_upload_bytes == 2 * 1024 * 1024
    assert settings.max_json_bytes == 8 * 1024 * 1024
    app = create_app(settings)
    store = app.state.services.store
    s1 = store.create()
    s2 = store.create()
    assert s1.sid != s2.sid and s1.dir.is_dir() and s2.dir.is_dir()
    assert s1.owner == "tester"
    assert len(store) == 2 and {s.sid for s in store.all()} == {s1.sid, s2.sid}

    for bad in ("", "../etc", "a/b", "a b", "x" * 100):
        with pytest.raises(Exception) as ei:
            store.get(bad)
        assert getattr(ei.value, "status_code", None) == 404

    store.discard(s1.sid)
    assert not s1.dir.exists()
    assert len(store) == 1

    # Повторный discard не падает.
    store.discard("missing")


def test_timing_smoke_compose_speed(client: TestClient) -> None:
    """Быстрый smoke: preview и экспорт укладываются в разумные миллисекунды."""
    sid = create_session(client, make_image_bytes(800, 600, (30, 60, 90), noise=True))["sid"]
    upload_repl(client, sid, make_image_bytes(400, 300, (200, 160, 120), noise=True))
    t0 = time.perf_counter()
    r = client.post(f"/api/v1/s/{sid}/compose", json={"quad": FULL_QUAD})
    assert r.status_code == 200
    assert time.perf_counter() - t0 < 5.0
    t1 = time.perf_counter()
    e = client.post(
        f"/api/v1/s/{sid}/export",
        json={"quad": FULL_QUAD, "params": ZERO_PARAMS, "fmt": "jpeg"},
    )
    assert e.status_code == 200
    assert time.perf_counter() - t1 < 10.0
