"""Contextor Kernel — длинный прогон (100+ ходов).

Отвечает на вопрос, который не проверить на 20 ходах:
держится ли нить на реальной длине.

Метрики:
  L1. Размер блока памяти по ходам (не должен расти).
  L2. Компакций и переполнений.
  L3. Удержание контрольных адресов из первых ходов.
  L4. Стоимость (секунды) детерминированной части.

Запуск:
  python -m kernel.run_long --turns 120 --num-ctx 2048
"""

from __future__ import annotations

import argparse
import json
import time
from pathlib import Path

from .budget import Budget, BudgetManager, LocalTokenizerCounter
from .compact import Compactor
from .model import Ledger
from .ports_ollama import Ollama, OllamaError
from .store import Store
from .verifier import Verifier
from .dedup import Deduplicator
from .summarize import Summarizer


# Контрольные адреса: вводятся в самом начале, проверяются в конце.
CONTROL = [
    ("src/kernel/core.py", "run_loop"),
    ("src/kernel/store.py", "atomic_write"),
    ("config.yaml", "num_ctx"),
    ("src/kernel/ledger.py", "upsert"),
]


def make_turn(i: int) -> dict:
    """Разные по содержанию ходы, чтобы не было ложной компрессии."""
    filler = (f"Детали шага {i}: " * 30)
    return {
        "role": "user",
        "content": f"Шаг {i}. {filler} Проверяем модуль src/work/mod_{i}.py",
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--model", default="mimo-v2.6:9b")
    ap.add_argument("--turns", type=int, default=120)
    ap.add_argument("--num-ctx", type=int, default=2048)
    ap.add_argument("--ledger-tokens", type=int, default=500)
    ap.add_argument("--block-tokens", type=int, default=300)
    ap.add_argument("--out", default="kernel/long_run_report.json")
    args = ap.parse_args()

    client = Ollama()
    try:
        client.version()
        if not client.has_model(args.model):
            print(f"Модель {args.model} не найдена")
            return 2
    except OllamaError as e:
        print(f"FAIL: {e}")
        return 2

    tok = Path("kernel/tokenizers/mimo-v2.6-tokenizer.json")
    counter = (
        LocalTokenizerCounter(str(tok), template_overhead=29)
        if tok.exists()
        else client.make_counter(args.model)
    )

    def llm(prompt: str) -> str:
        return client.chat(
            args.model, [{"role": "user", "content": prompt}],
            max_tokens=250, num_ctx=4096, temperature=0.2,
        )

    budget = BudgetManager(counter, Budget(num_ctx=args.num_ctx, reserve_out=args.num_ctx // 4))
    ledger = Ledger(max_tokens=args.ledger_tokens)
    compactor = Compactor(
        ledger, budget,
        block_tokens=args.block_tokens,
        keep_messages=4,
        verifier=Verifier(llm),
        dedup=Deduplicator(lambda t: None),   # без сети: дедуп выключен
        summarizer=Summarizer(llm, max_words=60),
    )

    # Фаза 1: контрольные адреса в начале
    seed = {
        "role": "user",
        "content": "Запомни структуру: " + "; ".join(
            f"{p} функция {s}" for p, s in CONTROL
        ),
    }
    compactor.ingest(seed, turn=0)
    history = [seed]

    prefix = "Ты — ассистент разработчика. Отвечай кратко."
    block_sizes: list[int] = []
    fills: list[float] = []
    compactions = 0
    t0 = time.time()

    for i in range(1, args.turns + 1):
        msg = make_turn(i)
        history.append(msg)
        compactor.ingest(msg, turn=i)

        prefix, history, report = compactor.compact(prefix, history, turn=i)
        if report:
            compactions += 1
        prefix, history = compactor.assemble(prefix, history, query=msg["content"][:150])

        block_sizes.append(counter.count(compactor.build_block()))
        fills.append(budget.fill(prefix, history))

    elapsed = time.time() - t0

    # Фаза 2: проверка удержания
    retained = {}
    for path, symbol in CONTROL:
        hits_path = ledger.search(path)
        hits_sym = ledger.search(symbol)
        retained[path] = bool(hits_path or hits_sym)

    # Фаза 3: рестарт
    store = Store(Path("kernel/long_run_ledger.json"))
    for f in ledger.all():
        store.append(f, turn=ledger.current_turn)
    store.save_snapshot(ledger)
    restored = store.load(max_tokens=args.ledger_tokens)
    retained_after = {p: bool(restored.search(p)) for p, _ in CONTROL}

    # Фаза 4: вопрос к модели по забытому адресу
    question = "В каком файле функция atomic_write? Ответь одной строкой."
    block = compactor.build_block(query=question)
    prefix_q = f"Ты — ассистент разработчика.\n\n{block}" if block else "Ты — ассистент разработчика."
    answer = client.chat(
        args.model,
        [{"role": "system", "content": prefix_q}, {"role": "user", "content": question}],
        max_tokens=60, num_ctx=4096,
    )

    half = len(block_sizes) // 2
    result = {
        "model": args.model,
        "turns": args.turns,
        "num_ctx": args.num_ctx,
        "elapsed_deterministic_sec": round(elapsed, 1),
        "compactions": compactions,
        "overflow_events": sum(1 for f in fills if f >= 0.97),
        "fill_max": round(max(fills), 3),
        "fill_last": round(fills[-1], 3),
        "block_tokens_first_half_max": max(block_sizes[:half]) if half else 0,
        "block_tokens_second_half_max": max(block_sizes[half:]) if half else 0,
        "block_tokens_last": block_sizes[-1],
        "ledger_size": ledger.size(),
        "ledger_cold": len(ledger.cold),
        "retention_before_restart": retained,
        "retention_after_restart": retained_after,
        "retention_pct": round(100 * sum(retained.values()) / len(CONTROL), 1),
        "answer_about_forgotten": answer.strip()[:200],
        "summaries_created": compactor.summaries_created,
        "verifier_conflicts": compactor.verified_conflicts,
        "summarizer_stats": compactor.summarizer.stats() if compactor.summarizer else {},
    }

    Path(args.out).write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
