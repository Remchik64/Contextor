"""Contextor Kernel — тесты генеративного верификатора.

Все тесты детерминированные: модель подменяется функцией-моком.
Сеть не используется. Каждый тест соответствует инварианту V1–V4.

Запуск: python -m unittest kernel.test_verifier -v
"""

from __future__ import annotations

import json
import unittest

from .model import AddressedFact, Ledger
from .verifier import Verdict, Verifier


OLD = "Решение: JWT HS256, токен живёт 30 минут"
NEW = "Решение: JWT HS256, токен живёт 24 часа"


def make_verifier(response: str | Exception) -> Verifier:
    def fake_llm(prompt: str) -> str:
        if isinstance(response, Exception):
            raise response
        return response

    return Verifier(fake_llm)


class TestVerifierInvariants(unittest.TestCase):
    # ── V1: схема ─────────────────────────────────────────

    def test_V1_invalid_json_does_not_trust(self):
        v = make_verifier("это не json вообще")
        ans = v.check_contradiction(
            AddressedFact(kind="decision", key="a", content=OLD),
            AddressedFact(kind="decision", key="b", content=NEW),
        )
        self.assertFalse(ans.valid)
        self.assertEqual(ans.verdict, Verdict.UNKNOWN)
        self.assertEqual(ans.error, "invalid_json")
        self.assertEqual(v.rejected, 1)

    def test_V1_bad_verdict_rejected(self):
        bad = json.dumps({"verdict": "maybe", "reason": "x", "evidence": []})
        v = make_verifier(bad)
        ans = v.check_contradiction(
            AddressedFact(kind="decision", key="a", content=OLD),
            AddressedFact(kind="decision", key="b", content=NEW),
        )
        self.assertFalse(ans.valid)
        self.assertTrue(ans.error.startswith("bad_verdict"))

    def test_json_inside_markdown_is_parsed(self):
        wrapped = 'Вот ответ:\n```json\n{"verdict": "confirmed", "reason": "ok", "evidence": []}\n```'
        v = make_verifier(wrapped)
        ans = v.check_contradiction(
            AddressedFact(kind="decision", key="a", content=OLD),
            AddressedFact(kind="decision", key="b", content=NEW),
        )
        self.assertTrue(ans.valid)
        self.assertEqual(ans.verdict, Verdict.CONFIRMED)

    # ── V2: защита от галлюцинаций ────────────────────────

    def test_V2_hallucinated_evidence_rejected(self):
        """Модель выдумала цитату, которой нет в тексте — ответ не принимается."""
        fake = json.dumps(
            {
                "verdict": "contradicted",
                "reason": "разные сроки жизни токена",
                "evidence": ["токен живёт 72 часа"],
            }
        )
        v = make_verifier(fake)
        ans = v.check_contradiction(
            AddressedFact(kind="decision", key="a", content=OLD),
            AddressedFact(kind="decision", key="b", content=NEW),
        )
        self.assertFalse(ans.valid)
        self.assertEqual(ans.error, "unverified_evidence")
        self.assertEqual(v.hallucinations, 1)

    def test_V2_real_evidence_accepted(self):
        real = json.dumps(
            {
                "verdict": "contradicted",
                "reason": "разные сроки",
                "evidence": ["токен живёт 30 минут", "токен живёт 24 часа"],
            }
        )
        v = make_verifier(real)
        ans = v.check_contradiction(
            AddressedFact(kind="decision", key="a", content=OLD),
            AddressedFact(kind="decision", key="b", content=NEW),
        )
        self.assertTrue(ans.valid)
        self.assertTrue(ans.is_contradiction)
        self.assertEqual(len(ans.evidence), 2)

    def test_V2_mixed_evidence_keeps_only_real(self):
        """Одна цитата настоящая, одна выдумана — принимается только настоящая."""
        mixed = json.dumps(
            {
                "verdict": "contradicted",
                "reason": "x",
                "evidence": ["токен живёт 30 минут", "выдуманная цитата про 99 часов"],
            }
        )
        v = make_verifier(mixed)
        ans = v.check_contradiction(
            AddressedFact(kind="decision", key="a", content=OLD),
            AddressedFact(kind="decision", key="b", content=NEW),
        )
        self.assertTrue(ans.valid)
        self.assertEqual(ans.evidence, ["токен живёт 30 минут"])
        self.assertEqual(v.hallucinations, 1)

    # ── V4: мягкая деградация ─────────────────────────────

    def test_V4_llm_error_degrades_softly(self):
        v = make_verifier(RuntimeError("ollama down"))
        ans = v.check_contradiction(
            AddressedFact(kind="decision", key="a", content=OLD),
            AddressedFact(kind="decision", key="b", content=NEW),
        )
        self.assertFalse(ans.valid)
        self.assertEqual(ans.verdict, Verdict.UNKNOWN)
        self.assertIn("llm_error", ans.error)

    # ── V3: применение к ledger без удаления ──────────────

    def test_V3_contradiction_marks_old_but_keeps_it(self):
        ledger = Ledger(max_tokens=10_000)
        old = ledger.anchor("decision", "jwt", OLD, turn=1)
        new = AddressedFact(kind="decision", key="jwt", content=NEW)

        fake = json.dumps(
            {
                "verdict": "contradicted",
                "reason": "срок жизни изменён",
                "evidence": ["токен живёт 30 минут", "токен живёт 24 часа"],
            }
        )
        v = make_verifier(fake)
        ans = v.resolve_decision(old, new, ledger)

        self.assertTrue(ans.is_contradiction)

        # Актуальное решение заняло основной адрес.
        current = ledger.get("decision", "jwt")
        self.assertIsNotNone(current, "актуальное решение потеряно")
        self.assertIn("24 часа", current.content)

        # V3: старое НЕ удалено — оно на версионированном адресе и помечено.
        archived = ledger.get("decision", "jwt@v1")
        self.assertIsNotNone(archived, "старое решение удалено — нарушение V3")
        self.assertIn("заменено", archived.content)
        self.assertIn("30 минут", archived.content)
        self.assertTrue(archived.is_anchor, "anchor-статус старого решения потерян")

    def test_V3_no_mutation_on_invalid_answer(self):
        ledger = Ledger(max_tokens=10_000)
        old = ledger.anchor("decision", "jwt", OLD, turn=1)
        before = old.content
        new = AddressedFact(kind="decision", key="jwt2", content=NEW)

        v = make_verifier("мусор вместо json")
        ans = v.resolve_decision(old, new, ledger)

        self.assertFalse(ans.valid)
        self.assertEqual(ledger.get("decision", "jwt").content, before)

    # ── проверка адреса ───────────────────────────────────

    def test_check_address_detects_fabricated_path(self):
        source = "Работаем с src/kernel/core.py, функция run_loop"
        fact = AddressedFact(kind="file", key="src/kernel/core.py", content="core")
        real = json.dumps(
            {
                "verdict": "confirmed",
                "reason": "есть",
                "evidence": ["src/kernel/core.py"],
            }
        )
        v = make_verifier(real)
        self.assertTrue(v.check_address(fact, source).valid)

        fake_path = AddressedFact(kind="file", key="src/loop.rs", content="loop")
        fake_ans = v.check_address(fake_path, source)
        self.assertFalse(
            fake_ans.valid,
            "выдуманный путь не должен подтверждаться: evidence отсутствует в источнике",
        )

    def test_stats_counts(self):
        v = make_verifier("не json")
        v.check_contradiction(
            AddressedFact(kind="decision", key="a", content=OLD),
            AddressedFact(kind="decision", key="b", content=NEW),
        )
        s = v.stats()
        self.assertEqual(s["calls"], 1)
        self.assertEqual(s["rejected"], 1)
        self.assertEqual(s["accept_rate"], 0.0)


