"""Дисковое хранилище: квоты, TTL и фоновая очистка.

Каталог сессии — единственный источник файлов, поэтому занятое место
считается обходом каталогов. Очистка удаляет сессии:
- старше TTL (для закреплённых — отдельный, более длинный TTL);
- самые старые, пока общий размер не уложится в `STUDIO_MAX_GB`.

Сессии с активными задачами (jobs) и удерживаемой блокировкой не трогаются:
удаление каталога во время операции сломало бы работающий запрос.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .config import Settings
from .sessions import Session, SessionStore

log = logging.getLogger(__name__)


def dir_size(path: Path) -> int:
    total = 0
    for p in path.rglob("*"):
        try:
            if p.is_file():
                total += p.stat().st_size
        except OSError:
            continue
    return total


@dataclass
class StorageManager:
    settings: Settings
    store: SessionStore

    # ------------------------------------------------------------------ #
    # Учёт
    # ------------------------------------------------------------------ #
    def usage(self) -> dict[str, Any]:
        sessions = self.store.all()
        by_owner: dict[str, int] = {}
        by_sid: dict[str, int] = {}
        for s in sessions:
            size = dir_size(s.dir)
            by_sid[s.sid] = size
            by_owner[s.owner] = by_owner.get(s.owner, 0) + size
        total = sum(by_sid.values())
        max_bytes = self.settings.max_storage_bytes
        return {
            "total_bytes": total,
            "max_bytes": max_bytes,
            "free_bytes": max(0, max_bytes - total),
            "sessions": len(sessions),
            "by_owner": by_owner,
            "by_session": by_sid,
        }

    def ensure_capacity(self) -> None:
        """Перед созданием сессии: если квота исчерпана — попробовать очистку."""
        from fastapi import HTTPException

        if self.settings.max_storage_bytes <= 0:
            return
        if self.usage()["total_bytes"] < self.settings.max_storage_bytes:
            return
        self.cleanup()
        if self.usage()["total_bytes"] >= self.settings.max_storage_bytes:
            raise HTTPException(
                507,
                "Хранилище переполнено: удалите старые сессии или увеличьте STUDIO_MAX_GB",
            )

    # ------------------------------------------------------------------ #
    # Очистка
    # ------------------------------------------------------------------ #
    def _busy(self, s: Session) -> bool:
        if self.store.storage and self.store.storage.active_jobs_for_session(s.sid):
            return True
        # Блокировка удерживается выполняющейся операцией? Пробуем взять.
        if s.lock.acquire(blocking=False):
            s.lock.release()
            return False
        return True

    def cleanup(self, now: float | None = None) -> dict[str, Any]:
        now = time.time() if now is None else now
        drafts_ttl = self.settings.STUDIO_TTL_DRAFTS_DAYS * 86400
        pinned_ttl = self.settings.STUDIO_TTL_PINNED_DAYS * 86400
        deleted: list[str] = []
        freed = 0

        def remove(s: Session) -> None:
            nonlocal freed
            size = dir_size(s.dir)
            try:
                self.store.delete(s.sid)
            except Exception:
                log.exception("Не удалось удалить сессию %s", s.sid)
                return
            deleted.append(s.sid)
            freed += size

        # 1. TTL.
        for s in self.store.all():
            ttl = pinned_ttl if s.pinned else drafts_ttl
            if ttl > 0 and not self._busy(s) and now - s.updated_at > ttl:
                remove(s)

        # 2. Квота: удаляем самые старые, сначала незакреплённые.
        max_bytes = self.settings.max_storage_bytes
        if max_bytes > 0:
            total = sum(dir_size(s.dir) for s in self.store.all())
            if total > max_bytes:
                candidates = sorted(self.store.all(), key=lambda s: s.updated_at)
                candidates.sort(key=lambda s: s.pinned)  # False (незакреплённые) первыми
                for s in candidates:
                    if total <= max_bytes:
                        break
                    if self._busy(s):
                        continue
                    size = dir_size(s.dir)
                    remove(s)
                    total -= size
        if deleted:
            log.info(
                "Очистка хранилища: удалено %d сессий, освобождено %d байт", len(deleted), freed
            )
        return {"deleted": deleted, "freed_bytes": freed, "usage": self.usage()}

    def delete_session(self, sid: str, owner: str | None = None) -> None:
        s = self.store.get(sid, owner)
        if self._busy(s):
            from fastapi import HTTPException

            raise HTTPException(409, "Сессия занята операцией — попробуйте позже")
        self.store.delete(s.sid, owner)
