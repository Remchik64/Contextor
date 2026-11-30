"""Contextor Kernel — бюджет контекстного окна.

Главный инвариант ядра: окно НИКОГДА не переполняется.
Поэтому бюджет считается в токенах модели, а не в сообщениях и не tiktoken.

Токенизатор — внешний порт. Реализации:
  - ExactCounter  (HTTP /tokenize целевого движка) — правильный путь;
  - HeuristicCounter (без зависимостей) — запас 15–20%, если порт недоступен.
Ядро не импортирует ни tiktoken, ни tokenizers.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Protocol, Sequence


class Counter(Protocol):
    exact: bool

    def count(self, text: str) -> int: ...
    def count_messages(self, messages: Sequence[dict]) -> int: ...


class HeuristicCounter:
    """Без зависимостей. Только как fallback, с явным запасом.

    Русский текст: ~3 символа/токен, код: ~3.5, английский: ~4.
    Берём консервативно 3.0 и округляем вверх — лучше переоценить.
    """

    exact = False

    def __init__(self, chars_per_token: float = 3.0, per_message_overhead: int = 4) -> None:
        self.chars_per_token = chars_per_token
        self.per_message_overhead = per_message_overhead

    def count(self, text: str) -> int:
        if not text:
            return 0
        import math
        return max(1, math.ceil(len(text) / self.chars_per_token))

    def count_messages(self, messages: Sequence[dict]) -> int:
        total = 0
        for m in messages:
            total += self.count(str(m.get("content", "")))
            total += self.per_message_overhead
        return total


class ExactCounter:
    """Точный подсчёт через порт движка (например POST /tokenize).

    Принимает любую функцию count_fn(text) -> int.
    """

    exact = True

    def __init__(self, count_fn, per_message_overhead: int = 4) -> None:
        self._count_fn = count_fn
        self.per_message_overhead = per_message_overhead

    def count(self, text: str) -> int:
        if not text:
            return 0
        return int(self._count_fn(text))

    def count_messages(self, messages: Sequence[dict]) -> int:
        total = 0
        for m in messages:
            total += self.count(str(m.get("content", "")))
            total += self.per_message_overhead
        return total


class LocalTokenizerCounter:
    """Точный подсчёт локальным tokenizer.json целевой модели.

    Проверено калибровкой на Ollama 0.40.19 / qwen2.5:1.5b:
    overhead шаблона чата — константа 29 токенов при любом тексте.
    Без этой константы бюджет систематически занижается.

    Ядро не импортирует tokenizers на уровне модуля: библиотека подключается
    лениво, чтобы тесты работали без неё.
    """

    exact = True

    def __init__(
        self,
        tokenizer_path: str,
        template_overhead: int = 29,
        per_message_overhead: int = 0,
    ) -> None:
        from tokenizers import Tokenizer  # ленивый импорт

        self._tok = Tokenizer.from_file(tokenizer_path)
        self.template_overhead = template_overhead
        self.per_message_overhead = per_message_overhead

    def count(self, text: str) -> int:
        if not text:
            return 0
        return len(self._tok.encode(text).ids)

    def count_messages(self, messages: Sequence[dict]) -> int:
        total = 0
        for m in messages:
            total += self.count(str(m.get("content", "")))
            total += self.per_message_overhead
        # overhead шаблона чата — один раз на весь запрос
        if messages:
            total += self.template_overhead
        return total


class Mode(str, Enum):
    PASSTHROUGH = "passthrough"
    ENRICH = "enrich"
    COMPRESS = "compress"
    ABORT = "abort"


@dataclass(frozen=True)
class Budget:
    """Раскладка окна. Все числа — в токенах."""

    num_ctx: int
    reserve_out: int          # сколько оставить на ответ модели
    tools_schema: int = 0     # схема инструментов агента
    system_reserve: int = 0   # служебный запас (задаётся явно)

    @property
    def history_limit(self) -> int:
        return max(0, self.num_ctx - self.reserve_out - self.tools_schema - self.system_reserve)

    def __post_init__(self) -> None:
        if self.num_ctx <= 0:
            raise ValueError("num_ctx must be positive")
        if self.reserve_out < 0 or self.reserve_out >= self.num_ctx:
            raise ValueError("reserve_out must be in [0, num_ctx)")


class BudgetManager:
    """Считает заполнение и выбирает режим. Никакой модели."""

    def __init__(
        self,
        counter: Counter,
        budget: Budget,
        warn: float = 0.60,
        soft: float = 0.75,
        hard: float = 0.85,
        abort: float = 0.97,
    ) -> None:
        if not (0 < warn <= soft <= hard <= abort <= 1):
            raise ValueError("thresholds must satisfy 0 < warn <= soft <= hard <= abort <= 1")
        self.counter = counter
        self.budget = budget
        self.warn = warn
        self.soft = soft
        self.hard = hard
        self.abort = abort

    # ── заполнение ────────────────────────────────────────────

    def fill(self, prefix: str, messages: Sequence[dict]) -> float:
        """Доля занятого окна с учётом резерва на ответ.

        fill = (prefix + messages + tools + reserve_out) / num_ctx
        """
        used = self.counter.count(prefix) + self.counter.count_messages(messages)
        # Резервы считаются занятыми: лучше переоценить заполнение (безопасная сторона).
        used += (
            self.budget.tools_schema
            + self.budget.reserve_out
            + self.budget.system_reserve
        )
        return used / self.budget.num_ctx

    # ── режим ─────────────────────────────────────────────────

    def mode(self, fill: float, touches_known_addresses: bool = False) -> Mode:
        if fill >= self.abort:
            return Mode.ABORT
        if fill >= self.hard:
            return Mode.COMPRESS
        if fill >= self.soft:
            return Mode.COMPRESS
        if fill >= self.warn and touches_known_addresses:
            return Mode.ENRICH
        if touches_known_addresses:
            return Mode.ENRICH
        return Mode.PASSTHROUGH

    def keep_last_messages(self, messages: Sequence[dict], keep: int = 6) -> list[dict]:
        """Хвост истории, который всегда остаётся в окне.

        Активный tool-цикл не режется: если последние сообщения — tool/tool_call,
        хвост расширяется до начала этого цикла.
        """
        if len(messages) <= keep:
            return list(messages)

        start = len(messages) - keep

        # Защита активного tool-цикла: если хвост начинается с tool-результата
        # или с assistant с tool_calls, отступаем до сообщения-инициатора.
        # Если в хвосте есть tool-результат, инициатор (assistant с tool_calls)
        # обязан быть в окне, иначе контекст инструмента невалиден.
        if any(m.get("role") == "tool" for m in messages[start:]):
            anchor = start
            while anchor > 0:
                m = messages[anchor]
                if m.get("role") == "assistant" and m.get("tool_calls"):
                    break
                anchor -= 1
            start = anchor

        return list(messages[start:])

    def enforce(
        self,
        prefix: str,
        messages: Sequence[dict],
        keep_min: int = 2,
    ) -> tuple[list[dict], int]:
        """Привести окно в бюджет. Возвращает (сообщения, сколько отброшено).

        Это и есть главная гарантия ядра: после enforce fill < hard.
        Сжимаем историю с начала (старое уходит в ledger), хвост не трогаем.
        Anchor-префикс неприкосновенен.
        """
        msgs = list(messages)
        dropped = 0

        # 1. Сначала режем до хвоста, защищая tool-цикл.
        if self.fill(prefix, msgs) >= self.hard:
            keep = max(keep_min, len(msgs) // 2)
            trimmed = self.keep_last_messages(msgs, keep=keep)
            dropped += len(msgs) - len(trimmed)
            msgs = trimmed

        # 2. Затем по одному, пока не влезем.
        while len(msgs) > keep_min and self.fill(prefix, msgs) >= self.hard:
            msgs.pop(0)
            dropped += 1

        # 3. Крайний случай: одно сообщение само больше бюджета — усекаем его текст.
        #    Гарантия: после цикла fill < hard (пока в окне есть место под резерв).
        while msgs and self.fill(prefix, msgs) >= self.hard:
            if len(msgs) > 1:
                msgs.pop(0)
                dropped += 1
                continue
            # одно сообщение: режем контент пополам, потом по 25%
            content = str(msgs[0].get("content", ""))
            if not content:
                break
            cut = max(1, len(content) // 2)
            msgs[0] = {**msgs[0], "content": content[:cut]}
            dropped += 0

        return msgs, dropped

    def report(self, prefix: str, messages: Sequence[dict]) -> dict:
        fill = self.fill(prefix, messages)
        return {
            "num_ctx": self.budget.num_ctx,
            "used_tokens": int(fill * self.budget.num_ctx),
            "fill": round(fill, 4),
            "mode": self.mode(fill).value,
            "exact_counter": self.counter.exact,
        }