class TestVerifierWiredIntoIngest(unittest.TestCase):
    """Приоритет 1: верификатор вызывается из ingest только при конфликте решений.

    Иначе он — библиотека, которую никто не вызывает (дефект старого retrieve).
    И одновременно: вызов 9B стоит 2-6 с, значит не на каждом факте.
    """

    def _make(self, response: str):
        from .budget import Budget, BudgetManager, HeuristicCounter
        from .compact import Compactor

        calls = {"n": 0}

        def llm(prompt: str) -> str:
            calls["n"] += 1
            return response

        budget = BudgetManager(HeuristicCounter(), Budget(num_ctx=2048, reserve_out=512))
        ledger = Ledger(max_tokens=10_000)
        comp = Compactor(ledger, budget, block_tokens=250, verifier=Verifier(llm))
        return comp, ledger, calls

    def test_verifier_not_called_for_files_and_symbols(self):
        comp, ledger, calls = self._make("{}")
        comp.ingest(
            {"role": "user", "content": "открой src/a.py функция run_loop"}, turn=1
        )
        comp.ingest(
            {"role": "user", "content": "исправь src/b.py функция parse"}, turn=2
        )
        self.assertEqual(calls["n"], 0, "модель вызвана на обычных адресах — слишком дорого")

    def test_verifier_called_once_on_decision_conflict(self):
        fake = json.dumps(
            {
                "verdict": "contradicted",
                "reason": "срок изменён",
                "evidence": ["токен живёт 30 минут"],
            }
        )
        comp, ledger, calls = self._make(fake)
        comp.ingest(
            {"role": "user", "content": "Решение: JWT HS256, токен живёт 30 минут"},
            turn=1,
        )
        comp.ingest(
            {"role": "user", "content": "Решение: JWT HS256, токен живёт 24 часа"},
            turn=2,
        )
        self.assertEqual(calls["n"], 1, "верификатор не вызван при конфликте решений")
        self.assertEqual(comp.verified_conflicts, 1)

    def test_no_verifier_call_for_identical_decision(self):
        comp, ledger, calls = self._make("{}")
        same = "Решение: JWT HS256, токен живёт 30 минут"
        comp.ingest({"role": "user", "content": same}, turn=1)
        comp.ingest({"role": "user", "content": same}, turn=2)
        self.assertEqual(calls["n"], 0, "повтор того же решения не должен звать модель")

    def test_goal_conflict_verified(self):
        """Верификатор должен работать и для цели, не только для решений."""
        fake = json.dumps(
            {
                "verdict": "contradicted",
                "reason": "цель изменилась",
                "evidence": ["нужно реализовать ядро памяти"],
            }
        )
        from .budget import Budget, BudgetManager, HeuristicCounter
        from .compact import Compactor

        calls = {"n": 0}

        def llm(prompt: str) -> str:
            calls["n"] += 1
            return fake

        budget = BudgetManager(HeuristicCounter(), Budget(num_ctx=2048, reserve_out=512))
        ledger = Ledger(max_tokens=10_000)
        comp = Compactor(ledger, budget, block_tokens=250, verifier=Verifier(llm))

        comp.ingest(
            {"role": "user", "content": "Цель проекта: нужно реализовать ядро памяти"}, turn=1
        )
        comp.ingest(
            {"role": "user", "content": "Цель проекта: нужно реализовать веб-интерфейс"}, turn=2
        )
        self.assertEqual(calls["n"], 1, "конфликт цели не проверен моделью")
        self.assertEqual(comp.verified_conflicts, 1)

    def test_contract_conflict_verified(self):
        fake = json.dumps(
            {
                "verdict": "contradicted",
                "reason": "предпочтение изменилось",
                "evidence": ["предпочитаю тёмную тему"],
            }
        )
        from .budget import Budget, BudgetManager, HeuristicCounter
        from .compact import Compactor

        calls = {"n": 0}

        def llm(prompt: str) -> str:
            calls["n"] += 1
            return fake

        budget = BudgetManager(HeuristicCounter(), Budget(num_ctx=2048, reserve_out=512))
        ledger = Ledger(max_tokens=10_000)
        comp = Compactor(ledger, budget, block_tokens=250, verifier=Verifier(llm))

        comp.ingest(
            {"role": "user", "content": "предпочитаю тёмную тему в интерфейсе"}, turn=1
        )
        comp.ingest(
            {"role": "user", "content": "предпочитаю светлую тему в интерфейсе"}, turn=2
        )
        self.assertEqual(calls["n"], 1, "конфликт контракта не проверен моделью")

    def test_kernel_works_without_verifier(self):
        """Мягкая деградация: без верификатора ingest работает как раньше."""
        from .budget import Budget, BudgetManager, HeuristicCounter
        from .compact import Compactor

        budget = BudgetManager(HeuristicCounter(), Budget(num_ctx=2048, reserve_out=512))
        ledger = Ledger(max_tokens=10_000)
        comp = Compactor(ledger, budget, block_tokens=250, verifier=None)
        n = comp.ingest(
            {"role": "user", "content": "Решение: JWT HS256, токен живёт 30 минут"}, turn=1
        )
        self.assertGreater(n, 0, "ingest без верификатора перестал работать")
        from .extract import decision_topic_key

        key = decision_topic_key("Решение: JWT HS256, токен живёт 30 минут")
        self.assertIsNotNone(
            ledger.get("decision", key), "решение не записано без верификатора"
        )


