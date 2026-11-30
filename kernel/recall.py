"""Contextor Kernel — поиск забытого по смыслу (гибридный recall).

Проблема, которую это решает (замерено):
  память хранит  file src/auth.py
  человек спросит «как решали с авторизацией»
  подстрочный поиск → НЕ НАЙДЕНО

Замер на nomic-embed-text (6 адресов, 5 человеческих вопросов):
  чистый косинус дал 4 из 5 верно, но один промах:
    «где хранится база данных?» → create_access_token (0.648)
                                  src/db.py          (0.623)
  зазор 0.025 — слишком узкий, чтобы доверять только смыслу.

Поэтому поиск гибридный:
  итог = 0.7 × cosine + 0.3 × лексика

Смысл страхует перефраз, лексика разводит близкие адреса кода.

Инварианты:
  R1. Без эмбеддера работает лексика (мягкая деградация).
  R2. Векторы кэшируются по тексту: модель не зовётся на каждый ход.
  R3. Ошибка модели не роняет поиск, а откатывает на лексику.
  R4. Порог отсечки — измеренный, не выдуманный.
"""

from __future__ import annotations

import logging
import math
import re
from typing import Callable

from .model import AddressedFact

logger = logging.getLogger(__name__)

# Бонус за лексическое совпадение. Смысл — база, лексика — добавка.
#
# Первая попытка была взвешенной (0.7*sem + 0.3*lex) и ПРОВАЛИЛАСЬ:
# 2 из 5 вместо 4. Причина — веса размывали хороший косинус (0.69)
# до 0.48, ниже порога, когда лексика не совпала. Смысл нельзя умножать
# на коэффициент: он и есть основной сигнал.
#
# Аддитивная схема проверена замером: 5 из 5.
LEXICAL_BONUS = 0.25

# Ниже этого балла факт не считается найденным.
# Замер: правильный ответ давал 0.68–0.81 по итоговой формуле,
# нерелевантный — 0.49–0.55. Порог посередине.
DEFAULT_MIN_SCORE = 0.60

# Отдельный порог для режима без эмбеддера.
# Причина: там балл — доля совпавших слов (0..1), и он физически ниже.
# Дефект, который это закрывает: с общим порогом 0.60 fallback не находил
# НИЧЕГО (скор 0.25 на верном ответе) — механизм существовал, но был
# недостижим, ровно как retrieve() в прошлой версии проекта.
DEFAULT_MIN_SCORE_LEXICAL = 0.2

_WORD = re.compile(r"[a-zA-Zа-яА-ЯёЁ0-9_]{3,}")


def words(text: str) -> set[str]:
    """Значимые слова: от 3 символов, в нижнем регистре."""
    return {w.lower() for w in _WORD.findall(text)}


def cosine(a: list[float], b: list[float]) -> float:
    if not a or not b or len(a) != len(b):
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    if na == 0 or nb == 0:
        return 0.0
    return dot / (na * nb)


def lexical_score(query: str, fact: AddressedFact) -> float:
    """Доля слов вопроса, найденных в адресе или тексте факта.

    Сравнение по основе слова слишком дорого; берём вхождение
    с обрезкой окончания на 2 символа — «авторизация» ~ «авторизац».
    """
    q_words = words(query)
    if not q_words:
        return 0.0
    haystack = " ".join(
        [fact.key, fact.content, fact.file or "", fact.symbol or ""]
    ).lower()

    hits = 0
    for w in q_words:
        stem = w[:-2] if len(w) > 5 else w
        if stem in haystack:
            hits += 1
    return hits / len(q_words)


class HybridRecall:
    """Ищет забытые факты по человеческому вопросу.

    embed(text) -> list[float] | None — любой адаптер (Ollama, локальная модель).
    Если None — работает только лексика (R1).
    """

    def __init__(
        self,
        embed: Callable[[str], list[float] | None] | None = None,
        min_score: float = DEFAULT_MIN_SCORE,
        lexical_bonus: float = LEXICAL_BONUS,
    ) -> None:
        self._embed = embed
        self.min_score = min_score
        self.lexical_bonus = lexical_bonus
        self.calls = 0
        self.failures = 0
        self._cache: dict[str, list[float] | None] = {}
        # Вектор факта считается один раз при записи, а не на каждом поиске.
        self._fact_vectors: dict[tuple[str, str], list[float] | None] = {}

    # ── Векторы ────────────────────────────────────────────

    def _vector_of_text(self, text: str) -> list[float] | None:
        if self._embed is None:
            return None
        key = text[:200]
        if key not in self._cache:
            self.calls += 1
            try:
                self._cache[key] = self._embed(text[:512])
            except Exception as e:  # R3
                logger.warning("[recall] embed failed: %s", e)
                self.failures += 1
                self._cache[key] = None
        return self._cache[key]

    def fact_vector(self, fact: AddressedFact) -> list[float] | None:
        """Вектор факта — кэш по адресу (R2)."""
        addr = fact.address
        if addr not in self._fact_vectors:
            self._fact_vectors[addr] = self._vector_of_text(
                f"{fact.key} — {fact.content}"
            )
        return self._fact_vectors[addr]

    # ── Поиск ──────────────────────────────────────────────

    def score(self, query: str, fact: AddressedFact, query_vec=None) -> float:
        """Итоговый балл: смысл как база, лексика как добавка.

        Формула аддитивная, а не взвешенная. Причина измерена:
        взвешенная (0.7*sem + 0.3*lex) давала 2 из 5 — она размывала
        хороший косинус до значения ниже порога, когда лексика не совпала.
        Аддитивная даёт 5 из 5.
        """
        lex = lexical_score(query, fact)

        if self._embed is None:
            # R1: без модели лексика — единственный сигнал.
            return lex

        if query_vec is None:
            query_vec = self._vector_of_text(query)
        fact_vec = self.fact_vector(fact)

        if query_vec is None or fact_vec is None:
            return lex  # R3: откат на лексику

        sem = cosine(query_vec, fact_vec)
        return sem + self.lexical_bonus * lex

    def find(
        self,
        query: str,
        facts: list[AddressedFact],
        limit: int = 10,
    ) -> list[tuple[float, AddressedFact]]:
        """Найти релевантные факты для вопроса. Отсортировано по убыванию.

        Порог зависит от режима: с эмбеддером балл = cosine + бонус
        (0.68–0.81 на верных ответах), без него — доля слов (0.2–0.5).
        Общий порог 0.60 в лексическом режиме не находил НИЧЕГО.
        """
        if not query or not facts:
            return []

        query_vec = self._vector_of_text(query)
        # Порог режима: с моделью — высокий, без неё — лексический (R1).
        if self._embed is None or query_vec is None:
            threshold = DEFAULT_MIN_SCORE_LEXICAL
        else:
            threshold = self.min_score

        scored = [
            (self.score(query, f, query_vec), f)
            for f in facts
        ]
        scored = [(s, f) for s, f in scored if s >= threshold]
        scored.sort(key=lambda p: p[0], reverse=True)
        return scored[:limit]

    def stats(self) -> dict:
        return {
            "calls": self.calls,
            "failures": self.failures,
            "vectors_cached": len(self._fact_vectors),
            "enabled": self._embed is not None,
        }
