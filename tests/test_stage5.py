"""Этап 5.3/5.4: бэкап/восстановление и Prometheus-метрики."""

from __future__ import annotations

import io
import subprocess
import sys
import tarfile
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from scripts import backup as backup_mod
from scripts.backup import BackupError, create_backup, list_backups, restore_backup
from server.main import create_app
from server.metrics import BUCKETS, Metrics

from .conftest import make_image_bytes, make_mask_data_url, make_settings

QUAD = [[0.1, 0.1], [0.9, 0.1], [0.9, 0.9], [0.1, 0.9]]


def _session_with_data(client: TestClient) -> str:
    r = client.post(
        "/api/v1/s",
        files={"file": ("photo.png", make_image_bytes(160, 120), "image/png")},
    )
    assert r.status_code == 200, r.text
    sid = r.json()["sid"]
    r = client.post(
        f"/api/v1/s/{sid}/repl",
        files={"file": ("repl.png", make_image_bytes(160, 120, color=(10, 200, 30)), "image/png")},
    )
    assert r.status_code == 200, r.text
    mask = make_mask_data_url(160, 120, [(30, 30, 70, 70)])
    r = client.post(
        f"/api/v1/s/{sid}/inpaint", json={"mask": mask, "engine": "opencv", "dilate": 2}
    )
    assert r.status_code == 200, r.text
    r = client.post(f"/api/v1/s/{sid}/compose", json={"quad": QUAD, "params": {"color": 30}})
    assert r.status_code == 200, r.text
    r = client.post(
        f"/api/v1/s/{sid}/presets", json={"name": "мой", "params": {"light": 70, "color": 15}}
    )
    assert r.status_code == 200, r.text
    assert client.post(f"/api/v1/s/{sid}/pin", json={"pinned": True}).status_code == 200
    return sid


# --------------------------------------------------------------------------- #
# 5.4: /metrics
# --------------------------------------------------------------------------- #
def test_metrics_exposes_http_storage_queue_and_resources(tmp_path: Path) -> None:
    with TestClient(create_app(make_settings(tmp_path))) as c:
        svc = c.app.state.services
        sid = c.post(
            "/api/v1/s",
            files={"file": ("photo.png", make_image_bytes(), "image/png")},
        ).json()["sid"]
        assert c.get("/api/v1/no-such-route").status_code == 404

        # Задача в очереди (создаём запись напрямую, не запуская исполнитель).
        jid = "job-queue-1"
        svc.storage.create_job(jid, sid, "local", "inpaint")
        svc.storage.update_job(jid, status="running", progress=10.0, stage="работа")
        assert c.get(f"/api/v1/jobs/{jid}").status_code == 200
        assert c.delete(f"/api/v1/s/{sid}/presets/nope").status_code == 404

        r = c.get("/metrics")
        assert r.status_code == 200, r.text
        assert r.headers["content-type"].startswith("text/plain")
        body = r.text
        assert "# TYPE studio_http_requests_total counter" in body
        assert 'studio_http_requests_total{method="POST",route="/api/v1/s",status="200"} 1' in body
        assert 'studio_http_errors_total{status="404"} 2' in body
        assert (
            'studio_http_requests_total{method="GET",route="/api/v1/jobs/{job_id}",status="200"} 1'
            in body
        )
        assert (
            'studio_http_requests_total{method="DELETE",'
            'route="/api/v1/s/{sid}/presets/{name}",status="404"} 1' in body
        )
        assert "studio_http_request_duration_seconds_bucket{" in body
        assert 'le="+Inf"' in body
        assert "studio_http_requests_in_flight 0" in body
        assert "studio_uptime_seconds " in body
        assert "python" not in body.lower()
        # Нет утечки сырых sid/job_id в метки.
        assert sid not in body
        assert jid not in body
        assert f"/api/v1/s/{sid}" not in body
        # Очередь и ресурсы.
        assert 'studio_jobs{kind="inpaint",status="running"} 1' in body
        assert 'studio_job_queue_depth{kind="inpaint"} 1' in body
        assert 'studio_job_queue_depth{kind="prompt"} 0' in body
        assert "studio_storage_bytes " in body
        assert "studio_storage_max_bytes " in body
        assert "studio_sessions 1" in body
        assert "process_resident_memory_bytes " in body
        assert "studio_disk_free_bytes " in body
        assert "studio_disk_total_bytes " in body
        assert "studio_lama_ready " in body
        assert "studio_gpu_available " in body
        # /metrics сам себя не учитывает (иначе шум и рекурсия счётчиков).
        assert 'route="/metrics"' not in body

        svc.storage.update_job(jid, status="done", progress=100.0, finished_at=time.time())
        body2 = c.get("/metrics").text
        assert 'studio_jobs{kind="inpaint",status="done"} 1' in body2
        assert 'studio_job_queue_depth{kind="inpaint"} 0' in body2


