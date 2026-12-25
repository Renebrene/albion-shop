"""Проверка и восстановление архива «Фотомонтажа» (этап 5.3).

    .venv/bin/python scripts/restore.py ARCHIVE --verify-only
    .venv/bin/python scripts/restore.py ARCHIVE --target /path/to/restored-temp [--force]

Восстановление в непустой каталог заменяет его только с `--force`; старый
каталог сохраняется рядом как `<target>.bak-<UTC>`. Перед запуском на рабочем
каталоге остановите сервис (`systemctl --user stop albion-shop.service`), затем
запустите снова и проверьте `/readyz` и сессии (см. `docs/RUNBOOK.md`).
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.backup import BackupError, restore_backup  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Проверка/восстановление архива studio-backup")
    parser.add_argument("archive", type=Path, help="архив studio-backup-*.tar.gz")
    parser.add_argument(
        "--target", type=Path, default=None, help="куда восстановить (каталог STUDIO_TEMP)"
    )
    parser.add_argument(
        "--verify-only", action="store_true", help="только проверить архив, ничего не записывать"
    )
    parser.add_argument(
        "--force", action="store_true", help="заменить непустой --target (старый сохранится .bak-*)"
    )
    args = parser.parse_args(argv)
    if not args.verify_only and args.target is None:
        parser.error("нужен --target или --verify-only")
    try:
        result = restore_backup(
            args.archive,
            args.target,
            force=args.force,
            verify_only=args.verify_only,
        )
    except BackupError as exc:
        print(f"Ошибка восстановления: {exc}", file=sys.stderr)
        return 2
    mode = "Архив проверен" if args.verify_only else "Восстановлено"
    print(
        f"{mode}: {result['archive']} → {result.get('target', '(без записи)')}\n"
        f"  создан: {result.get('created_at')}, версия формата: {result.get('version')}, "
        f"схема БД: {result.get('schema_version')}\n"
        f"  сессий: {result['sessions']}, задач: {result['jobs']}, "
        f"файлов: {result['files']}, распаковано байт: {result['total_bytes']}"
    )
    if result.get("rotated_to"):
        print(f"  прежний каталог сохранён: {result['rotated_to']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
