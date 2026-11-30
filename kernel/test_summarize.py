"""Contextor Kernel — тесты прозаического конспекта.

Детерминированные: модель подменяется функцией. Проверяются S1–S5.

Запуск: python -m unittest kernel.test_summarize -v
"""

from __future__ import annotations

import unittest

from .summarize import Summarizer, SummaryResult


HISTORY = [
    {"role": "user", "content": "Работаем с src/kernel/core.py, функция run_loop"},
    {"role": "assistant", "content": "Реализовал run_loop в src/kernel/core.py"},
    {"role": "user", "content": "Ещё нужно исправить config.yaml ключ num_ctx"},
]


def make(response: str | Exception | None):
    def llm(prompt: str) -> str:
        if isinstance(response, Exception):
            raise response
        return response or ""

    return Summarizer(llm)


class TestSummarizerInvariants(unittest.TestCase):
    def test_summary_keeps_real_addresses(self):
        """Адреса из входа сохраняются — это не галлюцинация."""
        s = make("Работали с src/kernel/core.py, реализовали run_loop")
        res = s.summarize(HISTORY)
        self.assertTrue(res.ok)
        self.assertIn("src/kernel/core.py", res.text)
        self.assertEqual(res.removed_addresses, [])

    def test_S4_invented_path_removed(self):
        """Модель выдумала путь — он должен быть вычищен.

    Ровно эта ошибка была в реальном прогоне: уверенный src/loop.rs.
        """
        s = make("Работали с src/kernel/core.py, главный цикл в src/loop.rs")
        res = s.summarize(HISTORY)
        self.assertTrue(res.ok)
        self.assertNotIn("src/loop.rs", res.text, "выдуманный путь не вычищен")
        self.assertIn("src/loop.rs", res.removed_addresses)
        self.assertIn("src/kernel/core.py", res.text)

    def test_S4_invented_symbol_removed(self):
        s = make("Реализовали run_loop и придуманную fake_function_xyz")
        res = s.summarize(HISTORY)
        self.assertNotIn("fake_function_xyz", res.text)
        self.assertIn("run_loop", res.text, "настоящий символ удалён вместе с выдумкой")

    def test_S3_word_limit_enforced(self):
        long_answer = "слово " * 300
        s = Summarizer(lambda p: long_answer, max_words=50)
        res = s.summarize(HISTORY)
        self.assertTrue(res.ok)
        self.assertLessEqual(len(res.text.split()), 50, "лимит слов не применён")

    def test_S5_llm_error_degrades(self):
        s = make(RuntimeError("ollama down"))
        res = s.summarize(HISTORY)
        self.assertFalse(res.ok)
        self.assertIsNone(res.text)
        self.assertIn("llm_error", res.error)
        self.assertEqual(s.failures, 1)

    def test_S5_empty_answer_degrades(self):
        s = make("")
        res = s.summarize(HISTORY)
        self.assertFalse(res.ok)
        self.assertEqual(res.error, "empty_answer")

    def test_no_llm_configured(self):
        s = Summarizer(None)
        res = s.summarize(HISTORY)
        self.assertFalse(res.ok)
        self.assertEqual(res.error, "no_llm")
        self.assertEqual(s.calls, 0, "модель не должна вызываться без адаптера")

    def test_empty_history_not_sent_to_model(self):
        called = {"n": 0}

        def llm(prompt: str) -> str:
            called["n"] += 1
            return "x"

        s = Summarizer(llm)
        res = s.summarize([{"role": "user", "content": "   "}])
        self.assertFalse(res.ok)
        self.assertEqual(called["n"], 0, "пустая история отправлена в модель")

    def test_all_content_removed_is_failure(self):
        """Если после вычистки ничего не осталось — это неудача, а не пустой конспект."""
        s = make("src/invented/one.py src/invented/two.py")
        res = s.summarize(HISTORY)
        self.assertFalse(res.ok)
        self.assertEqual(res.error, "all_content_removed")
        self.assertEqual(len(res.removed_addresses), 2)

    def test_stats(self):
        s = make("src/loop.rs выдумка")
        s.summarize(HISTORY)
        st = s.stats()
        self.assertEqual(st["calls"], 1)
        self.assertGreaterEqual(st["removed_invented"], 1)