def test_metrics_unit_histogram_buckets_and_escape() -> None:
    m = Metrics()
    m.request_started()
    assert "studio_http_requests_in_flight 1" in m.render()
    m.request_finished("GET", '/x"y', 200, 0.02)
    m.request_finished("GET", '/x"y', 500, 100.0)
    out = m.render()
    assert 'route="/x\\"y"' in out
    # 0.02 попадает в le=0.025 и выше; 100 — только в +Inf.
    idx = BUCKETS.index(0.025)
    assert (
        'studio_http_request_duration_seconds_bucket{method="GET",route="/x\\"y",le="0.025"} 1'
        in out
    )
    assert (
        'studio_http_request_duration_seconds_bucket{method="GET",route="/x\\"y",le="+Inf"} 2'
        in out
    )
    assert idx > 0
    assert 'studio_http_request_duration_seconds_count{method="GET",route="/x\\"y"} 2' in out
    snap = m.snapshot()
    assert snap["in_flight"] == 0
    assert snap["errors"] == {"500": 1}


# --------------------------------------------------------------------------- #
# 5.3: бэкап и восстановление
# --------------------------------------------------------------------------- #
def test_backup_archive_and_online_restore_roundtrip(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    dest = tmp_path / "backups"
    with TestClient(create_app(settings)) as c:
        sid = _session_with_data(c)
        # Временные/экспортные файлы не должны попадать в архив.
        (settings.STUDIO_TEMP / sid / "exports").mkdir(exist_ok=True)
        (settings.STUDIO_TEMP / sid / "exports" / "export_x.png").write_bytes(b"tmp")
        (settings.STUDIO_TEMP / sid / ".hidden.tmp").write_bytes(b"tmp")
        res = create_backup(settings.STUDIO_TEMP, settings.db_path, dest, keep=5)
        assert Path(res["path"]).is_file()
        assert res["sessions"] == 1
        assert res["schema_version"] == 2
        assert res["files"] >= 5

    # Разбираем архив: manifest.json + studio.db + файлы сессии, без мусора.
    with tarfile.open(res["path"], "r:gz") as tar:
        names = tar.getnames()
        assert "manifest.json" in names and "studio.db" in names
        assert f"{sid}/source.png" in names
        assert f"{sid}/replacement.png" in names
        assert f"{sid}/cleaned.png" in names
        assert f"{sid}/preview.jpg" in names
        assert f"{sid}/history.json" in names
        assert not any("exports" in n or ".tmp" in n or n.endswith(("-wal", "-shm")) for n in names)
        assert tar.getmember("studio.db").size > 0
        manifest = backup_mod.json.loads(tar.extractfile("manifest.json").read())
        assert manifest["format"] == "studio-backup"
        assert manifest["version"] == 1
        assert manifest["db"]["schema_version"] == 2
        assert manifest["stats"]["sessions"] == 1
        by_path = {f["path"]: f for f in manifest["files"]}
        assert len(by_path["studio.db"]["sha256"]) == 64

    # Проверка без записи.
    ver = restore_backup(Path(res["path"]), verify_only=True)
    assert ver["verified"] is True
    assert ver["sessions"] == 1
    assert ver["schema_version"] == 2

    # Восстановление в новый каталог и запуск приложения на нём.
    restored = tmp_path / "restored-temp"
    out = restore_backup(Path(res["path"]), restored)
    assert out["restored"] is True and out["target"] == str(restored)
    assert (restored / "studio.db").is_file()
    assert not (restored / "studio.db-wal").exists()
    restored_settings = make_settings(
        tmp_path, STUDIO_TEMP=restored, STUDIO_DB=restored / "studio.db"
    )
    with TestClient(create_app(restored_settings)) as c2:
        r = c2.get(f"/api/v1/s/{sid}")
        assert r.status_code == 200, r.text
        state = r.json()
        assert state["sid"] == sid
        assert state["pinned"] is True
        assert state["quad"] == QUAD
        assert state["params"]["color"] == 30
        assert state["presets"]["мой"]["light"] == 70
        assert state["files"]["source.png"] and state["files"]["cleaned.png"]
        hist = state["history"]
        assert len(hist["entries"]) == 1
        assert c2.get(f"/files/{sid}/source.png").status_code == 200
        assert c2.get(f"/files/{sid}/cleaned.png").status_code == 200
        assert (restored / sid / "history" / "step_0001.png").is_file()
        # Новая сессия после восстановления тоже работает.
        r = c2.post(
            "/api/v1/s",
            files={"file": ("new.png", make_image_bytes(), "image/png")},
        )
        assert r.status_code == 200


def test_backup_retention_keeps_latest(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    dest = tmp_path / "backups"
    with TestClient(create_app(settings)) as c:
        _session_with_data(c)
        names = []
        for ts in (1_700_000_000, 1_700_086_400, 1_700_172_800, 1_700_259_200):
            res = create_backup(settings.STUDIO_TEMP, settings.db_path, dest, keep=2, now=ts)
            names.append(Path(res["path"]).name)
            listen = list_backups(dest)
            assert len(listen) <= 2
    left = [item["name"] for item in list_backups(dest)]
    assert left == names[-2:]
    assert not (dest / names[0]).exists()
    # keep=1 оставляет только последний.
    create_backup(settings.STUDIO_TEMP, settings.db_path, dest, keep=1, now=1_700_345_600)
    assert len(list_backups(dest)) == 1


def test_backup_restore_rejects_nonempty_target_and_force_rotates(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    dest = tmp_path / "backups"
    with TestClient(create_app(settings)) as c:
        sid = _session_with_data(c)
        res = create_backup(settings.STUDIO_TEMP, settings.db_path, dest)
    target = tmp_path / "target"
    target.mkdir()
    (target / "old.txt").write_text("old data", encoding="utf-8")
    with pytest.raises(BackupError, match="не пуст"):
        restore_backup(Path(res["path"]), target, now=1_800_000_000)
    # Цель не тронута.
    assert (target / "old.txt").read_text(encoding="utf-8") == "old data"
    out = restore_backup(Path(res["path"]), target, force=True, now=1_800_000_000)
    assert out["restored"] is True
    rotated = Path(out["rotated_to"])
    assert rotated.is_dir() and rotated.name.startswith("target.bak-")
    assert (rotated / "old.txt").read_text(encoding="utf-8") == "old data"
    assert (target / "studio.db").is_file()
    assert (target / sid / "source.png").is_file()


def _repack(
    archive: Path,
    out: Path,
    mutate: dict[str, bytes] | None = None,
    extra: list[tuple[str, bytes]] | None = None,
) -> None:
    mutate = mutate or {}
    with tarfile.open(archive, "r:gz") as src, tarfile.open(out, "w:gz") as dst:
        for m in src.getmembers():
            if m.name in mutate:
                data = mutate[m.name]
            else:
                f = src.extractfile(m)
                assert f is not None
                data = f.read()
            info = tarfile.TarInfo(m.name)
            info.size = len(data)
            dst.addfile(info, io.BytesIO(data))
        for name, data in extra or []:
            info = tarfile.TarInfo(name)
            info.size = len(data)
            dst.addfile(info, io.BytesIO(data))


def test_restore_detects_corruption_tampering_and_unsafe_paths(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    dest = tmp_path / "backups"
    with TestClient(create_app(settings)) as c:
        sid = _session_with_data(c)
        res = create_backup(settings.STUDIO_TEMP, settings.db_path, dest)
    archive = Path(res["path"])

    # 1. Не tar.gz / обрезанный файл.
    broken = tmp_path / "broken.tar.gz"
    broken.write_bytes(b"not an archive")
    with pytest.raises(BackupError):
        restore_backup(broken, verify_only=True)

    # 2. Подмена содержимого файла без обновления манифеста.
    tampered = tmp_path / "tampered.tar.gz"
    _repack(archive, tampered, mutate={f"{sid}/source.png": b"evil"})
    with pytest.raises(BackupError, match="Контрольная сумма|Размер"):
        restore_backup(tampered, verify_only=True)

    # 3. Лишний файл в архиве, которого нет в манифесте.
    extra = tmp_path / "extra.tar.gz"
    _repack(archive, extra, extra=[("evil.txt", b"x")])
    with pytest.raises(BackupError, match="не совпадает"):
        restore_backup(extra, verify_only=True)

    # 4. Path traversal и ссылки/каталоги запрещены.
    bad = tmp_path / "traversal.tar.gz"
    _repack(archive, bad, extra=[("../evil.txt", b"x")])
    with pytest.raises(BackupError):
        restore_backup(bad, verify_only=True)

    # 5. Повреждённая БД внутри архива (пересобираем манифест под битый DB).
    bad_db = tmp_path / "bad-db.tar.gz"
    with tarfile.open(archive, "r:gz") as src:
        content: dict[str, bytes] = {}
        for m in src.getmembers():
            f = src.extractfile(m)
            assert f is not None
            content[m.name] = f.read()
    content["studio.db"] = b"SQLite format 3\x00" + b"\x00" * 100
    manifest = backup_mod.json.loads(content["manifest.json"])
    for item in manifest["files"]:
        if item["path"] == "studio.db":
            item["size"] = len(content["studio.db"])
            item["sha256"] = backup_mod.hashlib.sha256(content["studio.db"]).hexdigest()
    content["manifest.json"] = backup_mod.json.dumps(manifest).encode()
    with tarfile.open(bad_db, "w:gz") as dst:
        for name, data in content.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            dst.addfile(info, io.BytesIO(data))
    with pytest.raises(BackupError):
        restore_backup(bad_db, verify_only=True)


def test_backup_and_restore_cli(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    dest = tmp_path / "cli-backups"
    py = sys.executable
    root = Path(__file__).resolve().parent.parent
    with TestClient(create_app(settings)) as c:
        sid = _session_with_data(c)
    r = subprocess.run(
        [
            py,
            str(root / "scripts" / "backup.py"),
            "--temp",
            str(settings.STUDIO_TEMP),
            "--db",
            str(settings.db_path),
            "--dest",
            str(dest),
            "--keep",
            "3",
        ],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert r.returncode == 0, r.stderr
    assert "Бэкап создан" in r.stdout
    archives = list(dest.glob("studio-backup-*.tar.gz"))
    assert len(archives) == 1
    r2 = subprocess.run(
        [py, str(root / "scripts" / "restore.py"), str(archives[0]), "--verify-only"],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert r2.returncode == 0, r2.stderr
    assert "Архив проверен" in r2.stdout
    target: Path = tmp_path / "cli-restore"
    r3 = subprocess.run(
        [
            py,
            str(root / "scripts" / "restore.py"),
            str(archives[0]),
            "--target",
            str(target),
        ],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert r3.returncode == 0, r3.stderr
    assert (target / "studio.db").is_file()
    assert (target / sid / "source.png").is_file()
    # Ошибка CLI → код 2 и понятное сообщение.
    r4 = subprocess.run(
        [py, str(root / "scripts" / "restore.py"), str(target), "--verify-only"],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert r4.returncode == 2
    assert "Ошибка" in r4.stderr


def test_metrics_and_backup_do_not_leak_into_gitignore(tmp_path: Path) -> None:
    """Дымовая проверка, что backups/ исключён из git (без запуска git)."""
    root = Path(__file__).resolve().parent.parent
    ignored = (root / ".gitignore").read_text(encoding="utf-8")
    assert "backups/" in ignored
    assert "temp/" in ignored
    assert (root / "deploy" / "albion-shop-backup.service").is_file()
    assert (root / "deploy" / "albion-shop-backup.timer").is_file()
    # Имена юнитов не должны пересекаться с чужим albion-backup.* (albion-files).
    timer = (root / "deploy" / "albion-shop-backup.timer").read_text(encoding="utf-8")
    assert "Unit=albion-shop-backup.service" in timer
    assert "albion-backup" not in timer.replace("albion-shop-backup", "")
    # И что backup.py не зависит от сторонних библиотек (только stdlib + server.config в CLI).
    src = (root / "scripts" / "backup.py").read_text(encoding="utf-8")
    assert "import sqlite3" in src and "tarfile" in src
