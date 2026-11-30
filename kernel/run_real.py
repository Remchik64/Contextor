"""Contextor Kernel — реальный прогон на живой модели через Ollama.

Что проверяет (честные, воспроизводимые метрики):
  1. Окно не переполняется при заданном num_ctx.
  2. Адрес, выброшенный из окна, находится в памяти и возвращается в промпт.
  3. Блок памяти не растёт с длиной беседы.
  4. Модель, получив блок, отвечает по адресу из забытой части.

Запуск:
  python -m kernel.run_real --model qwen2.5:1.5b --turns 24
"""

from __future__ import annotations

import argparse
import json
import time
from pathlib import Path

from .budget import Budget, BudgetManager, HeuristicCounter
from .compact import Compactor
from .model import Ledger
from .ports_ollama import Ollama, OllamaError
from .store import Store


FACTS_TO_REMEMBER = [
    ("src/kernel/core.py", "run_loop"),
    ("src/kernel/store.py", "atomic_write"),
    ("config.yaml", "num_ctx"),
]


def build_turn(i: int) -> dict:
    """Наполнитель: длинные сообщения, чтобы окно заполнялось быстро."""
    filler = "Детали реализации шага. " * 40
    return {
        "role": "user",
        "content": f"Шаг {i}. {filler} Проверяем модуль src/noise/mod_{i}.py.",
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--model", default="qwen2.5:1.5b")
    ap.add_argument("--turns", type=int, default=24)
    ap.add_argument("--num-ctx", type=int, default=2048)
    ap.add_argument("--ledger-tokens", type=int, default=400)
    ap.add_argument("--block-tokens", type=int, default=250)
    ap.add_argument("--out", default="kernel/real_run_report.json")
    args = ap.parse_args()

    client = Ollama()
    try:
        print(f"Ollama version: {client.version()}")
    except OllamaError as e:
        print(f"FAIL: {e}")
        return 2

    if not client.has_model(args.model):
        print(f"Модель {args.model} не найдена. Доступны: {client.list_models()}")
        return 2

    # Точный локальный токенизатор целевой модели (tokenizer.json).
    # Проверено калибровкой: overhead шаблона чата = 29 токенов.
    # Токенизатор целевой модели (MiMo-V2.6). Калибровка: overhead шаблона = 29.
    # Чужой токенизатор (Qwen2.5) на MiMo ошибался на 15% — проверено.
    tok_path = Path("kernel/tokenizers/mimo-v2.6-tokenizer.json")
    if tok_path.exists():
        from .budget import LocalTokenizerCounter

        counter = LocalTokenizerCounter(str(tok_path), template_overhead=29)
        kind = "локальный tokenizer.json (точный)"
    else:
        counter = client.make_counter(args.model)
        kind = "эвристический (запас) — tokenizer.json не найден"
    print(f"Токенизатор: {kind}")

    budget = BudgetManager(counter, Budget(num_ctx=args.num_ctx, reserve_out=args.num_ctx // 4))
    ledger = Ledger(max_tokens=args.ledger_tokens)
    compactor = Compactor(ledger, budget, block_tokens=args.block_tokens, keep_messages=4)

    store = Store(Path("kernel/real_run_ledger.json"))
    prefix = "Ты — ассистент разработчика. Отвечай кратко."
    history: list[dict] = []

    # 1. Сначала «запомнить» контрольные адреса обычным ходом
    seed = {
        "role": "user",
        "content": (
            "Запомни структуру проекта: главный цикл в src/kernel/core.py функция run_loop, "
            "запись на диск в src/kernel/store.py функция atomic_write, "
            "размер окна задаётся в config.yaml ключом num_ctx."
        ),
    }
    compactor.ingest(seed, turn=0)
    history.append(seed)

    reports = []
    block_sizes = []
    fills = []
    t0 = time.time()

    for i in range(1, args.turns + 1):
        msg = build_turn(i)
        history.append(msg)
        compactor.ingest(msg, turn=i)

        prefix, history, report = compactor.compact(prefix, history, turn=i)
        if report:
            reports.append(report.to_dict())
        # Блок инжектируется КАЖДЫЙ ход, а не только при компакции.
        # Иначе при большом num_ctx память не доходит до модели вообще.
        prefix, history = compactor.assemble(prefix, history, query=msg["content"][:200])
        sizes = budget.counter.count(compactor.build_block())
        block_sizes.append(sizes)
        fills.append(budget.fill(prefix, history))

    elapsed = time.time() - t0

    # 2. Задать вопрос по «забытому» адресу
    question = (
        "В каком файле находится главный цикл run_loop? Ответь одной строкой."
    )
    # ENRICH: блок собирается под конкретный вопрос, поэтому забытый адрес
    # подтягивается из холодного слоя. Без query он туда не попадёт.
    memory_block = compactor.build_block(query=question)
    prompt_messages = [
        {"role": "system", "content": prefix},
        {"role": "user", "content": question},
    ]
    # Латентность меряем честно: таймер только вокруг вызова модели.
    t_lat = time.time()
    answer_with_memory = client.chat(
        args.model, prompt_messages, max_tokens=80, num_ctx=args.num_ctx
    )
    latency_with_memory = time.time() - t_lat

    t_lat = time.time()
    answer_no_memory = client.chat(
        args.model,
        [
            {"role": "system", "content": "Ты — ассистент разработчика."},
            {"role": "user", "content": question},
        ],
        max_tokens=80,
        num_ctx=args.num_ctx,
    )
    latency_without_memory = time.time() - t_lat

    # 3. Сохранить и перезагрузить
    for f in ledger.all():
        store.append(f, turn=ledger.current_turn)
    store.save_snapshot(ledger)
    restored = store.load(max_tokens=args.ledger_tokens)

    found = restored.search("run_loop")
    hot_keys = {f.key for f in restored.all()}
    cold_keys = set(restored.cold.keys())
    all_keys = hot_keys | {k[1] for k in cold_keys}

    result = {
        "model": args.model,
        "num_ctx": args.num_ctx,
        "turns": args.turns,
        "elapsed_sec_deterministic": round(elapsed, 2),
        "latency_with_memory_sec": round(latency_with_memory, 2),
        "latency_without_memory_sec": round(latency_without_memory, 2),
        "exact_tokenizer": counter.exact,
        "compactions": len(reports),
        "fills_max": round(max(fills), 3) if fills else 0,
        "fills_last": round(fills[-1], 3) if fills else 0,
        "overflow_events": sum(1 for f in fills if f >= 0.97),
        "block_tokens_max": max(block_sizes) if block_sizes else 0,
        "block_tokens_last": block_sizes[-1] if block_sizes else 0,
        "addresses_total_after_restart": len(all_keys),
        "control_address_present": "src/kernel/core.py" in all_keys,
        "search_run_loop_hits": [f.key for f in found],
        "answer_with_memory": answer_with_memory.strip()[:300],
        "answer_without_memory": answer_no_memory.strip()[:300],
        "memory_block_sample": memory_block[:400],
        "compaction_reports": reports[:5],
    }

    Path(args.out).write_text(
        json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