class TestSummarizeWiredIntoCompaction(unittest.TestCase):
    """Конспект должен вызываться из компакции, а не существовать отдельно.

    Иначе повторится дефект верификатора: механизм есть, но недостижим.
    """

    def _make(self, summarizer):
        from .budget import Budget, BudgetManager, HeuristicCounter
        from .compact import Compactor
        from .model import Ledger

        budget = BudgetManager(HeuristicCounter(), Budget(num_ctx=800, reserve_out=200))
        ledger = Ledger(max_tokens=10_000)
        comp = Compactor(
            ledger, budget, block_tokens=200, keep_messages=2, summarizer=summarizer
        )
        return comp, ledger

    def _history(self):
        return [
            {"role": "user", "content": f"шаг {i}: работаем с src/m{i}.py " + "текст " * 40}
            for i in range(10)
        ]

    def test_compaction_creates_summary_fact(self):
        calls = {"n": 0}

        def llm(prompt: str) -> str:
            calls["n"] += 1
            return "Работали с src/m0.py, обсудили шаги"

        comp, ledger = self._make(Summarizer(llm))
        prefix, out, report = comp.compact("system", self._history(), turn=10, force=True)

        self.assertIsNotNone(report, "компакция не сработала")
        self.assertEqual(calls["n"], 1, "конспект не вызван при компакции")
        self.assertEqual(comp.summaries_created, 1, "счётчик конспектов не вырос")

        notes = [f for f in ledger.all() if f.kind == "note"]
        self.assertTrue(notes, "конспект не записан в ledger")
        self.assertIn("src/m0.py", notes[0].content)

    def test_no_summarizer_compaction_still_works(self):
        comp, ledger = self._make(None)
        prefix, out, report = comp.compact("system", self._history(), turn=10, force=True)
        self.assertIsNotNone(report, "компакция без конспекта сломалась")
        self.assertEqual(comp.summaries_created, 0)

    def test_failed_summarizer_does_not_break_compaction(self):
        def broken(prompt: str) -> str:
            raise RuntimeError("mimo down")

        comp, ledger = self._make(Summarizer(broken))
        prefix, out, report = comp.compact("system", self._history(), turn=10, force=True)
        self.assertIsNotNone(report, "падение модели сломало компакцию")
        self.assertEqual(comp.summaries_created, 0, "неудачный конспект посчитан как успешный")

    def test_summary_appears_in_block(self):
        comp, ledger = self._make(Summarizer(lambda p: "Краткий конспект про src/m0.py"))
        comp.compact("system", self._history(), turn=10, force=True)
        block = comp.build_block()
        self.assertIn("Краткий конспект", block, "конспект не попал в блок памяти")


class TestSummarizerWithRealModel(unittest.TestCase):
    """Опционально: живая MiMo. Пропускается, если Ollama недоступен."""

    def test_real_summary_has_no_invented_paths(self):
        try:
            from .ports_ollama import Ollama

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
                max_tokens=250,
                num_ctx=4096,
                temperature=0.2,
            )

        s = Summarizer(llm, max_words=80)
        res = s.summarize(HISTORY)

        print(
            f"\n  [real] ok={res.ok} words={len(res.text.split()) if res.text else 0} "
            f"removed={res.removed_addresses[:3]} error={res.error[:40]!r}"
        )
        self.assertTrue(res.ok, f"конспект не создан: {res.error}")
        self.assertLessEqual(len(res.text.split()), 80)
        # Главное: ни одного выдуманного адреса в живом ответе.
        self.assertEqual(
            res.removed_addresses, [],
            f"модель выдумала адреса: {res.removed_addresses}",
        )


if __name__ == "__main__":
    unittest.main(verbosity=2)
