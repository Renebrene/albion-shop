"""Этап 2: персистентность, владельцы, задачи, TTL/квоты, наблюдаемость."""

from __future__ import annotations

import asyncio
import time
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from server.jobs import JobService
from server.main import create_app
from server.storage import Storage

from .conftest import make_image_bytes, make_mask_data_url, make_settings

ALICE = {"X-Owner": "alice"}
BOB = {"X-Owner": "bob"}


def _upload(client: TestClient, headers: dict[str, str] | None = None) -> dict[str, Any]:
    r = client.post(
        "/api/v1/s",
        files={"file": ("photo.png", make_image_bytes(), "image/png")},
        headers=headers or {},
    )
    assert r.status_code == 200, r.text
    return r.json()


def _wait_job(client: TestClient, job_id: str, headers: dict[str, str] | None = None) -> dict:
    deadline = time.time() + 10
    while time.time() < deadline:
        r = client.get(f"/api/v1/jobs/{job_id}", headers=headers or {})
        assert r.status_code == 200, r.text
        job = r.json()
        if job["status"] in ("done", "error", "cancelled"):
            return job
        time.sleep(0.02)
    raise AssertionError(f"Задача {job_id} не завершилась за 10 с")


# --------------------------------------------------------------------------- #
# 2.1-2.3: SQLite, восстановление после рестарта, владельцы
# --------------------------------------------------------------------------- #
def test_session_state_survives_restart(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    with TestClient(create_app(settings)) as c:
        sid = _upload(c)["sid"]
        r = c.post(
            f"/api/v1/s/{sid}/repl",
            files={"file": ("repl.png", make_image_bytes(color=(10, 200, 30)), "image/png")},
        )
        assert r.status_code == 200
        r = c.post(
            f"/api/v1/s/{sid}/compose",
            json={"quad": [[0.2, 0.2], [0.8, 0.2], [0.8, 0.8], [0.2, 0.8]], "params": {}},
        )
        assert r.status_code == 200, r.text
        quad = r  # сохраняем только факт успеха
        assert quad.status_code == 200

    # Новый процесс (новый Storage/SessionStore) с тем же каталогом и БД.
    with TestClient(create_app(make_settings(tmp_path))) as c2:
        r = c2.get(f"/api/v1/s/{sid}")
        assert r.status_code == 200, r.text
        state = r.json()
        assert state["sid"] == sid
        assert state["files"]["source.png"]
        assert state["files"]["replacement.png"]
        assert state["quad"] is not None
        assert state["params"]
        listed = c2.get("/api/v1/sessions").json()["sessions"]
        assert [s["sid"] for s in listed] == [sid]


def test_owner_isolation(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    with TestClient(create_app(settings)) as c:
        sid = _upload(c, ALICE)["sid"]
        # Владелец видит сессию, файл и историю.
        assert c.get(f"/api/v1/s/{sid}", headers=ALICE).status_code == 200
        assert c.get(f"/files/{sid}/source.png", headers=ALICE).status_code == 200
        assert c.get(f"/api/v1/s/{sid}/history", headers=ALICE).status_code == 200
        # Чужой не видит её ни по одному маршруту (404, без раскрытия).
        for path in (f"/api/v1/s/{sid}", f"/files/{sid}/source.png", f"/api/v1/s/{sid}/history"):
            r = c.get(path, headers=BOB)
            assert r.status_code == 404, (path, r.text)
        assert c.get("/api/v1/sessions", headers=BOB).json()["sessions"] == []
        assert len(c.get("/api/v1/sessions", headers=ALICE).json()["sessions"]) == 1


def test_pin_delete_and_ttl_cleanup(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    with TestClient(create_app(settings)) as c:
        svc = c.app.state.services
        keep = _upload(c)["sid"]
        drop = _upload(c)["sid"]
        assert c.post(f"/api/v1/s/{keep}/pin", json={"pinned": True}).json()["pinned"] is True
        old = time.time() - 20 * 86400
        for sid in (keep, drop):
            svc.storage.update_session(sid, updated_at=old)
            svc.store.get(sid).updated_at = old
        out = c.post("/api/v1/system/cleanup").json()
        assert drop in out["deleted"]
        assert keep not in out["deleted"]
        assert c.get(f"/api/v1/s/{drop}").status_code == 404
        assert c.get(f"/api/v1/s/{keep}").status_code == 200
        # Сняли закрепление и состарили → удаляется.
        c.post(f"/api/v1/s/{keep}/pin", json={"pinned": False})
        svc.storage.update_session(keep, updated_at=old)
        svc.store.get(keep).updated_at = old
        out = c.post("/api/v1/system/cleanup").json()
        assert keep in out["deleted"]
        assert c.get(f"/api/v1/s/{keep}").status_code == 404
        # Явное удаление.
        sid = _upload(c)["sid"]
        assert c.delete(f"/api/v1/s/{sid}").json()["deleted"] == sid
        assert c.get(f"/api/v1/s/{sid}").status_code == 404


def test_quota_blocks_upload_when_nothing_can_be_freed(tmp_path: Path) -> None:
    settings = make_settings(tmp_path, STUDIO_MAX_GB=0.000000001)  # 1 байт
    with TestClient(create_app(settings)) as c:
        svc = c.app.state.services
        sid = _upload(c)["sid"]
        s = svc.store.get(sid)
        with s.lock:  # сессия занята операцией → очистка её не тронет
            r = c.post(
                "/api/v1/s",
                files={"file": ("photo.png", make_image_bytes(), "image/png")},
            )
            assert r.status_code == 507, r.text
            assert "переполнено" in r.json()["detail"]
        # После освобождения квота освобождает старую сессию и загрузка проходит.
        r = c.post("/api/v1/s", files={"file": ("photo.png", make_image_bytes(), "image/png")})
        assert r.status_code == 200, r.text
        assert c.get(f"/api/v1/s/{sid}").status_code == 404


def test_storage_report(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    with TestClient(create_app(settings)) as c:
        _upload(c)
        usage = c.get("/api/v1/system/storage").json()
        assert usage["sessions"] == 1
        assert usage["total_bytes"] > 0
        assert usage["max_bytes"] == settings.max_storage_bytes
        assert usage["owner"] == "local"


# --------------------------------------------------------------------------- #
# 2.4-2.5: задачи с прогрессом, отменой, SSE
# --------------------------------------------------------------------------- #
def test_inpaint_job_lifecycle_and_sse(tmp_path: Path) -> None:
    with TestClient(create_app(make_settings(tmp_path))) as c:
        sid = _upload(c)["sid"]
        mask = make_mask_data_url(160, 120)
        r = c.post(f"/api/v1/s/{sid}/jobs/inpaint", json={"mask": mask, "engine": "opencv"})
        assert r.status_code == 202, r.text
        job = r.json()
        assert job["status"] == "queued"
        done = _wait_job(c, job["id"])
        assert done["status"] == "done", done
        assert done["progress"] == 100
        assert done["result"]["url"]
        assert (c.get(done["result"]["url"])).status_code == 200
        hist = c.get(f"/api/v1/s/{sid}/history").json()
        assert hist["index"] == 1
        # SSE отдаёт финальное состояние и закрывает поток.
        events = c.get(f"/api/v1/jobs/{job['id']}/events")
        assert events.status_code == 200
        assert "event: status" in events.text
        assert '"status": "done"' in events.text


def test_job_cancel_queued(tmp_path: Path) -> None:
    with TestClient(create_app(make_settings(tmp_path, STUDIO_INPAINT_CONCURRENCY=1))) as c:
        svc = c.app.state.services
        sid = _upload(c)["sid"]
        mask = make_mask_data_url(160, 120)
        s = svc.store.get(sid)
        with s.lock:  # первая задача займёт слот и будет ждать блокировку
            j1 = c.post(
                f"/api/v1/s/{sid}/jobs/inpaint", json={"mask": mask, "engine": "opencv"}
            ).json()
            time.sleep(0.05)
            j2 = c.post(
                f"/api/v1/s/{sid}/jobs/inpaint", json={"mask": mask, "engine": "opencv"}
            ).json()
            r = c.post(f"/api/v1/jobs/{j2['id']}/cancel")
            assert r.status_code == 200
            assert r.json()["status"] == "cancelled"
        done1 = _wait_job(c, j1["id"])
        assert done1["status"] == "done"
        # Отменённая задача не изменила историю.
        assert c.get(f"/api/v1/s/{sid}/history").json()["index"] == 1


def test_jobs_parallel_different_sessions(tmp_path: Path) -> None:
    with TestClient(create_app(make_settings(tmp_path))) as c:
        sid1 = _upload(c)["sid"]
        sid2 = _upload(c)["sid"]
        mask = make_mask_data_url(160, 120)
        j1 = c.post(f"/api/v1/s/{sid1}/jobs/inpaint", json={"mask": mask}).json()
        j2 = c.post(f"/api/v1/s/{sid2}/jobs/inpaint", json={"mask": mask}).json()
        assert _wait_job(c, j1["id"])["status"] == "done"
        assert _wait_job(c, j2["id"])["status"] == "done"
        assert c.get(f"/api/v1/s/{sid1}/history").json()["index"] == 1
        assert c.get(f"/api/v1/s/{sid2}/history").json()["index"] == 1


def test_job_owner_isolation_and_404(tmp_path: Path) -> None:
    with TestClient(create_app(make_settings(tmp_path))) as c:
        sid = _upload(c, ALICE)["sid"]
        mask = make_mask_data_url(160, 120)
        job = c.post(f"/api/v1/s/{sid}/jobs/inpaint", json={"mask": mask}, headers=ALICE).json()
        assert c.get(f"/api/v1/jobs/{job['id']}", headers=BOB).status_code == 404
        assert c.post(f"/api/v1/jobs/{job['id']}/cancel", headers=BOB).status_code == 404
        assert c.get("/api/v1/jobs/unknown", headers=ALICE).status_code == 404
        _wait_job(c, job["id"], ALICE)


def test_interrupted_jobs_marked_after_restart(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    with TestClient(create_app(settings)) as c:
        sid = _upload(c)["sid"]
        svc = c.app.state.services
        svc.storage.create_job("deadbeef", sid, "local", "inpaint")
    with TestClient(create_app(make_settings(tmp_path))) as c2:
        job = c2.get("/api/v1/jobs/deadbeef").json()
        assert job["status"] == "error"
        assert "прервана" in job["error"]


# --------------------------------------------------------------------------- #
# 2.7: наблюдаемость
# --------------------------------------------------------------------------- #
def test_gpu_slot_queues_jobs(tmp_path: Path) -> None:
    """LaMa и ComfyUI делят один GPU-слот: вторая задача ждёт и сообщает об этом."""

    async def scenario() -> None:
        settings = make_settings(tmp_path)
        storage = Storage(tmp_path / "jobs.db")
        jobs = JobService(storage, settings)
        gate = asyncio.Event()

        async def runner(ctx: Any) -> dict[str, Any]:
            await gate.wait()
            return {"ok": True}

        j1 = jobs.submit(sid="s1", owner="o", kind="inpaint", runner=runner, gpu=True)
        j2 = jobs.submit(sid="s2", owner="o", kind="prompt", runner=runner, gpu=True)
        await asyncio.sleep(0.05)
        second = storage.get_job(j2["id"])
        assert second is not None
        assert second["status"] == "queued"
        assert second["stage"] == "в очереди: ждёт GPU"
        gate.set()
        for _ in range(100):
            await asyncio.sleep(0.02)
            if storage.get_job(j2["id"])["status"] == "done":
                break
        assert storage.get_job(j1["id"])["status"] == "done"
        assert storage.get_job(j2["id"])["status"] == "done"
        await jobs.stop()
        storage.close()

    asyncio.run(scenario())


def test_job_queue_position_and_message(tmp_path: Path) -> None:
    with TestClient(create_app(make_settings(tmp_path, STUDIO_INPAINT_CONCURRENCY=1))) as c:
        svc = c.app.state.services
        sid = _upload(c)["sid"]
        mask = make_mask_data_url(160, 120)
        s = svc.store.get(sid)
        with s.lock:  # первая задача займёт слот и будет ждать блокировку
            j1 = c.post(f"/api/v1/s/{sid}/jobs/inpaint", json={"mask": mask}).json()
            time.sleep(0.1)
            j2 = c.post(f"/api/v1/s/{sid}/jobs/inpaint", json={"mask": mask}).json()
            time.sleep(0.1)
            st = c.get(f"/api/v1/jobs/{j2['id']}").json()
            assert st["status"] == "queued", st
            assert st["queue_position"] == 2, st
            assert "очеред" in st["stage"], st
        assert _wait_job(c, j1["id"])["status"] == "done"
        assert _wait_job(c, j2["id"])["status"] == "done"


def test_readyz_and_request_id(tmp_path: Path) -> None:
    with TestClient(create_app(make_settings(tmp_path))) as c:
        r = c.get("/readyz")
        assert r.status_code == 200
        assert r.json()["ready"] is True and r.json()["db"] is True
        r = c.get("/healthz", headers={"X-Request-ID": "test-rid"})
        assert r.headers["X-Request-ID"] == "test-rid"
        r = c.get("/healthz")
        assert r.headers["X-Request-ID"]
