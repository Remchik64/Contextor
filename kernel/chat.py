"""Contextor Kernel — чат поверх ядра.

Это ТОНКАЯ обёртка. Ядро не генерирует ответ и не знает про чат.
Чат владеет историей сообщений, ядро владеет памятью — это разные вещи.

Цикл одного хода:
  1. ingest(query)          — детерминированно, мс
  2. compact()              — только при переполнении
  3. assemble()             — блок памяти в системный префикс
  4. генератор отвечает     — единственный вызов, который видит пользователь
  5. ingest(reply)          — ответ тоже становится памятью
  6. save_snapshot()        — переживает рестарт

Запуск:
  python -m kernel.chat --model mimo-v2.6:9b --num-ctx 2048
"""

from __future__ import annotations

import argparse
import json
import time
from pathlib import Path

from .backend import BackendError, detect_backend
from .budget import Budget, BudgetManager
from .compact import Compactor
from .dedup import Deduplicator
from .model import Ledger
from .ports_ollama import Ollama
from .recall import HybridRecall
from .store import Store
from .summarize import Summarizer
from .verifier import Verifier

SYSTEM = (
    "Ты — Contextor, ассистент разработчика с долговременной памятью.\n"
    "Отвечай кратко и по делу. Если память содержит адрес — используй его."
)


