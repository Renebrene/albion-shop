"""SQLite-хранилище метаданных сессий и задач.

Один файл базы (по умолчанию `STUDIO_TEMP/studio.db`) переживает рестарт
процесса: сессии, их последние `quad/params`, история очистки остаётся в
каталогах сессий, а задачи (jobs) с прогрессом/ошибками — в таблице `jobs`.

Подключение одно на процесс (`check_same_thread=False`) и защищено
`RLock`: запросы короткие, а WAL-режим позволяет читателям не ждать
писателя. Схема версионируется через `PRAGMA user_version`.
"""

from __future__ import annotations

import json
import logging
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)

SCHEMA_VERSION = 2

_SCHEMA = """
CREATE TABLE IF NOT EXISTS sessions (
    sid        TEXT PRIMARY KEY,
    owner_id   TEXT NOT NULL,
    title      TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    quad       TEXT,
    params     TEXT,
    presets    TEXT,
    pinned     INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_sessions_owner ON sessions(owner_id, updated_at);

CREATE TABLE IF NOT EXISTS jobs (
    id          TEXT PRIMARY KEY,
    sid         TEXT NOT NULL,
    owner_id    TEXT NOT NULL,
    kind        TEXT NOT NULL,
    status      TEXT NOT NULL,
    progress    REAL NOT NULL DEFAULT 0,
    stage       TEXT NOT NULL DEFAULT '',
    error       TEXT,
    result      TEXT,
    created_at  REAL NOT NULL,
    started_at  REAL,
    finished_at REAL
);
CREATE INDEX IF NOT EXISTS idx_jobs_sid ON jobs(sid, created_at);
CREATE INDEX IF NOT EXISTS idx_jobs_status ON jobs(status);
"""

JOB_STATUSES = ("queued", "running", "done", "error", "cancelled")
ACTIVE_JOB_STATUSES = ("queued", "running")


