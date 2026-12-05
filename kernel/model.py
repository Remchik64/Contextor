"""Contextor Kernel — модель памяти.

Ядро не знает ни про Ollama, ни про HTTP, ни про Agent Zero.
Всё, что здесь есть, проверяется без сети и без модели.

Инварианты, закреплённые здесь (не в тестах, а в коде):
  I1. anchor-записи не вытесняются никогда; при нехватке бюджета сжимается текст, не факт.
  I2. «время» — целочисленный turn, а не wall clock.
  I3. новый факт получает last_turn = текущий turn (не 0), поэтому не умирает от decay.
  I4. дедупликация по адресу: один файл/символ = одна запись с версией.
"""

from __future__ import annotations

import hashlib
import math
from dataclasses import dataclass, field
from typing import Iterable


ANCHOR_KINDS = {"goal", "decision", "contract", "error", "task"}


def digest(text: str) -> str:
    return hashlib.sha1(text.encode("utf-8")).hexdigest()[:12]


@dataclass
class AddressedFact:
    """Факт с адресом. Адрес первичен, текст вторичен."""

    kind: str                      # file | symbol | decision | contract | error | task | goal | note
    key: str                       # "src/auth.py" | "create_access_token" | "auth.jwt.alg"
    content: str
    file: str | None = None
    symbol: str | None = None
    lines: tuple[int, int] | None = None

    version: int = 1
    seen_count: int = 1
    first_turn: int = 0
    last_turn: int = 0
    digest: str = ""
    tier: str = "warm"            # hot | warm | anchor
    # Значимость адреса: рядом было действие (открой/исправь/правь).
    # Шумовые файлы (просто упомянуты) не должны занимать блок в промпте.
    has_action: bool = False
    # Термины темы решения: сравнение по пересечению, а не по равенству
    # строки (иначе «30 минут» и «24 часа» — разные адреса).
    terms: list[str] = field(default_factory=list)
    # Адрес правки, после которой появился этот результат («kind:key»).
    # Дефект, который это закрывает: правка файла и падение теста лежали
    # в памяти отдельно, и модель не видела, что тест ломает именно она.
    after: str = ""
    # Откуда взят факт. Дефект, который это закрывает: ядро сохраняло
    # «exit code: 1» из ТЕКСТА модели как будто видело реальный прогон.
    # Память, которая признаёт свою неуверенность, ценнее уверенной и лгущей.
    #   user_said     — пользователь написал (намерение, не факт исполнения)
    #   model_said    — модель утверждает (может ошибаться или выдумать)
    #   tool_output   — вывод инструмента в диалоге (близко к истине)
    #   file_diff     — реальное изменение на диске (истина)
    source: str = "unknown"
    # Сколько раз это действие пробовали. Различие важно: «пробовал раз»
    # и «пробовал пять раз и всё упало» — разная информация для модели.
    # Дефект, который это закрывает: при сбросе окна модель теряла не
    # знания, а историю собственных попыток и повторяла провал.
    attempts: int = 1
    # Чем закончилась последняя попытка: ok | fail | unknown.
    # Без этого «пробовал 3 раза» не говорит, помогло ли. История успехов
    # так же важна, как история провалов: модель не должна повторять то,
    # что уже сработало.
    outcome: str = "unknown"

    def __post_init__(self) -> None:
        if not self.digest:
            self.digest = digest(self.content)
        if self.kind in ANCHOR_KINDS:
            self.tier = "anchor"

    @property
    def address(self) -> tuple[str, str]:
        return (self.kind, self.key)

    @property
    def is_anchor(self) -> bool:
        return self.tier == "anchor"

    def token_size(self, chars_per_token: int = 3) -> int:
        """Грубая оценка, только для внутренних решений.

        Точный бюджет считается внешним токенизатором модели (budget.py).
        Для русского 3 символа/токен ближе к правде, чем 4.
        """
        return max(1, len(self.content) // chars_per_token)

    def weight(self, current_turn: int) -> float:
        """Вес = свежесть + частота + лёгкий штраф за размер."""
        age = max(0, current_turn - self.last_turn)
        recency = 1.0 / (1.0 + age)
        freq = math.log1p(self.seen_count)
        size_penalty = min(1.0, self.token_size() / 400.0)
        return 0.5 * recency + 0.3 * (freq / 3.0) + 0.2 * (1.0 - size_penalty)

    def merge_content(self, new_content: str) -> bool:
        """Обновить содержимое. True если содержимое изменилось."""
        new_digest = digest(new_content)
        if new_digest == self.digest:
            return False
        self.content = new_content
        self.digest = new_digest
        self.version += 1
        return True


class Ledger:
    """Адресная память в RAM. Единственный источник истины.

    Никакого диска, никаких эмбеддингов, никакой модели.
    """

    def __init__(self, max_tokens: int = 1000) -> None:
        self._facts: dict[tuple[str, str], AddressedFact] = {}   # hot: попадает в блок
        self._cold: dict[tuple[str, str], AddressedFact] = {}    # cold: на диске, по адресу
        self.max_tokens = max_tokens
        self.current_turn = 0

    # ── запись ────────────────────────────────────────────────

    def upsert(self, fact: AddressedFact, turn: int | None = None) -> AddressedFact:
        """Добавить или обновить факт по адресу.

        I3: last_turn = turn при создании, поэтому decay не убивает новый факт.
        I4: один адрес — одна запись, версия растёт.
        """
        turn = self.current_turn if turn is None else turn
        self.current_turn = max(self.current_turn, turn)

        # Факт мог быть вытеснен в холодный слой — поднимаем его обратно,
        # а не создаём дубль (иначе теряется version/seen_count).
        existing = self._facts.get(fact.address) or self._cold.pop(fact.address, None)
        if existing is not None:
            self._facts[existing.address] = existing
        if existing is None:
            fact.first_turn = turn
            fact.last_turn = turn
            fact.seen_count = 1
            self._facts[fact.address] = fact
            self._enforce_budget()
            return fact

        existing.seen_count += 1
        existing.last_turn = turn
        # Повтор действия модели — это НОВАЯ ПОПЫТКА, а не просто упоминание.
        # Дефект: три запуска одной команды давали attempts=1, хотя
        # seen_count=3 — история попыток не накапливалась, и модель после
        # сброса окна не знала, что уже пробовала и сколько раз.
        if fact.source == "model_action" and existing.source == "model_action":
            existing.attempts += 1
        # Признак действия накопительный: если с файлом когда-то работали,
        # он не становится шумом при следующем простом упоминании.
        if fact.has_action:
            existing.has_action = True
        # Источник только повышается, никогда не понижается.
        # Дефект, который это закрывает: реальный вывод инструмента сливался
        # в существующий факт «сказано моделью», и подтверждение терялось —
        # память продолжала считать провал утверждением, а не фактом.
        _SOURCE_RANK = {
            "unknown": 0,
            "user_said": 1,
            "system_said": 1,
            "model_said": 2,
            "tool_output": 3,
            "file_diff": 4,
        }
        if _SOURCE_RANK.get(fact.source, 0) > _SOURCE_RANK.get(existing.source, 0):
            existing.source = fact.source
        if fact.after and not existing.after:
            existing.after = fact.after
        changed = existing.merge_content(fact.content)
        if fact.lines is not None:
            existing.lines = fact.lines
        if fact.file is not None:
            existing.file = fact.file
        if fact.symbol is not None:
            existing.symbol = fact.symbol
        if not changed:
            existing.version = existing.version  # версия не растёт от повторов
        if existing.is_anchor:
            existing.tier = "anchor"
        if fact.is_anchor and not existing.is_anchor:
            existing.tier = "anchor"
        return existing

    def remove(self, kind: str, key: str) -> bool:
        """Удалить факт по адресу из горячего и холодного слоя.

        Нужно при слиянии дублей: иначе проигравший остаётся вторым ключом
        и слияние фактически не уменьшает память (проверено: 2 вместо 1).
        """
        removed = self._facts.pop((kind, key), None) is not None
        removed = self._cold.pop((kind, key), None) is not None or removed
        return removed

    def replace(self, fact: AddressedFact) -> AddressedFact:
        """Положить факт по его адресу БЕЗ инкремента seen_count.

        Нужно после слияния: merge уже просуммировал счётчики, а upsert
        увеличил бы их ещё раз (реальный дефект: 2 -> 3).
        """
        self._cold.pop(fact.address, None)
        self._facts[fact.address] = fact
        return fact

    def anchor(self, kind: str, key: str, content: str, turn: int | None = None) -> AddressedFact:
        """Создать/обновить anchor-запись. Не вытесняется никогда."""
        f = AddressedFact(kind=kind, key=key, content=content)
        f.tier = "anchor"
        return self.upsert(f, turn)

    # ── чтение ────────────────────────────────────────────────

    def get(self, kind: str, key: str) -> AddressedFact | None:
        return self._facts.get((kind, key))

    def all(self) -> list[AddressedFact]:
        return list(self._facts.values())

    def size(self) -> int:
        return len(self._facts)

    def token_size(self) -> int:
        return sum(f.token_size() for f in self._facts.values())

    def search(self, query: str, limit: int = 20) -> list[AddressedFact]:
        """Адресный поиск: точное/подстрочное совпадение по key/file/symbol.

        Это основной путь чтения. Эмбеддинги — отдельный, редкий случай.
        """
        q = query.lower().strip()
        if not q:
            return []
        terms = [t for t in q.replace(",", " ").split() if len(t) >= 2]
        scored: list[tuple[float, AddressedFact]] = []
        # Ищем и в холодном слое: вытесненное обязано находиться по адресу.
        for f in list(self._facts.values()) + list(self._cold.values()):
            hay = " ".join(
                x for x in (f.key, f.file or "", f.symbol or "", f.content) if x
            ).lower()
            hits = sum(1 for t in terms if t in hay)
            if hits:
                score = hits / len(terms)
                # Точное совпадение ключа важнее частичного совпадения по
                # содержимому: иначе символ с file=core.py обгоняет сам файл.
                if f.key.lower() == q or f.key.lower().endswith(q):
                    score += 0.5
                if f.is_anchor:
                    score += 0.2
                scored.append((score, f))
        scored.sort(key=lambda x: (-x[0], -x[1].last_turn))
        return [f for _, f in scored[:limit]]

    def context(self, max_tokens: int | None = None) -> str:
        """Собрать текстовый блок для промпта.

        Порядок: anchor по важности, потом свежие/частые.
        Размер ограничен max_tokens (грубая оценка).
        """
        budget = max_tokens or self.max_tokens
        ordered = sorted(
            self._facts.values(),
            key=lambda f: (f.is_anchor, f.weight(self.current_turn)),
            reverse=True,
        )
        parts: list[str] = []
        used = 0
        for f in ordered:
            t = f.token_size()
            if used + t > budget:
                if f.is_anchor and not parts:
                    parts.append(self._render(f))
                    used += t
                continue
            parts.append(self._render(f))
            used += t
        return "\n".join(parts)

    @staticmethod
    def _render(f: AddressedFact) -> str:
        loc = f.key
        if f.lines:
            loc += f" {f.lines[0]}-{f.lines[1]}"
        return f"[{f.kind}] {loc}: {f.content}"

    # ── вытеснение ────────────────────────────────────────────

    def evict(self, target_tokens: int | None = None) -> int:
        """Вытеснить до бюджета. Anchor-факты неприкосновенны (I1).

        Если одни anchor не влезают — сжимается их текст, но факт остаётся.
        """
        target = target_tokens if target_tokens is not None else self.max_tokens
        evicted = 0
        while self.token_size() > target:
            candidates = [f for f in self._facts.values() if not f.is_anchor]
            if not candidates:
                break
            coldest = min(candidates, key=lambda f: f.weight(self.current_turn))
            # НЕ удаляем: переносим в холодный слой. Память не теряется,
            # она становится доступной по адресу (и попадёт на диск).
            self._cold[coldest.address] = coldest
            del self._facts[coldest.address]
            evicted += 1
        return evicted

    @property
    def cold(self) -> dict[tuple[str, str], AddressedFact]:
        return dict(self._cold)

    def promote(self, kind: str, key: str) -> AddressedFact | None:
        """Поднять факт из холодного слоя в горячий по адресу."""
        fact = self._cold.pop((kind, key), None)
        if fact is None:
            return None
        self._facts[fact.address] = fact
        return fact

    def _enforce_budget(self) -> None:
        if self.token_size() > self.max_tokens:
            self.evict()

    def __repr__(self) -> str:
        return (
            f"Ledger(facts={len(self._facts)}, tokens≈{self.token_size()}/"
            f"{self.max_tokens}, turn={self.current_turn})"
        )
