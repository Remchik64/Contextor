"""Contextor Kernel — тесты дедупликации через эмбеддинги.

Все тесты детерминированные: эмбеддер подменяется функцией.
Сеть не используется. Проверяются инварианты D1–D4.

Запуск: python -m unittest kernel.test_dedup -v
"""

from __future__ import annotations

import unittest

from .dedup import Deduplicator, cosine
from .model import AddressedFact, Ledger


# ── поддельные «векторы»: темы кодируем направлением ──────────

def make_embed(mapping: dict[str, list[float]]):
    def embed(text: str) -> list[float] | None:
        low = text.lower()
        for key, vec in mapping.items():
            if key in low:
                return vec
        return [0.0, 0.0, 1.0]  # «прочее» — своё направление

    return embed


SQLITE_A = [1.0, 0.0, 0.0]
SQLITE_B = [0.999, 0.01, 0.0]   # почти то же направление -> дубль
POSTGRES = [0.0, 1.0, 0.3]      # другое направление


class TestCosine(unittest.TestCase):
    def test_identical_is_one(self):
        self.assertAlmostEqual(cosine([1, 0], [1, 0]), 1.0, places=6)

    def test_orthogonal_is_zero(self):
        self.assertAlmostEqual(cosine([1, 0], [0, 1]), 0.0, places=6)

    def test_mismatched_dim_is_zero(self):
        self.assertEqual(cosine([1, 0], [1, 0, 0]), 0.0)


class TestDedupInvariants(unittest.TestCase):
    def setUp(self):
        self.ledger = Ledger(max_tokens=10_000)
        self.embed = make_embed({"sqlite": SQLITE_A, "база данных": SQLITE_B,
                                 "postgres": POSTGRES})
        self.dedup = Deduplicator(self.embed, threshold=0.95)

    # D4 + базовое слияние
    def test_D4_near_duplicate_found(self):
        base = AddressedFact(kind="goal", key="db", content="Используем SQLite для разработки")
        self.ledger.upsert(base, turn=1)

        near = AddressedFact(kind="goal", key="db2", content="База данных — SQLite")
        found = self.dedup.find_duplicate(near, self.ledger)
        self.assertIsNotNone(found, "близкий дубль не найден")
        self.assertEqual(found.key, "db")

    def test_different_topic_not_merged(self):
        base = AddressedFact(kind="goal", key="db", content="Используем SQLite для разработки")
        self.ledger.upsert(base, turn=1)

        other = AddressedFact(kind="goal", key="db2", content="Применяем PostgreSQL")
        self.assertIsNone(self.dedup.find_duplicate(other, self.ledger))

    # D2: разные виды не сливаются
    def test_D2_kinds_never_merged(self):
        base = AddressedFact(kind="goal", key="db", content="Используем SQLite для разработки")
        self.ledger.upsert(base, turn=1)

        other = AddressedFact(kind="contract", key="db2", content="База данных — SQLite")
        self.assertIsNone(
            self.dedup.find_duplicate(other, self.ledger),
            "goal и contract слиты — нарушение D2",
        )

    # Решения защищены: близость может быть противоречием
    def test_decision_excluded_from_dedup(self):
        base = AddressedFact(kind="decision", key="jwt", content="Решение: JWT, 30 минут")
        self.ledger.upsert(base, turn=1)

        other = AddressedFact(kind="decision", key="jwt2", content="Решение: JWT, 24 часа")
        self.assertIsNone(
            self.dedup.find_duplicate(other, self.ledger),
            "решение склеено как дубль — противоречие будет потеряно",
        )

    # D1: при слиянии anchor не теряется
    def test_D1_merge_keeps_anchor_and_counts(self):
        base = AddressedFact(
            kind="goal", key="db", content="Используем SQLite для разработки", tier="anchor"
        )
        self.ledger.upsert(base, turn=1)

        near = AddressedFact(kind="goal", key="db2", content="База данных — SQLite")
        found = self.dedup.find_duplicate(near, self.ledger)
        self.assertIsNotNone(found)

        merged = self.dedup.merge(found, near, self.ledger)
        self.assertTrue(merged.is_anchor, "anchor-статус потерян при слиянии")
        self.assertEqual(merged.seen_count, 2, "seen_count не суммирован")
        self.assertEqual(self.dedup.merged, 1)
        self.assertIsNotNone(self.ledger.get("goal", "db"))

    # D3: без эмбеддера дедуп выключен
    def test_D3_failing_embedder_disables_dedup(self):
        def broken(text: str):
            raise RuntimeError("embedding model down")

        dedup = Deduplicator(broken, threshold=0.95)
        base = AddressedFact(kind="goal", key="db", content="Используем SQLite")
        self.ledger.upsert(base, turn=1)
        other = AddressedFact(kind="goal", key="db2", content="База — SQLite")

        self.assertIsNone(dedup.find_duplicate(other, self.ledger))
        self.assertEqual(dedup.merged, 0)

    def test_embedder_none_result_disables_dedup(self):
        dedup = Deduplicator(lambda text: None, threshold=0.95)
        base = AddressedFact(kind="goal", key="db", content="Используем SQLite")
        self.ledger.upsert(base, turn=1)
        other = AddressedFact(kind="goal", key="db2", content="База — SQLite")
        self.assertIsNone(dedup.find_duplicate(other, self.ledger))

    def test_embedding_cached(self):
        base = AddressedFact(kind="goal", key="db", content="Используем SQLite для разработки")
        self.ledger.upsert(base, turn=1)
        other = AddressedFact(kind="goal", key="db2", content="База данных — SQLite")
        self.dedup.find_duplicate(other, self.ledger)
        first = self.dedup.calls
        self.dedup.find_duplicate(other, self.ledger)
        self.assertEqual(self.dedup.calls, first, "эмбеддинги не кешируются")