class ChatSession:
    """Один чат: история + ядро. Ядро не знает, что это чат."""

    def __init__(
        self,
        model: str,
        num_ctx: int = 2048,
        ledger_tokens: int = 500,
        block_tokens: int = 300,
        storage: str = "kernel/chat_ledger.json",
        prefer_backend: str | None = None,
        backend_url: str | None = None,
    ) -> None:
        # A1: бэкенд выбирается по доступным движкам, а не вслепую.
        # llama.cpp точнее (свой /tokenize), поэтому он первый кандидат.
        kwargs = {"model": model, "prefer": prefer_backend}
        if backend_url:
            kw = "llamacpp_url" if prefer_backend == "llamacpp" else "ollama_url"
            kwargs[kw] = backend_url
        self.client = detect_backend(**kwargs)
        self.model = model
        self.num_ctx = num_ctx
        self.counter = self.client.counter

        self.budget = BudgetManager(
            self.counter, Budget(num_ctx=num_ctx, reserve_out=num_ctx // 4)
        )
        self.store = Store(Path(storage))
        self.ledger = self.store.load(max_tokens=ledger_tokens)

        def llm(prompt: str) -> str:
            # Модель уже внутри бэкенда: контракт не требует её передавать.
            return self.client.chat(
                [{"role": "user", "content": prompt}],
                max_tokens=250, temperature=0.1,
            )

        # Эмбеддинги для поиска по смыслу и дедупликации.
        # Берём из Ollama независимо от выбранного движка: генератор может
        # быть llama.cpp, а эмбеддер всё равно живёт в Ollama.
        # Без Ollama embedder отдаёт None — ядро работает на лексике.
        try:
            self.embedder = Ollama().make_embedder("nomic-embed-text")
        except Exception:
            self.embedder = lambda _t: None

        self.recall = HybridRecall(embed=self.embedder)

        self.compactor = Compactor(
            self.ledger,
            self.budget,
            block_tokens=block_tokens,
            keep_messages=4,
            verifier=Verifier(llm),
            dedup=Deduplicator(self.embedder),
            summarizer=Summarizer(llm, max_words=60),
            recall=self.recall,
        )

        self.prefix = SYSTEM
        self.history: list[dict] = []
        self.turn = self.ledger.current_turn
        self.compactions = 0

    # ── заполнение окна ─────────────────────────────────────

    def window(self) -> dict:
        """Сколько места занято и сколько осталось — простыми числами.

        Считается токенизатором целевой модели, а не «на глаз».
        """
        prefix, messages = self.compactor.assemble(
            self.prefix, self.history, query=None
        )
        block = self.compactor.build_block()
        block_tokens = self.counter.count(block) if block else 0
        history_tokens = self.counter.count_messages(messages)
        system_tokens = max(0, self.counter.count(prefix) - block_tokens)
        used = system_tokens + history_tokens + block_tokens
        reserve = self.budget.budget.reserve_out
        limit = self.budget.budget.num_ctx
        fill = self.budget.fill(prefix, messages)
        return {
            "used_tokens": used,
            "history_tokens": history_tokens,
            "block_tokens": block_tokens,
            "system_tokens": system_tokens,
            "limit_tokens": limit,
            "reserve_tokens": reserve,
            "free_tokens": max(0, limit - used - reserve),
            "fill": round(fill, 3),
            "messages": len(messages),
            "will_compact_at": self.budget.hard,
        }

    def compact_now(self) -> dict:
        """Сжать разговор принудительно, не дожидаясь заполнения."""
        before = self.window()
        self.prefix, self.history, report = self.compactor.compact(
            self.prefix, self.history, turn=self.turn, force=True
        )
        if report is not None:
            self.compactions += 1
        after = self.window()
        self.store.save_snapshot(self.ledger)
        return {
            "happened": report is not None,
            "before": before,
            "after": after,
            "summary_created": report is not None,
        }

    # ── один ход ────────────────────────────────────────────

    def send(self, query: str) -> tuple[str, dict]:
        self.turn += 1
        t0 = time.time()

        # 1. Память: разбор запроса
        user_msg = {"role": "user", "content": query}
        self.compactor.ingest(user_msg, turn=self.turn)
        self.history.append(user_msg)

        # 2. Сжатие, если окно переполнено
        self.prefix, self.history, report = self.compactor.compact(
            self.prefix, self.history, turn=self.turn
        )

        # 3. Сборка промпта: блок памяти каждый ход
        prefix, messages = self.compactor.assemble(
            self.prefix, self.history, query=query[:200]
        )

        # 4. Генерация — единственный вызов, видимый пользователю
        t_gen = time.time()
        reply = self.client.chat(
            [{"role": "system", "content": prefix}] + messages,
            max_tokens=800,
            num_ctx=self.num_ctx,
            temperature=0.7,
        )
        gen_sec = time.time() - t_gen

        # 5. Ответ тоже становится памятью
        assistant_msg = {"role": "assistant", "content": reply}
        self.history.append(assistant_msg)
        self.compactor.ingest(assistant_msg, turn=self.turn)

        # 6. Персистентность
        for f in self.ledger.all():
            self.store.append(f, turn=self.turn)
        self.store.save_snapshot(self.ledger)

        stats = {
            "turn": self.turn,
            "elapsed_sec": round(time.time() - t0, 2),
            "generation_sec": round(gen_sec, 2),
            "compacted": report is not None,
            "fill": round(self.budget.fill(prefix, messages), 3),
            "ledger_hot": self.ledger.size(),
            "ledger_cold": len(self.ledger.cold),
            "block_tokens": self.counter.count(self.compactor.build_block()),
            "history_messages": len(self.history),
        }
        return reply, stats


# ── CLI ─────────────────────────────────────────────────────

def main() -> int:
    ap = argparse.ArgumentParser(description="Contextor chat поверх ядра")
    ap.add_argument("--model", default="mimo-v2.6:9b")
    ap.add_argument("--num-ctx", type=int, default=2048)
    ap.add_argument("--session", default="kernel/chat_ledger.json")
    ap.add_argument(
        "--backend",
        choices=["ollama", "llamacpp"],
        default=None,
        help="движок; по умолчанию выбирается автоматически",
    )
    ap.add_argument(
        "--url",
        default=None,
        help="адрес движка, напр. http://192.168.65.254:8090",
    )
    args = ap.parse_args()

    # Проверка должна идти по тому же адресу, что и сессия,
    # иначе CLI печатает дефолтный 127.0.0.1 вместо реального движка.
    probe_kwargs = {"model": args.model, "prefer": args.backend}
    if args.url:
        probe_kwargs[
            "llamacpp_url" if args.backend == "llamacpp" else "ollama_url"
        ] = args.url
    try:
        client = detect_backend(**probe_kwargs)
    except BackendError as e:
        print(f"движок недоступен: {e}")
        return 2

    info = client.info()
    if hasattr(client, "has_model") and not client.has_model(args.model):
        print(f"модель {args.model} не найдена в {info.name}")
        return 2
    print(f"движок: {info.name} ({info.base_url}), точный счётчик: {info.exact_tokens}")

    chat = ChatSession(
        args.model,
        args.num_ctx,
        storage=args.session,
        prefer_backend=args.backend,
        backend_url=args.url,
    )

    print(f"Contextor chat  |  модель: {args.model}  |  num_ctx: {args.num_ctx}")
    print(f"память: {chat.ledger.size()} фактов, ход: {chat.turn}")
    print("выход: /exit   статистика: /stats   сброс истории: /clear\n")

    while True:
        try:
            query = input("> ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            break

        if not query:
            continue
        if query in ("/exit", "/quit"):
            break
        if query == "/stats":
            print(json.dumps(chat.compactor.summarizer.stats() if chat.compactor.summarizer else {}, indent=1))
            print(f"ledger: hot={chat.ledger.size()} cold={len(chat.ledger.cold)}")
            continue
        if query == "/clear":
            chat.history = []
            print("[история очищена, память сохранена]")
            continue

        try:
            reply, st = chat.send(query)
        except Exception as e:
            print(f"[ошибка]: {e}")
            continue

        print(f"\n{reply}\n")
        print(
            f"  [{st['elapsed_sec']}s, генерация {st['generation_sec']}s, "
            f"fill={st['fill']}, блок={st['block_tokens']}т, "
            f"память={st['ledger_hot']}+{st['ledger_cold']}с"
            + (", СЖАТИЕ" if st["compacted"] else "")
            + "]"
        )

    print("сессия сохранена")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
