"""Резервное копирование «Фотомонтажа» (этап 5.3).

Архив `studio-backup-<UTC>.tar.gz` содержит:
- `studio.db` — согласованный снимок SQLite (online backup API, без WAL/SHM);
- каталоги сессий целиком (`source.png`, `cleaned.png`, `history/`, пресеты и
  прочие файлы), кроме временных `exports/`, `*.tmp`, скрытых файлов;
- `manifest.json` — версия формата, время, размеры и sha256 каждого файла.

Запуск (обычно из таймера systemd или cron):

    .venv/bin/python scripts/backup.py [--dest DIR] [--keep N] [--temp DIR] [--db PATH]

По умолчанию пути берутся из `Settings` (`.env`): `STUDIO_TEMP`, `STUDIO_DB`,
`STUDIO_BACKUP_DIR`, `STUDIO_BACKUP_KEEP`. Архив пишется атомарно (`.partial`
→ rename) и проверяется чтением манифеста; старые архивы в `--dest`
ротируются (остаётся `--keep` последних).

Важно: контрольные суммы защищают от порчи, но не от злонамеренной подмены
(манифест не подписан). Каталог бэкапов должен быть недоступен на запись
обычным пользователям приложения; для хранения вне хоста укажите `--dest` на
смонтированный диск/сетевой ресурс или синхронизируйте каталог `rclone`/`rsync`
(см. `docs/RUNBOOK.md`).
"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import re
import shutil
import sqlite3
import sys
import tarfile
import tempfile
import time
from pathlib import Path, PurePosixPath
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

ARCHIVE_VERSION = 1
MANIFEST_NAME = "manifest.json"
DB_NAME = "studio.db"
BACKUP_PREFIX = "studio-backup-"
BACKUP_SUFFIX = ".tar.gz"
BACKUP_RE = re.compile(r"^studio-backup-(?P<ts>\d{8}T\d{6}Z)(?:-(?P<n>\d+))?\.tar\.gz$")
# Каталоги/имена, которые не попадают в архив.
SKIP_DIRS = frozenset({"exports", "__pycache__", "lost+found"})
DB_SIDE_FILES = frozenset({DB_NAME, DB_NAME + "-wal", DB_NAME + "-shm", DB_NAME + "-journal"})
MAX_MANIFEST_BYTES = 16 * 1024 * 1024


class BackupError(RuntimeError):
    """Ошибка резервного копирования или проверки архива."""


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _utc_stamp(ts: float) -> str:
    return time.strftime("%Y%m%dT%H%M%SZ", time.gmtime(ts))


def _utc_iso(ts: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts))


def _is_transient(name: str) -> bool:
    return (
        not name
        or name.startswith(".")
        or name.endswith((".tmp", ".part", ".partial"))
        or name in DB_SIDE_FILES
    )


class _HashingReader:
    """Обёртка файла: отдаёт байты в tar и одновременно считает sha256/размер."""

    def __init__(self, fh: Any) -> None:
        self._fh = fh
        self._hash = hashlib.sha256()
        self.size = 0

    def read(self, size: int = -1) -> bytes:
        chunk = self._fh.read(size)
        if chunk:
            self._hash.update(chunk)
            self.size += len(chunk)
        return chunk

    def hexdigest(self) -> str:
        return self._hash.hexdigest()


def _sqlite_snapshot(db_path: Path, dest: Path) -> int:
    """Согласованный снимок SQLite через online backup API; возвращает user_version."""
    if not db_path.is_file():
        raise BackupError(f"База данных не найдена: {db_path}")
    try:
        src = sqlite3.connect(str(db_path), timeout=10.0)
    except sqlite3.Error as exc:
        raise BackupError(f"Не удалось открыть БД {db_path}: {exc}") from exc
    try:
        dst = sqlite3.connect(str(dest))
        try:
            src.backup(dst)
            dst.commit()
            check = dst.execute("PRAGMA quick_check").fetchone()
            if not check or str(check[0]).lower() != "ok":
                raise BackupError(f"Снимок БД не прошёл проверку: {check!r}")
            # Снимок должен быть самодостаточным одним файлом, без -wal/-shm.
            dst.execute("PRAGMA journal_mode=DELETE")
            dst.commit()
            version = int(dst.execute("PRAGMA user_version").fetchone()[0])
        finally:
            dst.close()
    except sqlite3.Error as exc:
        raise BackupError(f"Не удалось снять снимок БД: {exc}") from exc
    finally:
        src.close()
    return version


def _collect_files(temp_dir: Path) -> list[tuple[Path, str]]:
    items: list[tuple[Path, str]] = []
    for dirpath, dirnames, filenames in os.walk(temp_dir):
        dirnames[:] = sorted(d for d in dirnames if d not in SKIP_DIRS and not d.startswith("."))
        base = Path(dirpath)
        for name in sorted(filenames):
            if _is_transient(name):
                continue
            path = base / name
            rel = path.relative_to(temp_dir).as_posix()
            if not path.is_file():
                continue
            items.append((path, rel))
    items.sort(key=lambda item: item[1])
    return items


def _add_file(
    tar: tarfile.TarFile, path: Path, arcname: str, manifest_files: list[dict[str, Any]]
) -> int:
    try:
        with open(path, "rb") as fh:
            st = os.fstat(fh.fileno())
            info = tarfile.TarInfo(arcname)
            info.size = int(st.st_size)
            info.mtime = int(st.st_mtime)
            info.mode = 0o644
            info.uid = 0
            info.gid = 0
            info.uname = ""
            info.gname = ""
            info.type = tarfile.REGTYPE
            reader = _HashingReader(fh)
            try:
                tar.addfile(info, reader)
            except (OSError, tarfile.TarError) as exc:
                raise BackupError(f"Не удалось упаковать {path}: {exc}") from exc
            if reader.size != info.size:
                raise BackupError(
                    f"Файл {arcname} изменился во время копирования "
                    f"({reader.size} != {info.size}) — повторите бэкап"
                )
    except BackupError:
        raise
    except OSError as exc:
        raise BackupError(f"Не удалось прочитать {path}: {exc}") from exc
    manifest_files.append({"path": arcname, "size": reader.size, "sha256": reader.hexdigest()})
    return reader.size


def _add_bytes(tar: tarfile.TarFile, arcname: str, data: bytes, mtime: int) -> None:
    info = tarfile.TarInfo(arcname)
    info.size = len(data)
    info.mtime = mtime
    info.mode = 0o644
    info.uid = 0
    info.gid = 0
    info.uname = ""
    info.gname = ""
    info.type = tarfile.REGTYPE
    tar.addfile(info, io.BytesIO(data))


def _available_name(dest_dir: Path, stamp: str) -> Path:
    candidate = dest_dir / f"{BACKUP_PREFIX}{stamp}{BACKUP_SUFFIX}"
    if not candidate.exists():
        return candidate
    for n in range(1, 1000):
        candidate = dest_dir / f"{BACKUP_PREFIX}{stamp}-{n}{BACKUP_SUFFIX}"
        if not candidate.exists():
            return candidate
    raise BackupError(f"Не удалось подобрать имя архива в {dest_dir}")


def prune_backups(dest_dir: Path, keep: int) -> list[str]:
    """Оставляет `keep` последних архивов, удаляет остальные; возвращает имена."""
    dest_dir = Path(dest_dir)
    if keep < 1:
        keep = 1
    archives = sorted(
        (
            p
            for p in dest_dir.iterdir()
            if p.is_file() and BACKUP_RE.match(p.name) and not p.is_symlink()
        ),
        key=lambda p: (p.stat().st_mtime, p.name),
    )
    removed: list[str] = []
    for path in archives[:-keep] if len(archives) > keep else []:
        try:
            path.unlink()
            removed.append(path.name)
        except OSError as exc:
            raise BackupError(f"Не удалось удалить старый архив {path}: {exc}") from exc
    return removed


def list_backups(dest_dir: Path) -> list[dict[str, Any]]:
    dest_dir = Path(dest_dir)
    if not dest_dir.is_dir():
        return []
    out: list[dict[str, Any]] = []
    for p in sorted(dest_dir.iterdir(), key=lambda x: x.name):
        if not p.is_file() or not BACKUP_RE.match(p.name):
            continue
        st = p.stat()
        out.append(
            {
                "name": p.name,
                "path": str(p),
                "bytes": st.st_size,
                "mtime": st.st_mtime,
                "created_at": _utc_iso(st.st_mtime),
            }
        )
    return out


def create_backup(
    temp_dir: Path,
    db_path: Path,
    dest_dir: Path,
    *,
    keep: int = 14,
    now: float | None = None,
) -> dict[str, Any]:
    """Создаёт проверенный архив и ротирует старые. Возвращает сводку."""
    temp_dir = Path(temp_dir)
    db_path = Path(db_path)
    dest_dir = Path(dest_dir)
    if not temp_dir.is_dir():
        raise BackupError(f"Каталог сессий не найден: {temp_dir}")
    if keep < 1:
        raise BackupError("keep должен быть >= 1")
    now = time.time() if now is None else float(now)
    stamp = _utc_stamp(now)
    dest_dir.mkdir(parents=True, exist_ok=True)
    final_path = _available_name(dest_dir, stamp)
    tmp_archive = dest_dir / f".{final_path.name}.{os.getpid()}.partial"

    file_items = _collect_files(temp_dir)
    manifest_files: list[dict[str, Any]] = []
    total_bytes = 0
    sessions = 0
    try:
        with tempfile.TemporaryDirectory(prefix="studio-backup-") as staging:
            snapshot = Path(staging) / DB_NAME
            schema_version = _sqlite_snapshot(db_path, snapshot)
            with tarfile.open(tmp_archive, "w:gz", compresslevel=6) as tar:
                total_bytes += _add_file(tar, snapshot, DB_NAME, manifest_files)
                for path, arcname in file_items:
                    total_bytes += _add_file(tar, path, arcname, manifest_files)
                sessions = len({rel.split("/", 1)[0] for _, rel in file_items if "/" in rel})
                manifest = {
                    "format": "studio-backup",
                    "version": ARCHIVE_VERSION,
                    "created_at": _utc_iso(now),
                    "db": {
                        "path": DB_NAME,
                        "schema_version": schema_version,
                    },
                    "stats": {
                        "sessions": sessions,
                        "files": len(manifest_files),
                        "total_bytes": total_bytes,
                    },
                    "files": manifest_files,
                }
                raw = json.dumps(manifest, ensure_ascii=False, separators=(",", ":")).encode(
                    "utf-8"
                )
                _add_bytes(tar, MANIFEST_NAME, raw, int(now))
        os.replace(tmp_archive, final_path)
    except BackupError:
        tmp_archive.unlink(missing_ok=True)
        raise
    except Exception as exc:
        tmp_archive.unlink(missing_ok=True)
        raise BackupError(f"Бэкап не создан: {exc}") from exc

    removed = prune_backups(dest_dir, keep)
    archive_bytes = final_path.stat().st_size
    return {
        "path": str(final_path),
        "name": final_path.name,
        "bytes": archive_bytes,
        "sha256": _sha256_file(final_path),
        "created_at": _utc_iso(now),
        "sessions": sessions,
        "files": len(manifest_files),
        "total_bytes": total_bytes,
        "schema_version": schema_version,
        "rotated": removed,
    }


def _safe_rel(name: str) -> str:
    if not name or "\x00" in name or "\\" in name or name.startswith("/"):
        raise BackupError(f"Небезопасный путь в архиве: {name!r}")
    parts = PurePosixPath(name).parts
    if not parts or any(part in ("", ".", "..") for part in parts):
        raise BackupError(f"Небезопасный путь в архиве: {name!r}")
    if PurePosixPath(*parts).as_posix() != name:
        raise BackupError(f"Небезопасный путь в архиве: {name!r}")
    return name


def _parse_manifest(raw: bytes) -> dict[str, Any]:
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise BackupError(f"Манифест архива повреждён: {exc}") from exc
    if not isinstance(data, dict) or data.get("format") != "studio-backup":
        raise BackupError("Это не архив studio-backup")
    version = data.get("version")
    if not isinstance(version, int) or version < 1 or version > ARCHIVE_VERSION:
        raise BackupError(
            f"Неподдерживаемая версия архива: {version!r} (поддерживается <= {ARCHIVE_VERSION})"
        )
    files = data.get("files")
    if not isinstance(files, list) or not files:
        raise BackupError("В манифесте нет списка файлов")
    seen: set[str] = set()
    for item in files:
        if not isinstance(item, dict):
            raise BackupError("Некорректная запись файла в манифесте")
        path = _safe_rel(str(item.get("path", "")))
        if path == MANIFEST_NAME:
            raise BackupError("Манифест не может быть в списке файлов")
        if path in seen:
            raise BackupError(f"Дубликат файла в манифесте: {path}")
        seen.add(path)
        size = item.get("size")
        sha = item.get("sha256")
        if not isinstance(size, int) or size < 0:
            raise BackupError(f"Некорректный размер файла в манифесте: {path}")
        if not isinstance(sha, str) or not re.fullmatch(r"[0-9a-f]{64}", sha):
            raise BackupError(f"Некорректный sha256 файла в манифесте: {path}")
        # Сессионные файлы лежат внутри каталога сессии; верхнеуровневых
        # файлов, кроме studio.db, в архиве быть не должно.
        if path != DB_NAME and "/" not in path:
            raise BackupError(f"Недопустимый файл верхнего уровня в архиве: {path}")
    if DB_NAME not in seen:
        raise BackupError("В архиве нет базы данных studio.db")
    return data


def restore_backup(
    archive: Path,
    target_dir: Path | None = None,
    *,
    force: bool = False,
    verify_only: bool = False,
    now: float | None = None,
) -> dict[str, Any]:
    """Проверяет архив и (если не verify_only) восстанавливает его в target_dir.

    Архив распаковывается в скрытый staging-каталог рядом с целью; целевой
    каталог подменяется только после полной проверки всех sha256, размеров и
    `PRAGMA integrity_check` базы. Непустая цель без `force` отклоняется, с
    `force` — переименовывается в `<target>.bak-<UTC>`.
    """
    archive = Path(archive)
    if not archive.is_file():
        raise BackupError(f"Архив не найден: {archive}")
    if not verify_only and target_dir is None:
        raise BackupError("Нужен --target (или укажите --verify-only)")
    now = time.time() if now is None else float(now)
    target = Path(target_dir) if target_dir is not None else None

    staging_dir: Path | None = None
    if not verify_only:
        assert target is not None
        target = target.resolve()
        target.parent.mkdir(parents=True, exist_ok=True)
        staging_dir = Path(tempfile.mkdtemp(prefix=f".{target.name}.restore-", dir=target.parent))
    try:
        with tempfile.TemporaryDirectory(prefix="studio-restore-verify-") as verify_tmp:
            work_dir = staging_dir if staging_dir is not None else Path(verify_tmp)
            try:
                tar_ctx = tarfile.open(archive, "r:gz")  # noqa: SIM115
            except (OSError, tarfile.TarError) as exc:
                raise BackupError(f"Не удалось открыть архив {archive}: {exc}") from exc
            with tar_ctx as tar:
                members: dict[str, tarfile.TarInfo] = {}
                try:
                    for member in tar.getmembers():
                        name = _safe_rel(member.name)
                        if not member.isreg():
                            raise BackupError(f"В архиве допустимы только обычные файлы: {name!r}")
                        if name in members:
                            raise BackupError(f"Дубликат файла в архиве: {name}")
                        members[name] = member
                except (OSError, tarfile.TarError) as exc:
                    raise BackupError(f"Повреждённый архив {archive}: {exc}") from exc
                if MANIFEST_NAME not in members:
                    raise BackupError("В архиве нет manifest.json")
                m_member = members[MANIFEST_NAME]
                if m_member.size > MAX_MANIFEST_BYTES:
                    raise BackupError("Манифест архива слишком большой")
                try:
                    m_file = tar.extractfile(m_member)
                    if m_file is None:
                        raise BackupError("Не удалось прочитать манифест")
                    manifest = _parse_manifest(m_file.read())
                except (OSError, tarfile.TarError) as exc:
                    raise BackupError(f"Повреждённый манифест: {exc}") from exc
                expected: dict[str, dict[str, Any]] = {
                    item["path"]: item for item in manifest["files"]
                }
                actual = set(members) - {MANIFEST_NAME}
                if set(expected) != actual:
                    missing = sorted(set(expected) - actual)
                    extra = sorted(actual - set(expected))
                    raise BackupError(
                        "Состав архива не совпадает с манифестом: "
                        f"нет {missing[:5]}, лишние {extra[:5]}"
                    )

                total_bytes = 0
                for name in sorted(expected):
                    spec = expected[name]
                    member = members[name]
                    if member.size != spec["size"]:
                        raise BackupError(
                            f"Размер {name} в архиве ({member.size}) не совпадает "
                            f"с манифестом ({spec['size']})"
                        )
                    out_path = work_dir / name
                    out_path.parent.mkdir(parents=True, exist_ok=True)
                    digest = hashlib.sha256()
                    written = 0
                    try:
                        src = tar.extractfile(member)
                        if src is None:
                            raise BackupError(f"Не удалось извлечь {name}")
                        with open(out_path, "wb") as dst:
                            while True:
                                chunk = src.read(1024 * 1024)
                                if not chunk:
                                    break
                                written += len(chunk)
                                if written > spec["size"]:
                                    raise BackupError(f"Файл {name} больше заявленного размера")
                                digest.update(chunk)
                                dst.write(chunk)
                    except (OSError, tarfile.TarError) as exc:
                        raise BackupError(f"Не удалось извлечь {name}: {exc}") from exc
                    if written != spec["size"]:
                        raise BackupError(
                            f"Файл {name} короче заявленного ({written} != {spec['size']})"
                        )
                    if digest.hexdigest() != spec["sha256"]:
                        raise BackupError(f"Контрольная сумма не совпадает: {name}")
                    total_bytes += written

            # Проверяем SQLite-снимок (всегда, в т.ч. при verify-only).
            db_file = work_dir / DB_NAME
            try:
                db = sqlite3.connect(str(db_file))
                try:
                    integrity = db.execute("PRAGMA integrity_check").fetchone()
                    if not integrity or str(integrity[0]).lower() != "ok":
                        raise BackupError(f"БД не прошла integrity_check: {integrity!r}")
                    tables = {
                        str(r[0])
                        for r in db.execute(
                            "SELECT name FROM sqlite_master WHERE type='table'"
                        ).fetchall()
                    }
                    if not {"sessions", "jobs"} <= tables:
                        raise BackupError("В БД отсутствуют таблицы sessions/jobs")
                    sessions = int(db.execute("SELECT COUNT(*) FROM sessions").fetchone()[0])
                    jobs = int(db.execute("SELECT COUNT(*) FROM jobs").fetchone()[0])
                    schema_version = int(db.execute("PRAGMA user_version").fetchone()[0])
                finally:
                    db.close()
            except sqlite3.Error as exc:
                raise BackupError(f"БД в архиве повреждена: {exc}") from exc

            summary: dict[str, Any] = {
                "archive": str(archive),
                "created_at": manifest.get("created_at"),
                "version": manifest.get("version"),
                "schema_version": schema_version,
                "sessions": sessions,
                "jobs": jobs,
                "files": len(expected),
                "total_bytes": total_bytes,
            }
            if verify_only:
                summary["verified"] = True
                return summary

            assert target is not None and staging_dir is not None
            rotated_to: str | None = None
            if target.exists():
                if not target.is_dir():
                    raise BackupError(f"Цель не является каталогом: {target}")
                if any(target.iterdir()):
                    if not force:
                        raise BackupError(
                            f"Целевой каталог не пуст: {target} "
                            "(используйте --force для замены с сохранением старого)"
                        )
                    old = target.with_name(f"{target.name}.bak-{_utc_stamp(now)}")
                    n = 1
                    while old.exists():
                        old = target.with_name(f"{target.name}.bak-{_utc_stamp(now)}-{n}")
                        n += 1
                    os.replace(target, old)
                    rotated_to = str(old)
                else:
                    target.rmdir()
            os.replace(staging_dir, target)
            staging_dir = None
            summary["restored"] = True
            summary["target"] = str(target)
            if rotated_to:
                summary["rotated_to"] = rotated_to
            return summary
    finally:
        if staging_dir is not None:
            shutil.rmtree(staging_dir, ignore_errors=True)


def _load_settings() -> Any:
    from server.config import Settings

    return Settings()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Резервная копия данных «Фотомонтажа» (SQLite + сессии)"
    )
    parser.add_argument("--temp", type=Path, default=None, help="каталог сессий (STUDIO_TEMP)")
    parser.add_argument("--db", type=Path, default=None, help="путь к SQLite (STUDIO_DB)")
    parser.add_argument(
        "--dest", type=Path, default=None, help="каталог для архивов (STUDIO_BACKUP_DIR)"
    )
    parser.add_argument(
        "--keep", type=int, default=None, help="сколько последних архивов хранить (14)"
    )
    args = parser.parse_args(argv)
    try:
        settings = _load_settings()
        temp_dir = args.temp or Path(settings.STUDIO_TEMP)
        db_path = args.db or settings.db_path
        dest_dir = args.dest or Path(settings.STUDIO_BACKUP_DIR)
        keep = settings.STUDIO_BACKUP_KEEP if args.keep is None else args.keep
        if keep < 1:
            raise BackupError("--keep должен быть >= 1")
        result = create_backup(temp_dir, db_path, dest_dir, keep=keep)
    except BackupError as exc:
        print(f"Ошибка бэкапа: {exc}", file=sys.stderr)
        return 2
    print(
        f"Бэкап создан: {result['path']} "
        f"({result['bytes']} байт, сессий: {result['sessions']}, "
        f"файлов: {result['files']}, данных: {result['total_bytes']} байт)"
    )
    if result["rotated"]:
        print("Удалены старые архивы: " + ", ".join(result["rotated"]))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
