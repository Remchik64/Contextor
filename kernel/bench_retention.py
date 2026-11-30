"""Contextor Kernel — retention benchmark.

Отвечает на единственный честный вопрос: после M компакций сколько
контрольных адресов всё ещё находится в памяти?

baseline (без памяти) по определению даёт 0 после первой компакции —
поэтому он не "измеряется", а подразумевается: адрес ушёл из окна.

Запуск:
  python -m kernel.bench_retention --addresses 50 --compactions 20
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from .budget import Budget, BudgetManager, HeuristicCounter
from .compact import Compactor
from .model import Ledger
from .store import Store


def make_addresses(n: int) -> list[tuple[str, str]]:
    return [(f"src/module_{i}/handler_{i}.py", f"process_{i}") for i in range(n)]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--addresses", type=int, default=50)
    ap.add_argument("--compactions", type=int, default=20)
    ap.add_argument("--num-ctx", type=int, default=2048)
    ap.add_argument("--ledger-tokens", type=int, default=600)
    ap.add_argument("--block-tokens", type=int, default=300)
    ap.add_argument("--out", default="kernel/bench_retention.json")
    args = ap.parse_args()

    counter = HeuristicCounter()
    budget = BudgetManager(
        counter, Budget(num_ctx=args.num_ctx, reserve_out=args.num_ctx // 4)
    )
    ledger = Ledger(max_tokens=args.ledger_tokens)
    compactor = Compactor(ledger, budget, block_tokens=args.block_tokens, keep_messages=3)

    addresses = make_addresses(args.addresses)

    # Фаза 1: ввести все адреса (как обычные ходы)
    for path, symbol in addresses:
        msg = {
            "role": "user",
            "content": f"Работаем с файлом {path}, функция {symbol}",
        }
        compactor.ingest(msg, turn=ledger.current_turn + 1)

    after_ingest = len(ledger.all()) + len(ledger.cold)

    # Фаза 2: прогнать M компакций шумом
    history: list[dict] = []
    for c in range(args.compactions):
        for i in range(10):
            msg = {
                "role": "user",
                "content": f"шум шаг {c}.{i}: " + "данные " * 80,
            }
            history.append(msg)
            compactor.ingest(msg, turn=ledger.current_turn + 1)
        _, history, _ = compactor.compact(
            "system", history, turn=ledger.current_turn
        )

    # Фаза 3: проверить, сколько контрольных адресов находится
    found_paths = 0
    found_symbols = 0
    for path, symbol in addresses:
        if ledger.search(path):
            found_paths += 1
        if ledger.search(symbol):
            found_symbols += 1

    # Фаза 4: рестарт и повторная проверка
    store = Store(Path("kernel/bench_retention_ledger.json"))
    for f in ledger.all():
        store.append(f, turn=ledger.current_turn)
    store.save_snapshot(ledger)
    restored = store.load(max_tokens=args.ledger_tokens)

    after_restart_paths = sum(1 for p, _ in addresses if restored.search(p))
    after_restart_symbols = sum(1 for _, s in addresses if restored.search(s))

    # ВАЖНО: «находится поиском» ≠ «модель видит в промпте».
    # Холодный слой достаётся по адресу, но в блок не попадает.
    block = compactor.build_block()
    # С запросом: проверяем, возвращает ли ENRICH адрес в промпт.
    recall_hits = 0
    for path, symbol in addresses:
        q = path.rsplit("/", 1)[-1]
        enriched = compactor.build_block(query=q)
        if path in enriched:
            recall_hits += 1
    in_block = sum(1 for p, _ in addresses if p in block)
    hot_paths = sum(1 for p, _ in addresses if ledger.get("file", p) is not None)

    result = {
        "addresses": args.addresses,
        "compactions": args.compactions,
        "num_ctx": args.num_ctx,
        "ledger_tokens": args.ledger_tokens,
        "after_ingest_total": after_ingest,
        "hot_in_ledger_pct": round(100 * hot_paths / args.addresses, 1),
        "in_prompt_block_pct": round(100 * in_block / args.addresses, 1),
        "enrich_recall_pct": round(100 * recall_hits / args.addresses, 1),
        "searchable_pct": round(100 * found_paths / args.addresses, 1),
        "found_paths_pct": round(100 * found_paths / args.addresses, 1),
        "found_symbols_pct": round(100 * found_symbols / args.addresses, 1),
        "after_restart_paths_pct": round(100 * after_restart_paths / args.addresses, 1),
        "after_restart_symbols_pct": round(100 * after_restart_symbols / args.addresses, 1),
        "baseline_pct": 0.0,
        "note": "baseline = без памяти адрес уходит из окна после 1-й компакции",
    }

    Path(args.out).write_text(
        json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
