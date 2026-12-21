"""Сессии и их изоляция.

Каждая сессия — отдельный каталог на диске и объект Session с собственной
блокировкой. Блокировка сериализует изменяющие операции одной сессии
(удаление объектов, композит, экспорт, история), но не мешает параллельной
работе с другими сессиями. Глобальные разделяемые ресурсы (CPU-композит,
инпейнт, ComfyUI) ограничиваются семафорами в main.py.

В v0.1 сессии жили только в памяти процесса (SESSIONS) и не имели владельца.
Здесь уже есть owner_id (в локальном режиме — STUDIO_DEFAULT_OWNER), а сама
сессия опирается на файлы в своём каталоге; на этапе 2 метаданные будут
продублированы в SQLite, а доступ будет проверяться по владельцу.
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

from fastapi import HTTPException

log = logging.getLogger(__name__)

SID_RE = re.compile(r"^[0-9A-Za-z_\-]{1,80}$")


@dataclass
class Session:
    sid: str
    owner: str
    dir: Path
    created_at: float = field(default_factory=time.time)
    quad: list[list[float]] | None = None
    params: dict[str, float] = field(default_factory=dict)
    # Изменяющие операции одной сессии выполняются последовательно.
    lock: threading.RLock = field(default_factory=threading.RLock, repr=False)

    def base_path(self) -> Path:
        cleaned = self.dir / "cleaned.png"
        return cleaned if cleaned.is_file() else self.dir / "source.png"


class SessionStore:
    """Потокобезопасный реестр сессий текущего процесса."""

    def __init__(self, root: Path, default_owner: str = "local") -> None:
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.default_owner = default_owner
        self._sessions: dict[str, Session] = {}
        self._lock = threading.RLock()

    def create(self, owner: str | None = None) -> Session:
        for _ in range(8):
            sid = datetime.now().strftime("%Y-%m-%d_%H-%M-%S") + "_" + uuid.uuid4().hex[:8]
            d = self.root / sid
            try:
                d.mkdir(parents=False, exist_ok=False)
            except FileExistsError:
                continue
            s = Session(sid=sid, owner=owner or self.default_owner, dir=d)
            with self._lock:
                self._sessions[sid] = s
            return s
        raise RuntimeError("Не удалось выделить каталог сессии")

    def get(self, sid: str) -> Session:
        if not SID_RE.match(sid or ""):
            raise HTTPException(404, "Сессия не найдена — загрузите фото заново")
        with self._lock:
            s = self._sessions.get(sid)
        if s is None:
            raise HTTPException(404, "Сессия не найдена — загрузите фото заново")
        return s

    def discard(self, sid: str) -> None:
        """Убирает неудачно созданную сессию (и её каталог)."""
        with self._lock:
            s = self._sessions.pop(sid, None)
        if s is not None:
            shutil.rmtree(s.dir, ignore_errors=True)

    def all(self) -> list[Session]:
        with self._lock:
            return list(self._sessions.values())

    def __len__(self) -> int:
        with self._lock:
            return len(self._sessions)