class TestVerifierWithRealModel(unittest.TestCase):
    """Необязательный тест на живой MiMo. Пропускается, если Ollama недоступен."""

    def test_real_contradiction_detected(self):
        try:
            from .ports_ollama import Ollama, OllamaError

            client = Ollama()
            client.version()
            if not client.has_model("mimo-v2.6:9b"):
                self.skipTest("mimo-v2.6:9b не установлена")
        except Exception:
            self.skipTest("Ollama недоступен")

        def llm(prompt: str) -> str:
            return client.chat(
                "mimo-v2.6:9b",
                [{"role": "user", "content": prompt}],
                max_tokens=200,
                num_ctx=4096,
                temperature=0.1,
            )

        v = Verifier(llm)
        old = AddressedFact(kind="decision", key="jwt", content=OLD)
        new = AddressedFact(kind="decision", key="jwt2", content=NEW)
        ans = v.check_contradiction(old, new)

        print(f"\n  [real] verdict={ans.verdict.value} valid={ans.valid} "
              f"evidence={len(ans.evidence)} reason={ans.reason[:60]!r}")
        self.assertTrue(ans.valid, f"модель вернула невалидный ответ: {ans.error}")
        self.assertTrue(
            ans.is_contradiction,
            f"MiMo не увидела очевидное противоречие: {ans.verdict.value}",
        )


if __name__ == "__main__":
    unittest.main(verbosity=2)