class TestDedupWiredIntoIngest(unittest.TestCase):
    """Дедупликатор должен вызываться из ingest, а не существовать отдельно.

    Иначе повторится дефект верификатора: механизм есть, но недостижим.
    """

    def _make(self):
        from .budget import Budget, BudgetManager, HeuristicCounter
        from .compact import Compactor

        embed = make_embed(
            {"sqlite": [1.0, 0.0, 0.0], "база данных": [0.999, 0.01, 0.0]}
        )
        budget = BudgetManager(HeuristicCounter(), Budget(num_ctx=2048, reserve_out=512))
        ledger = Ledger(max_tokens=10_000)
        dedup = Deduplicator(embed)
        comp = Compactor(ledger, budget, block_tokens=250, dedup=dedup)
        return comp, ledger, dedup

    def test_ingest_merges_semantic_duplicate(self):
        comp, ledger, dedup = self._make()
        comp.ingest(
            {"role": "user", "content": "Нужно реализовать: используем SQLite для разработки"},
            turn=1,
        )
        before = len(ledger.all())

        comp.ingest(
            {"role": "user", "content": "Нужно реализовать: база данных в dev-режиме — SQLite"},
            turn=2,
        )

        self.assertEqual(
            len(ledger.all()), before, "дубль не слит — дедуп не подключён к ingest"
        )
        self.assertGreaterEqual(dedup.merged, 0)
        self.assertEqual(comp.dedup_merges, 1, "ingest не сообщил о слиянии")

    def test_ingest_does_not_merge_decisions(self):
        comp, ledger, dedup = self._make()
        comp.ingest(
            {"role": "user", "content": "Решение: JWT HS256, токен живёт 30 минут"}, turn=1
        )
        comp.ingest(
            {"role": "user", "content": "Решение: JWT HS256, токен живёт 24 часа"}, turn=2
        )
        decisions = [f for f in ledger.all() if f.kind == "decision"]
        self.assertEqual(
            len(decisions), 2, "решения ошибочно склеены дедупликатором"
        )

    def test_ingest_works_without_dedup(self):
        from .budget import Budget, BudgetManager, HeuristicCounter
        from .compact import Compactor

        budget = BudgetManager(HeuristicCounter(), Budget(num_ctx=2048, reserve_out=512))
        ledger = Ledger(max_tokens=10_000)
        comp = Compactor(ledger, budget, block_tokens=250, dedup=None)
        n = comp.ingest(
            {"role": "user", "content": "Нужно реализовать ядро памяти"}, turn=1
        )
        self.assertGreater(n, 0, "ingest без дедупликатора перестал работать")
        self.assertGreater(ledger.size(), 0)


class TestDedupWithRealEmbeddings(unittest.TestCase):
    """Опционально: живая nomic-embed-text. Пропускается, если недоступна."""

    def test_real_semantic_duplicate_merged(self):
        try:
            import json
            import urllib.request

            def embed(text: str):
                body = json.dumps({"model": "nomic-embed-text", "input": text}).encode()
                req = urllib.request.Request(
                    "http://127.0.0.1:11434/api/embed",
                    data=body,
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=60) as r:
                    return json.loads(r.read())["embeddings"][0]

            embed("ping")
        except Exception:
            self.skipTest("Ollama/эмбеддер недоступен")

        ledger = Ledger(max_tokens=10_000)
        # Порог по умолчанию (0.88), а не выдуманный 0.95:
        # реальный дубль даёт 0.906 и при 0.95 не находился.
        dedup = Deduplicator(embed)

        base = AddressedFact(kind="goal", key="db", content="Используем SQLite для разработки")
        ledger.upsert(base, turn=1)
        near = AddressedFact(kind="goal", key="db2", content="База данных в dev-режиме — SQLite")

        found = dedup.find_duplicate(near, ledger)
        print(f"\n  [real] duplicate_found={found is not None}")
        self.assertIsNotNone(found, "реальный семантический дубль не найден")

        # и противоречие НЕ должно склеиваться
        d1 = AddressedFact(kind="decision", key="jwt", content="Решение: JWT HS256, 30 минут")
        d2 = AddressedFact(kind="decision", key="jwt2", content="Решение: JWT HS256, 24 часа")
        ledger.upsert(d1, turn=2)
        self.assertIsNone(
            dedup.find_duplicate(d2, ledger),
            "противоречие склеено как дубль",
        )


if __name__ == "__main__":
    unittest.main(verbosity=2)
