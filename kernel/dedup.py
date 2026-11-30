"""Contextor Kernel — дедупликация близких фактов через эмбеддинги.

Эксперимент (`06-embeddings-role.md`) показал:
  - дубли: cosine 0.906;
  - разные темы: 0.773;
  - ПРОТИВОРЕЧИЯ: 0.965 — выше дублей! Поэтому дедуп не применяется
    к решениям, где противоречие надо сохранить, а не склеить.

Где применяем: goal / contract / note — там дубли бесполезны.
Где НЕ применяем: decision — там высокая близость может быть противоречием.

Инварианты:
  D1. Anchor не удаляется: при дубле обновляется версия и seen_count.
  D2. Разные kind не сливаются никогда.
  D3. Без эмбеддера дедуп выключен (мягкая деградация).
  D4. Порог применяется к cosine, а не к «похоже на глаз».
"""

from __future__ import annotations

import logging
import math
from typing import Callable

from .model import AddressedFact, Ledger

logger = logging.getLogger(__name__)

# Порог измерен на nomic-embed-text, не выдуман:
#   дубль           0.906 / 0.968
#   разные темы     0.773
#   ПРОТИВОРЕЧИЕ    0.965  <- выше дубля!
# Поэтому порог НЕ защищает от склейки противоречий: защита — в DEDUP_KINDS
# (решения сюда не попадают вообще). 0.88 отделяет дубли от разных тем.
DEFAULT_THRESHOLD = 0.88
DEDUP_KINDS = {"goal", "contract", "note"}
PROTECTED_FROM_DEDUP = {"decision", "error", "file", "symbol", "tool"}


def cosine(a: list[float], b: list[float]) -> float:
    if not a or not b or len(a) != len(b):
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    if na == 0 or nb == 0:
        return 0.0
    return dot / (na * nb)


class Deduplicator:
    """Склеивает близкие по смыслу goal/contract/note.

    embed(text) -> list[float] | None — любой адаптер (Ollama, локальная модель).
    """

    def __init__(
        self,
        embed: Callable[[str], list[float] | None],
        threshold: float = DEFAULT_THRESHOLD,
    ) -> None:
        self._embed = embed
        self.threshold = threshold
        self.calls = 0
        self.merged = 0
        self._cache: dict[str, list[float] | None] = {}

    def _vector(self, text: str) -> list[float] | None:
        key = text[:200]
        if key not in self._cache:
            self.calls += 1
            try:
                self._cache[key] = self._embed(text[:512])
            except Exception as e:  # D3
                logger.warning("[dedup] embed failed: %s", e)
                self._cache[key] = None
        return self._cache[key]

    def find_duplicate(
        self, fact: AddressedFact, ledger: Ledger
    ) -> AddressedFact | None:
        """Найти близкий факт того же вида. None если нет эмбеддера/D2/D4."""
        if fact.kind not in DEDUP_KINDS:
            return None

        vec = self._vector(fact.content)
        if vec is None:
            return None

        best, best_sim = None, 0.0
        for other in ledger.all():
            if other.address == fact.address:
                continue
            if other.kind != fact.kind:  # D2
                continue
            if other.has_action:
                continue
            other_vec = self._vector(other.content)
            if other_vec is None:
                continue
            sim = cosine(vec, other_vec)
            if sim >= self.threshold and sim > best_sim:
                best, best_sim = other, sim
        if best is not None:
            logger.info(
                "[dedup] merge %s/%s into %s/%s (cos=%.3f)",
                fact.kind,
                fact.key[:30],
                best.kind,
                best.key[:30],
                best_sim,
            )
        return best

    def merge(
        self, duplicate: AddressedFact, fact: AddressedFact, ledger: Ledger
    ) -> AddressedFact:
        """Слить дубль в существующий факт (D1: не удалять).

        Более полный текст побеждает; seen_count суммируется.
        """
        winner = duplicate if len(duplicate.content) >= len(fact.content) else fact
        loser = fact if winner is duplicate else duplicate
        if winner.content != loser.content and len(loser.content) > len(winner.content):
            winner.content = loser.content
        winner.seen_count = duplicate.seen_count + fact.seen_count
        winner.last_turn = max(duplicate.last_turn, fact.last_turn)
        if duplicate.is_anchor or fact.is_anchor:
            winner.tier = "anchor"  # D1
        self.merged += 1
        # Адрес проигравшего удаляем явно: иначе он остаётся вторым ключом
        # и слияние не уменьшает память (проверено: 2 записи вместо 1).
        losing = loser if winner is not loser else None
        if losing is not None and losing.address != winner.address:
            ledger.remove(losing.kind, losing.key)
        # replace, а не upsert: счётчики уже просуммированы выше,
        # upsert увеличил бы seen_count ещё раз (дефект 2 -> 3).
        ledger.replace(winner)
        return winner

    def stats(self) -> dict:
        return {"calls": self.calls, "merged": self.merged}
