"""Сессии, их изоляция и владельцы.

Каждая сессия — отдельный каталог на диске и объект Session с собственной
блокировкой. Блокировка сериализует изменяющие операции одной сессии
(удаление объектов, композит, экспорт, история), но не мешает параллельной
работе с другими сессиями.

Метаданные сессий (владелец, последние quad/params, время активности,
закрепление) хранятся в SQLite (`server/storage.py`) и переживают рестарт
процесса; файлы изображений и история очистки остаются в каталоге сессии.
Владелец проверяется при каждом обращении к сессии: чужая сессия выглядит
как несуществующая (404), чтобы не раскрывать её наличие.

До появления аутентификации (этап 5) владелец приходит из
`STUDIO_DEFAULT_OWNER` или заголовка `X-Owner` (см. `owner_of` в main.py);
это разделение клиентов, а не граница безопасности.
"""

from __future__ import annotations

import logging
import re
import shutil
import threading
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from fastapi import HTTPException

from .storage import Storage

log = logging.getLogger(__name__)

SID_RE = re.compile(r"^[0-9A-Za-z_\-]{1,80}$")


@dataclass
class Session:
    sid: str
    owner: str
    dir: Path
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)
    quad: list[list[float]] | None = None
    params: dict[str, Any] = field(default_factory=dict)
    presets: dict[str, dict[str, Any]] = field(default_factory=dict)
    pinned: bool = False
    # Изменяющие операции одной сессии выполняются последовательно.
    lock: threading.RLock = field(default_factory=threading.RLock, repr=False)

    def base_path(self) -> Path:
        cleaned = self.dir / "cleaned.png"
        return cleaned if cleaned.is_file() else self.dir / "source.png"


class SessionStore:
    """Потокобезопасный реестр сессий с персистентными метаданными."""

    def __init__(
        self,
        root: Path,
        default_owner: str = "local",
        storage: Storage | None = None,
    ) -> None:
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.default_owner = default_owner
        self.storage = storage
        self._sessions: dict[str, Session] = {}
        self._lock = threading.RLock()
        self._load()

    # ------------------------------------------------------------------ #
    # Загрузка с диска и из БД
    # ------------------------------------------------------------------ #
    def _load(self) -> None:
        rows = {r["sid"]: r for r in self.storage.list_sessions()} if self.storage else {}
        for entry in sorted(self.root.iterdir()):
            if not entry.is_dir() or entry.name == "exports":
                continue
            sid = entry.name
            if not SID_RE.match(sid):
                continue
            row = rows.pop(sid, None)
            if row is None:
                # Каталог от версии без SQLite: усыновляем с владельцем по умолчанию.
                if not (entry / "source.png").is_file():
                    continue
                now = time.time()
                s = Session(sid=sid, owner=self.default_owner, dir=entry)
                s.created_at = s.updated_at = now
                if self.storage:
                    self.storage.save_session(sid, s.owner, created_at=now, updated_at=now)
                log.info("Усыновлён каталог сессии без метаданных: %s", sid)
            else:
                s = Session(
                    sid=sid,
                    owner=str(row["owner_id"]),
                    dir=entry,
                    created_at=float(row["created_at"]),
                    updated_at=float(row["updated_at"]),
                    quad=row.get("quad"),
                    params=row.get("params") or {},
                    presets=row.get("presets") or {},
                    pinned=bool(row.get("pinned")),
                )
            self._sessions[sid] = s
        # Записи БД без каталога (удалён вручную / старый TTL) больше не нужны.
        if self.storage:
            for sid in rows:
                log.warning("Каталог сессии %s отсутствует — удаляю запись из БД", sid)
                self.storage.delete_session(sid)

    # ------------------------------------------------------------------ #
    # Жизненный цикл
    # ------------------------------------------------------------------ #
    def create(self, owner: str | None = None) -> Session:
        for _ in range(8):
            sid = datetime.now().strftime("%Y-%m-%d_%H-%M-%S") + "_" + uuid.uuid4().hex[:8]
            d = self.root / sid
            try:
                d.mkdir(parents=False, exist_ok=False)
            except FileExistsError:
                continue
            now = time.time()
            s = Session(sid=sid, owner=owner or self.default_owner, dir=d)
            s.created_at = s.updated_at = now
            if self.storage:
                self.storage.save_session(sid, s.owner, created_at=now, updated_at=now)
            with self._lock:
                self._sessions[sid] = s
            return s
        raise RuntimeError("Не удалось выделить каталог сессии")

    def get(self, sid: str, owner: str | None = None) -> Session:
        if not SID_RE.match(sid or ""):
            raise HTTPException(404, "Сессия не найдена — загрузите фото заново")
        with self._lock:
            s = self._sessions.get(sid)
        if s is None:
            raise HTTPException(404, "Сессия не найдена — загрузите фото заново")
        if owner is not None and s.owner != owner:
            # Не раскрываем существование чужой сессии.
            raise HTTPException(404, "Сессия не найдена — загрузите фото заново")
        return s

    def discard(self, sid: str) -> None:
        """Убирает неудачно созданную сессию (и её каталог)."""
        with self._lock:
            s = self._sessions.pop(sid, None)
        if s is not None:
            if self.storage:
                self.storage.delete_session(sid)
            shutil.rmtree(s.dir, ignore_errors=True)

    def delete(self, sid: str, owner: str | None = None) -> None:
        s = self.get(sid, owner)
        with self._lock:
            self._sessions.pop(sid, None)
        if self.storage:
            self.storage.delete_session(sid)
        shutil.rmtree(s.dir, ignore_errors=True)

    def all(self) -> list[Session]:
        with self._lock:
            return list(self._sessions.values())

    def list(self, owner: str | None = None) -> list[Session]:
        with self._lock:
            items = list(self._sessions.values())
        if owner is not None:
            items = [s for s in items if s.owner == owner]
        return sorted(items, key=lambda s: s.updated_at, reverse=True)

    # ------------------------------------------------------------------ #
    # Состояние
    # ------------------------------------------------------------------ #
    def touch(self, s: Session) -> None:
        s.updated_at = time.time()
        if self.storage:
            self.storage.touch_session(s.sid, s.updated_at)

    def save_state(self, s: Session) -> None:
        s.updated_at = time.time()
        if self.storage:
            self.storage.update_session(
                s.sid, quad=s.quad, params=s.params, updated_at=s.updated_at
            )

    def save_presets(self, s: Session) -> None:
        s.updated_at = time.time()
        if self.storage:
            self.storage.update_session(s.sid, presets=s.presets, updated_at=s.updated_at)

    def set_pinned(self, s: Session, pinned: bool) -> None:
        s.pinned = bool(pinned)
        if self.storage:
            self.storage.update_session(s.sid, pinned=s.pinned, updated_at=time.time())

    def __len__(self) -> int:
        with self._lock:
            return len(self._sessions)
