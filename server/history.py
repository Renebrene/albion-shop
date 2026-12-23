"""История очистки сессии: шаги, undo/redo, cleaned.png как текущее состояние.

Файлы сессии:
  history.json            {"version": 1, "index": N, "entries": [...]}
  history/step_0001.png   результаты последовательных очисток
  cleaned.png             текущее состояние = entries[index-1] (при index > 0)

index — сколько шагов истории применено (0 = исходник). Новый инпейнт после
undo отбрасывает «будущие» шаги (redo-ветку) и добавляет новый шаг. История
ограничена limit шагами: самые старые шаги удаляются вместе с файлами.

Все функции изменяют файлы и вызываются под блокировкой сессии (s.lock).
Запись атомарная (tmp → os.replace), чтобы параллельные читатели
(/files, compose, export) никогда не видели недописанный PNG/JSON.
"""

from __future__ import annotations

import json
import logging
import os
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import numpy as np

from . import pipeline
from .sessions import Session

log = logging.getLogger(__name__)

HISTORY_JSON = "history.json"
HISTORY_DIR = "history"


class HistoryError(ValueError):
    """Некорректная операция с историей (нечего отменять/повторять)."""


def _empty() -> dict[str, Any]:
    return {"version": 1, "index": 0, "entries": []}


def _write_atomic(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        tmp.write_bytes(data)
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def _safe_rel(s: Session, rel: Any) -> str | None:
    """Проверяет, что путь из history.json остаётся внутри каталога сессии."""
    if not isinstance(rel, str) or not rel:
        return None
    try:
        target = (s.dir / rel).resolve()
        target.relative_to(s.dir.resolve())
    except (OSError, ValueError):
        return None
    if not target.is_file():
        return None
    return Path(os.path.relpath(target, s.dir.resolve())).as_posix()


def load(s: Session) -> dict[str, Any]:
    """Читает и санирует историю сессии (отсутствующие/битые шаги отбрасываются)."""
    p = s.dir / HISTORY_JSON
    if not p.is_file():
        return _empty()
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        log.warning("Повреждён history.json в сессии %s — история сброшена", s.sid)
        return _empty()
    if not isinstance(raw, dict):
        return _empty()

    try:
        raw_index = int(raw.get("index", 0))
    except (TypeError, ValueError):
        raw_index = 0
    raw_entries = raw.get("entries")
    if not isinstance(raw_entries, list):
        raw_entries = []

    entries: list[dict[str, Any]] = []
    index = 0
    for i, item in enumerate(raw_entries):
        if not isinstance(item, dict):
            continue
        rel = _safe_rel(s, item.get("file"))
        if rel is None or not rel.startswith(HISTORY_DIR + "/"):
            continue
        try:
            entry_id = int(item.get("id", len(entries) + 1))
            ms = int(float(item.get("ms", 0)))
        except (TypeError, ValueError):
            entry_id, ms = len(entries) + 1, 0
        note = item.get("note")
        entries.append(
            {
                "id": entry_id,
                "file": rel,
                "engine": str(item.get("engine") or "opencv"),
                "note": str(note) if note else None,
                "ms": max(0, ms),
                "created_at": str(item.get("created_at") or ""),
            }
        )
        if i < raw_index:
            index += 1
    index = max(0, min(index, len(entries)))
    return {"version": 1, "index": index, "entries": entries}


def _save(s: Session, data: dict[str, Any]) -> None:
    payload = json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    _write_atomic(s.dir / HISTORY_JSON, payload)


def _sync_cleaned(s: Session, data: dict[str, Any]) -> None:
    """Приводит cleaned.png в соответствие с entries[index-1] (или удаляет его)."""
    target = s.dir / "cleaned.png"
    index = int(data["index"])
    if index <= 0:
        target.unlink(missing_ok=True)
        return
    src = s.dir / data["entries"][index - 1]["file"]
    _write_atomic(target, src.read_bytes())


def _trim(s: Session, data: dict[str, Any], limit: int) -> None:
    limit = max(1, int(limit))
    entries = data["entries"]
    if len(entries) <= limit:
        return
    drop = len(entries) - limit
    for entry in entries[:drop]:
        (s.dir / entry["file"]).unlink(missing_ok=True)
    data["entries"] = entries[drop:]
    data["index"] = max(0, min(int(data["index"]) - drop, len(data["entries"])))


def summary(data: dict[str, Any]) -> dict[str, Any]:
    index = int(data["index"])
    total = len(data["entries"])
    return {
        "index": index,
        "total": total,
        "can_undo": index > 0,
        "can_redo": index < total,
    }


def public_state(s: Session) -> dict[str, Any]:
    data = load(s)
    out = summary(data)
    index = int(data["index"])
    out["entries"] = [
        {**{k: e[k] for k in ("id", "engine", "note", "ms", "created_at")}, "active": i < index}
        for i, e in enumerate(data["entries"])
    ]
    return out


def apply_image(
    s: Session,
    img: np.ndarray,
    *,
    engine: str,
    note: str | None,
    ms: int,
    limit: int,
) -> dict[str, Any]:
    """Добавляет результат очистки как новый шаг истории.

    Вызывающий код держит s.lock. Redo-ветка после текущего index удаляется.
    """
    data = load(s)
    index = int(data["index"])
    entries = data["entries"][:index]
    for entry in data["entries"][index:]:
        (s.dir / entry["file"]).unlink(missing_ok=True)

    next_id = max((int(e["id"]) for e in entries), default=0) + 1
    rel = f"{HISTORY_DIR}/step_{next_id:04d}.png"
    pipeline.imwrite(s.dir / rel, img)
    entries.append(
        {
            "id": next_id,
            "file": rel,
            "engine": engine,
            "note": note,
            "ms": max(0, int(ms)),
            "created_at": datetime.now(UTC).isoformat(timespec="seconds"),
        }
    )
    data = {"version": 1, "index": len(entries), "entries": entries}
    _trim(s, data, limit)
    _sync_cleaned(s, data)
    _save(s, data)
    return summary(data)


def undo(s: Session) -> dict[str, Any]:
    data = load(s)
    if int(data["index"]) <= 0:
        raise HistoryError("Нечего отменять — очистка уже на исходнике")
    data["index"] = int(data["index"]) - 1
    _sync_cleaned(s, data)
    _save(s, data)
    return summary(data)


def redo(s: Session) -> dict[str, Any]:
    data = load(s)
    if int(data["index"]) >= len(data["entries"]):
        raise HistoryError("Нечего повторять")
    data["index"] = int(data["index"]) + 1
    _sync_cleaned(s, data)
    _save(s, data)
    return summary(data)


def goto(s: Session, index: int) -> dict[str, Any]:
    """Переход к любому шагу таймлайна (0 = исходник, N = шаг N).

    Шаги после выбранного не удаляются: их можно вернуть через redo или
    выбрать другой шаг на таймлайне.
    """
    data = load(s)
    try:
        target = int(index)
    except (TypeError, ValueError) as exc:
        raise HistoryError("Некорректный номер шага истории") from exc
    if target < 0 or target > len(data["entries"]):
        raise HistoryError("Шаг истории не найден")
    data["index"] = target
    _sync_cleaned(s, data)
    _save(s, data)
    return summary(data)