class Storage:
    """Потокобезопасный фасад над SQLite (сессии и задачи)."""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._db = sqlite3.connect(str(self.path), check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        with self._lock:
            self._db.execute("PRAGMA journal_mode=WAL")
            self._db.execute("PRAGMA synchronous=NORMAL")
            self._db.execute("PRAGMA busy_timeout=5000")
            self._db.executescript(_SCHEMA)
            version = int(self._db.execute("PRAGMA user_version").fetchone()[0])
            if version < SCHEMA_VERSION:
                # Миграции версий добавляются пошагово (v1 → v2: пресеты сессии).
                cols = {
                    str(r["name"])
                    for r in self._db.execute("PRAGMA table_info(sessions)").fetchall()
                }
                if "presets" not in cols:
                    self._db.execute("ALTER TABLE sessions ADD COLUMN presets TEXT")
                self._db.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
            self._db.commit()

    # ------------------------------------------------------------------ #
    # Общее
    # ------------------------------------------------------------------ #
    def close(self) -> None:
        with self._lock:
            self._db.close()

    def ping(self) -> bool:
        try:
            with self._lock:
                self._db.execute("SELECT 1").fetchone()
            return True
        except sqlite3.Error:
            return False

    def _exec(self, sql: str, args: tuple[Any, ...]) -> sqlite3.Cursor:
        with self._lock:
            cur = self._db.execute(sql, args)
            self._db.commit()
            return cur

    # ------------------------------------------------------------------ #
    # Сессии
    # ------------------------------------------------------------------ #
    def save_session(
        self,
        sid: str,
        owner: str,
        *,
        created_at: float,
        updated_at: float,
        title: str = "",
        quad: list[list[float]] | None = None,
        params: dict[str, Any] | None = None,
        presets: dict[str, dict[str, Any]] | None = None,
    ) -> None:
        self._exec(
            """
            INSERT INTO sessions (sid, owner_id, title, created_at, updated_at,
                                  quad, params, presets)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(sid) DO UPDATE SET
                updated_at = excluded.updated_at,
                title = excluded.title
            """,
            (
                sid,
                owner,
                title,
                float(created_at),
                float(updated_at),
                json.dumps(quad) if quad is not None else None,
                json.dumps(params) if params is not None else None,
                json.dumps(presets) if presets is not None else None,
            ),
        )

    def get_session(self, sid: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._db.execute("SELECT * FROM sessions WHERE sid = ?", (sid,)).fetchone()
        return _session_row(row) if row is not None else None

    def list_sessions(self, owner: str | None = None) -> list[dict[str, Any]]:
        with self._lock:
            if owner is None:
                rows = self._db.execute(
                    "SELECT * FROM sessions ORDER BY updated_at DESC"
                ).fetchall()
            else:
                rows = self._db.execute(
                    "SELECT * FROM sessions WHERE owner_id = ? ORDER BY updated_at DESC",
                    (owner,),
                ).fetchall()
        return [_session_row(r) for r in rows]

    def update_session(self, sid: str, **fields: Any) -> None:
        allowed = {"title", "quad", "params", "presets", "pinned", "updated_at", "owner_id"}
        sets, args = [], []
        for key, value in fields.items():
            if key not in allowed:
                raise ValueError(f"Нельзя обновить поле сессии: {key}")
            if key in ("quad", "params", "presets") and value is not None:
                value = json.dumps(value)
            elif key == "pinned":
                value = int(bool(value))
            sets.append(f"{key} = ?")
            args.append(value)
        if not sets:
            return
        args.append(sid)
        self._exec(f"UPDATE sessions SET {', '.join(sets)} WHERE sid = ?", tuple(args))

    def touch_session(self, sid: str, when: float | None = None) -> None:
        self.update_session(sid, updated_at=time.time() if when is None else when)

    def delete_session(self, sid: str) -> None:
        with self._lock:
            self._db.execute("DELETE FROM jobs WHERE sid = ?", (sid,))
        self._exec("DELETE FROM sessions WHERE sid = ?", (sid,))

    # ------------------------------------------------------------------ #
    # Задачи (jobs)
    # ------------------------------------------------------------------ #
    def create_job(
        self,
        job_id: str,
        sid: str,
        owner: str,
        kind: str,
        *,
        created_at: float | None = None,
    ) -> None:
        self._exec(
            "INSERT INTO jobs (id, sid, owner_id, kind, status, created_at) "
            "VALUES (?, ?, ?, ?, 'queued', ?)",
            (job_id, sid, owner, kind, time.time() if created_at is None else created_at),
        )

    def update_job(self, job_id: str, **fields: Any) -> None:
        allowed = {"status", "progress", "stage", "error", "result", "started_at", "finished_at"}
        sets, args = [], []
        for key, value in fields.items():
            if key not in allowed:
                raise ValueError(f"Нельзя обновить поле задачи: {key}")
            if key == "result" and value is not None and not isinstance(value, str):
                value = json.dumps(value)
            if key == "status" and value not in JOB_STATUSES:
                raise ValueError(f"Неизвестный статус задачи: {value}")
            sets.append(f"{key} = ?")
            args.append(value)
        if not sets:
            return
        args.append(job_id)
        self._exec(f"UPDATE jobs SET {', '.join(sets)} WHERE id = ?", tuple(args))

    def get_job(self, job_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._db.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
        return _job_row(row) if row is not None else None

    def list_jobs(self, sid: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
        with self._lock:
            if sid is None:
                rows = self._db.execute(
                    "SELECT * FROM jobs ORDER BY created_at DESC LIMIT ?", (limit,)
                ).fetchall()
            else:
                rows = self._db.execute(
                    "SELECT * FROM jobs WHERE sid = ? ORDER BY created_at DESC LIMIT ?",
                    (sid, limit),
                ).fetchall()
        return [_job_row(r) for r in rows]

    def active_jobs_for_session(self, sid: str) -> int:
        with self._lock:
            row = self._db.execute(
                "SELECT COUNT(*) FROM jobs WHERE sid = ? AND status IN ('queued', 'running')",
                (sid,),
            ).fetchone()
        return int(row[0])

    def job_counts(self) -> list[tuple[str, str, int]]:
        """Число задач по (kind, status) для метрик очереди."""
        with self._lock:
            rows = self._db.execute(
                "SELECT kind, status, COUNT(*) AS n FROM jobs GROUP BY kind, status ORDER BY kind, status"
            ).fetchall()
        return [(str(r["kind"]), str(r["status"]), int(r["n"])) for r in rows]

    def session_count(self) -> int:
        with self._lock:
            row = self._db.execute("SELECT COUNT(*) FROM sessions").fetchone()
        return int(row[0])

    def mark_interrupted_jobs(self) -> int:
        """После рестарта незавершённые задачи не могут продолжиться."""
        cur = self._exec(
            "UPDATE jobs SET status = 'error', error = ?, finished_at = ? "
            "WHERE status IN ('queued', 'running')",
            ("Задача прервана перезапуском сервера", time.time()),
        )
        return int(cur.rowcount or 0)


def _session_row(row: sqlite3.Row) -> dict[str, Any]:
    data = dict(row)
    data["quad"] = json.loads(data["quad"]) if data.get("quad") else None
    data["params"] = json.loads(data["params"]) if data.get("params") else None
    data["presets"] = json.loads(data["presets"]) if data.get("presets") else {}
    data["pinned"] = bool(data.get("pinned"))
    return data


def _job_row(row: sqlite3.Row) -> dict[str, Any]:
    data = dict(row)
    data["result"] = json.loads(data["result"]) if data.get("result") else None
    return data
