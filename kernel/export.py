"""Contextor Kernel — перенос памяти между машинами и носителями.

Зачем: память ядра живёт в двух файлах (снапшот + журнал). Скопировать их
можно, но нельзя проверить, что копия целая, и нельзя понять, что внутри,
не заглядывая в JSON.

Экспорт создаёт папку с явным содержимым:
  contextor-memory-YYYYMMDD-HHMMSS/
    manifest.json     — что внутри, сколько, контрольная сумма
    memory.json       — вся память (hot + cold), читаемый JSON
    journal.jsonl     — история изменений (если запрошена)

Инварианты:
  E1. Экспорт не меняет исходный ledger.
  E2. Контрольная сумма считается по содержимому памяти, а не по времени.
  E3. Импорт отказывается молча портить данные: битый манифест → ошибка.
  E4. Импорт не «додумывает»: чего нет в файле, того нет в памяти.
  E5. Всё в utf-8, кириллица переживает перенос без потерь.
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime
from pathlib import Path

from .model import AddressedFact, Ledger
from .store import Store

MANIFEST = "manifest.json"
MEMORY = "memory.json"
JOURNAL = "journal.jsonl"

FORMAT_VERSION = 1


class ExportError(RuntimeError):
    """Экспорт или импорт невозможен по существу, а не по случайности."""


# ── вспомогательное ──────────────────────────────────────


def _digest_of_facts(facts: list[dict]) -> str:
    """Контрольная сумма содержимого памяти (E2).

    Считается по отсортированным адресам, поэтому порядок в файле
    не влияет: два экспорта одного состояния дают одинаковый digest.
    """
    canonical = sorted(
        (f"{f['kind']}/{f['key']}|{f.get('content', '')}|{f.get('seen_count', 1)}")
        for f in facts
    )
    joined = "\n".join(canonical).encode("utf-8")
    return hashlib.sha256(joined).hexdigest()


def _facts_to_dicts(facts) -> list[dict]:
    return [Store.fact_to_dict(f) for f in facts]


# ── экспорт ──────────────────────────────────────────────


def export_memory(
    ledger: Ledger,
    target_dir: str | Path,
    include_journal: bool = False,
    journal_path: str | Path | None = None,
    note: str = "",
) -> Path:
    """Выгрузить память в папку. Возвращает путь к созданной папке.

    ledger не меняется (E1). Папка создаётся заново; если существует —
    дописывается уникальный суффикс, чтобы не затереть чужой экспорт.
    """
    target = Path(target_dir)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    out = target / f"contextor-memory-{stamp}"
    n = 1
    while out.exists():
        out = target / f"contextor-memory-{stamp}-{n}"
        n += 1
    out.mkdir(parents=True, exist_ok=False)

    hot = _facts_to_dicts(ledger.all())
    cold = _facts_to_dicts(ledger.cold.values())
    all_facts = hot + cold

    memory = {
        "format": FORMAT_VERSION,
        "turn": ledger.current_turn,
        "max_tokens": ledger.max_tokens,
        "facts": hot,
        "cold": cold,
    }
    (out / MEMORY).write_text(
        json.dumps(memory, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    journal_copied = False
    if include_journal and journal_path is not None:
        src = Path(journal_path)
        if src.exists():
            (out / JOURNAL).write_text(
                src.read_text(encoding="utf-8"), encoding="utf-8"
            )
            journal_copied = True

    manifest = {
        "format": FORMAT_VERSION,
        "created_at": datetime.now().isoformat(timespec="seconds"),
        "note": note,
        "turn": ledger.current_turn,
        "facts_total": len(all_facts),
        "facts_hot": len(hot),
        "facts_cold": len(cold),
        "journal_included": journal_copied,
        "digest": _digest_of_facts(all_facts),
        "files": [MEMORY] + ([JOURNAL] if journal_copied else []),
    }
    (out / MANIFEST).write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return out


# ── импорт ───────────────────────────────────────────────


def inspect_export(folder: str | Path) -> dict:
    """Прочитать манифест и вернуть сводку. Не меняет ничего."""
    folder = Path(folder)
    manifest_path = folder / MANIFEST
    if not manifest_path.exists():
        raise ExportError(f"нет {MANIFEST} в {folder}")
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as e:
        raise ExportError(f"битый {MANIFEST}: {e}") from e
    return manifest


def verify_export(folder: str | Path) -> tuple[bool, str]:
    """Проверить целостность экспорта по контрольной сумме (E3).

    Возвращает (целый, пояснение). Не бросает: вызывающий сам решает.
    """
    folder = Path(folder)
    try:
        manifest = inspect_export(folder)
    except ExportError as e:
        return False, str(e)

    memory_path = folder / MEMORY
    if not memory_path.exists():
        return False, f"нет {MEMORY}"
    try:
        memory = json.loads(memory_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as e:
        return False, f"битый {MEMORY}: {e}"

    facts = memory.get("facts", []) + memory.get("cold", [])
    actual = _digest_of_facts(facts)
    expected = manifest.get("digest")
    if actual != expected:
        return False, f"контрольная сумма не совпала: {actual[:12]} != {str(expected)[:12]}"
    return True, f"цело (фактов: {len(facts)}, ход: {memory.get('turn', 0)})"


def import_memory(
    folder: str | Path,
    max_tokens: int | None = None,
    verify: bool = True,
) -> Ledger:
    """Восстановить ledger из папки экспорта.

    verify=True — сначала проверяет контрольную сумму (E3).
    Битый экспорт не восстанавливается молча: лучше ошибка, чем мусор.
    """
    folder = Path(folder)
    if verify:
        ok, reason = verify_export(folder)
        if not ok:
            raise ExportError(f"экспорт не прошёл проверку: {reason}")

    memory_path = folder / MEMORY
    try:
        memory = json.loads(memory_path.read_text(encoding="utf-8"))
    except FileNotFoundError as e:
        raise ExportError(f"нет {MEMORY} в {folder}") from e
    except json.JSONDecodeError as e:
        raise ExportError(f"битый {MEMORY}: {e}") from e

    ledger = Ledger(max_tokens=max_tokens or int(memory.get("max_tokens", 1000)))
    ledger.current_turn = int(memory.get("turn", 0))

    for d in memory.get("facts", []):
        f = Store.dict_to_fact(d)
        ledger._facts[f.address] = f
    for d in memory.get("cold", []):
        f = Store.dict_to_fact(d)
        ledger._cold[f.address] = f
    return ledger
