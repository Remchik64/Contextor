"""Contextor Kernel — командная строка для переноса памяти.

Примеры:
  # выгрузить память чата в папку на рабочем столе
  python -m kernel.export_cli export \\
      --ledger kernel/web_llamacpp.json \\
      --to ~/Desktop

  # посмотреть, что внутри чужого экспорта, ничего не меняя
  python -m kernel.export_cli inspect ~/Desktop/contextor-memory-20261130-152000

  # проверить целостность после переноса на флешку
  python -m kernel.export_cli verify /media/usb/contextor-memory-...

  # восстановить память из экспорта
  python -m kernel.export_cli import \\
      /media/usb/contextor-memory-... \\
      --ledger kernel/web_llamacpp.json
"""

from __future__ import annotations

import argparse
import json
import shutil
import sys
from pathlib import Path

from .export import (
    ExportError,
    export_memory,
    import_memory,
    inspect_export,
    verify_export,
)
from .model import Ledger
from .store import Store


def _load_ledger(path: str | Path, max_tokens: int | None) -> Ledger:
    store = Store(path)
    return store.load(max_tokens=max_tokens or 1000)


def cmd_export(args) -> int:
    ledger = _load_ledger(args.ledger, args.max_tokens)
    journal = None
    if args.journal:
        journal = Path(args.ledger).with_name(Path(args.ledger).name + ".jsonl")
    try:
        folder = export_memory(
            ledger,
            args.to,
            include_journal=args.journal,
            journal_path=journal,
            note=args.note,
        )
    except OSError as e:
        print(f"не удалось создать экспорт: {e}", file=sys.stderr)
        return 2

    print(f"экспорт создан: {folder}")
    print(f"  фактов: {ledger.size()} в работе, {len(ledger.cold)} в запасе")
    print(f"  ход:    {ledger.current_turn}")
    if args.journal:
        print("  журнал: включён")
    return 0


def cmd_inspect(args) -> int:
    try:
        manifest = inspect_export(args.folder)
    except ExportError as e:
        print(f"ошибка: {e}", file=sys.stderr)
        return 2
    print(json.dumps(manifest, ensure_ascii=False, indent=2))
    return 0


def cmd_verify(args) -> int:
    ok, reason = verify_export(args.folder)
    mark = "OK" if ok else "ПОВРЕЖДЁН"
    print(f"[{mark}] {reason}")
    return 0 if ok else 1


def cmd_import(args) -> int:
    try:
        ledger = import_memory(
            args.folder, max_tokens=args.max_tokens, verify=not args.no_verify
        )
    except ExportError as e:
        print(f"ошибка: {e}", file=sys.stderr)
        return 2

    target = Path(args.ledger)
    if target.exists() and not args.force:
        print(
            f"{target} уже существует. Это перезапишет память.\n"
            f"Добавь --force, если уверен, или укажи другой --ledger.",
            file=sys.stderr,
        )
        return 2

    if target.exists() and args.force:
        backup = target.with_name(target.name + ".before-import")
        shutil.copy2(target, backup)
        print(f"прежняя память сохранена: {backup}")

    store = Store(target)
    store.save_snapshot(ledger)
    print(f"память восстановлена в {target}")
    print(f"  фактов: {ledger.size()} в работе, {len(ledger.cold)} в запасе")
    print(f"  ход:    {ledger.current_turn}")
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description="Перенос памяти Contextor между машинами и носителями"
    )
    sub = ap.add_subparsers(dest="cmd", required=True)

    e = sub.add_parser("export", help="выгрузить память в папку")
    e.add_argument("--ledger", required=True, help="файл снапшота памяти")
    e.add_argument("--to", required=True, help="куда положить папку")
    e.add_argument("--max-tokens", type=int, default=None)
    e.add_argument("--journal", action="store_true", help="включить журнал изменений")
    e.add_argument("--note", default="")
    e.set_defaults(func=cmd_export)

    i = sub.add_parser("inspect", help="показать содержимое экспорта")
    i.add_argument("folder")
    i.set_defaults(func=cmd_inspect)

    v = sub.add_parser("verify", help="проверить целостность экспорта")
    v.add_argument("folder")
    v.set_defaults(func=cmd_verify)

    im = sub.add_parser("import", help="восстановить память из экспорта")
    im.add_argument("folder")
    im.add_argument("--ledger", required=True, help="куда записать память")
    im.add_argument("--max-tokens", type=int, default=None)
    im.add_argument("--force", action="store_true", help="перезаписать существующую память")
    im.add_argument("--no-verify", action="store_true", help="не проверять сумму")
    im.set_defaults(func=cmd_import)

    args = ap.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
