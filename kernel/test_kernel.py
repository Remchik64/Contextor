"""Contextor Kernel — тесты инвариантов.

Запуск без pytest:  python -m unittest kernel/test_kernel.py -v
(в этом окружении pytest отсутствует, stdlib unittest есть всегда)

Каждый тест соответствует инварианту из knowledge/main/00-vision.md §9.
"""

from __future__ import annotations

import unittest

from .model import AddressedFact, Ledger
from .budget import Budget, BudgetManager, HeuristicCounter, ExactCounter, Mode
from . import extract as ex


class TestLedgerInvariants(unittest.TestCase):
    """I1–I4 из видения."""

    def test_I3_new_fact_does_not_die_from_decay(self):
        """Новый факт на 10-м ходу должен иметь актуальный last_turn, не 0."""
        led = Ledger(max_tokens=10_000)
        led.upsert(AddressedFact(kind="file", key="a.py", content="x"), turn=10)
        f = led.get("file", "a.py")
        self.assertEqual(f.last_turn, 10)
        self.assertEqual(f.first_turn, 10)
        # вес не должен быть нулевым даже при большом current_turn
        self.assertGreater(f.weight(10), 0.0)

    def test_I1_anchor_survives_eviction(self):
        """Anchor не вытесняется, даже если он самый холодный."""
        led = Ledger(max_tokens=20)
        led.anchor("goal", "main", "Реализовать ядро Contextor", turn=0)
        for i in range(50):
            led.upsert(
                AddressedFact(kind="file", key=f"f{i}.py", content="y" * 200),
                turn=i,
            )
        self.assertIsNotNone(
            led.get("goal", "main"),
            "anchor-факт был вытеснен — нарушение I1",
        )

    def test_I4_dedup_by_address(self):
        """50 обращений к одному файлу = одна запись с версией, не 50."""
        led = Ledger(max_tokens=10_000)
        for i in range(50):
            led.upsert(
                AddressedFact(kind="file", key="auth.py", content=f"state {i}"),
                turn=i,
            )
        files = [f for f in led.all() if f.key == "auth.py"]
        self.assertEqual(len(files), 1)
        self.assertEqual(files[0].seen_count, 50)
        self.assertGreater(files[0].version, 1)

    def test_I4_same_content_does_not_bump_version(self):
        """Повтор того же содержимого не должен накручивать версию."""
        led = Ledger(max_tokens=10_000)
        led.upsert(AddressedFact(kind="file", key="x.py", content="same"), turn=1)
        led.upsert(AddressedFact(kind="file", key="x.py", content="same"), turn=2)
        self.assertEqual(led.get("file", "x.py").version, 1)

    def test_anchor_tier_not_downgraded(self):
        led = Ledger(max_tokens=10_000)
        led.anchor("decision", "db", "SQLite для dev", turn=1)
        led.upsert(AddressedFact(kind="decision", key="db", content="другое"), turn=2)
        self.assertTrue(led.get("decision", "db").is_anchor)

    def test_context_respects_token_budget(self):
        led = Ledger(max_tokens=50)
        for i in range(20):
            led.upsert(
                AddressedFact(kind="file", key=f"p{i}.py", content="z" * 100),
                turn=i,
            )
        ctx = led.context(max_tokens=50)
        self.assertLessEqual(HeuristicCounter().count(ctx), 60)

    def test_search_returns_addressed_facts(self):
        led = Ledger(max_tokens=10_000)
        led.upsert(AddressedFact(kind="symbol", key="create_token", content="def create_token"), turn=1)
        led.upsert(AddressedFact(kind="symbol", key="render_view", content="def render_view"), turn=1)
        res = led.search("create_token")
        self.assertEqual(len(res), 1)
        self.assertEqual(res[0].key, "create_token")


class TestBudgetInvariants(unittest.TestCase):
    """Главный инвариант: окно не переполняется."""

    def test_budget_rejects_bad_config(self):
        with self.assertRaises(ValueError):
            Budget(num_ctx=0, reserve_out=100)
        with self.assertRaises(ValueError):
            Budget(num_ctx=100, reserve_out=100)

    def test_fill_includes_reserve(self):
        b = Budget(num_ctx=1000, reserve_out=200, tools_schema=100, system_reserve=100)
        mgr = BudgetManager(HeuristicCounter(), b)
        # пустая история: занято только reserve+tools+system = 400 -> 0.4
        self.assertAlmostEqual(mgr.fill("", []), 0.4, places=2)

    def test_mode_escalates_with_fill(self):
        b = Budget(num_ctx=1000, reserve_out=100)
        mgr = BudgetManager(HeuristicCounter(), b)
        self.assertEqual(mgr.mode(0.10), Mode.PASSTHROUGH)
        self.assertEqual(mgr.mode(0.80), Mode.COMPRESS)
        self.assertEqual(mgr.mode(0.99), Mode.ABORT)

    def test_fill_reports_overflow_instead_of_hiding_it(self):
        """fill обязан уметь показать переполнение (>1), а не маскировать его."""
        b = Budget(num_ctx=100, reserve_out=10)
        mgr = BudgetManager(HeuristicCounter(), b)
        msgs = [{"role": "user", "content": "о" * 5000}]
        self.assertGreater(mgr.fill("", msgs), 1.0)
        self.assertEqual(mgr.mode(mgr.fill("", msgs)), Mode.ABORT)

    def test_enforce_brings_window_into_budget(self):
        """После enforce окно гарантированно ниже hard — при любом num_ctx."""
        for num_ctx in (2048, 8192, 32768):
            b = Budget(num_ctx=num_ctx, reserve_out=num_ctx // 4)
            mgr = BudgetManager(HeuristicCounter(), b)
            msgs = [{"role": "user", "content": "о" * 4000} for _ in range(30)]
            self.assertGreater(mgr.fill("system prompt", msgs), 1.0)
            trimmed, dropped = mgr.enforce("system prompt", msgs)
            self.assertGreater(dropped, 0, f"при num_ctx={num_ctx} ничего не сжато")
            self.assertLess(
                mgr.fill("system prompt", trimmed),
                mgr.hard,
                f"окно не вошло в бюджет при num_ctx={num_ctx}",
            )
            self.assertGreaterEqual(len(trimmed), 1)

    def test_keep_last_preserves_tool_cycle(self):
        b = Budget(num_ctx=1000, reserve_out=100)
        mgr = BudgetManager(HeuristicCounter(), b)
        msgs = [
            {"role": "user", "content": "1"},
            {"role": "assistant", "content": "2"},
            {"role": "assistant", "content": "call", "tool_calls": ["t"]},
            {"role": "tool", "content": "result"},
            {"role": "user", "content": "3"},
        ]
        tail = mgr.keep_last_messages(msgs, keep=2)
        roles = [m["role"] for m in tail]
        self.assertIn("tool", roles, "tool-результат выпал из окна")
        # tool не может быть первым без своего assistant tool_calls
        self.assertNotEqual(roles[0], "tool")
        self.assertTrue(
            any(m.get("tool_calls") for m in tail),
            "инициатор tool-цикла отсутствует в окне",
        )

    def test_exact_counter_is_used_when_available(self):
        b = Budget(num_ctx=100, reserve_out=10)
        mgr = BudgetManager(ExactCounter(lambda t: len(t)), b)
        self.assertTrue(mgr.counter.exact)
        self.assertAlmostEqual(mgr.fill("12345", []), 0.15, places=2)


class TestExtractNoHallucination(unittest.TestCase):
    """Экстрактор не может выдумать адрес: всё берётся из текста."""

    def test_paths_only_from_text(self):
        text = "Открой src/auth.py и посмотри create_access_token"
        facts = ex.extract(text).facts
        keys = {f.key for f in facts}
        self.assertIn("src/auth.py", keys)
        for f in facts:
            self.assertIn(f.key.split(":")[0], text)

    def test_symbols_and_lines(self):
        code = "def create_access_token(data):\n    return data\n\nclass User:\n    pass\n"
        facts = ex.extract_symbols(code, default_file="auth.py")
        names = {f.key: f for f in facts}
        self.assertIn("create_access_token", names)
        self.assertIn("User", names)
        self.assertEqual(names["create_access_token"].lines[0], 1)
        self.assertEqual(names["User"].lines[0], 4)

    def test_traceback_extracted_with_location(self):
        tb = 'Traceback (most recent call last):\n  File "src/main.py", line 42, in handler\nValueError: bad input'
        facts = ex.extract_errors(tb)
        keys = " ".join(f.key for f in facts)
        self.assertIn("src/main.py:42", keys)
        self.assertIn("ValueError", keys)

    def test_goal_from_intent_statement(self):
        """Пункт 1: цель распознаётся из обычной прозы, а не только по «запомни»."""
        for text in (
            "Нужно реализовать ядро памяти для агента.",
            "Цель проекта — управление контекстом.",
            "Надо создать инвариантные тесты.",
        ):
            facts = ex.extract_statements(text)
            self.assertTrue(
                any(f.kind == "goal" for f in facts), f"цель не распознана: {text!r}"
            )

    def test_question_is_not_a_goal(self):
        """Вопрос — не цель: иначе каждый ход создаёт anchor и память растёт."""
        for text in (
            "Как реализовать ядро памяти?",
            "Что такое контекстное окно?",
            "Сегодня хорошая погода.",
            "Почему это не работает?",
        ):
            facts = ex.extract_statements(text)
            self.assertFalse(
                any(f.kind == "goal" for f in facts), f"вопрос принят за цель: {text!r}"
            )

    def test_decision_marker(self):
        text = "Мы решили использовать SQLite для разработки."
        facts = ex.extract_statements(text)
        self.assertTrue(any(f.kind == "decision" for f in facts))

    def test_tool_command(self):
        facts = ex.extract_commands("$ pytest tests/ -q\nexit code: 1")
        self.assertTrue(any("pytest" in f.content for f in facts))

    def test_reminder_becomes_anchor(self):
        """Реальный дефект прогона: anchors=0, хотя пользователь просил запомнить."""
        text = "Запомни структуру проекта: главный цикл в src/kernel/core.py."
        facts = ex.extract(text).facts
        anchors = [f for f in facts if f.is_anchor]
        self.assertTrue(anchors, f"anchor не создан: {[(f.kind, f.key) for f in facts]}")
        self.assertEqual(anchors[0].kind, "goal")

    def test_path_at_end_of_sentence_is_found(self):
        """Реальный дефект прогона: путь перед точкой терялся,
        а его фрагменты проходили как символы (symbol noise, mod_20)."""
        text = "Проверяем модуль src/noise/mod_20.py."
        facts = ex.extract(text).facts
        keys = {f.key for f in facts}
        self.assertIn(
            "src/noise/mod_20.py", keys, f"путь в конце предложения потерян: {keys}"
        )
        self.assertNotIn("noise", keys)
        self.assertNotIn("mod_20", keys)

    def test_noise_is_not_remembered(self):
        """Реальный дефект прогона: 'symbol noise', 'symbol m' в памяти."""
        text = "noise mod_20 m shum blah blah"
        facts = ex.extract(text).facts
        names = {f.key for f in facts}
        self.assertNotIn("noise", names)
        self.assertNotIn("m", names)

    def test_identifier_from_prose_is_linked_to_file(self):
        """Реальный дефект прогона: «функция run_loop» в src/kernel/core.py
        сохраняла файл, но не имя функции."""
        text = "главный цикл в src/kernel/core.py функция run_loop"
        facts = ex.extract(text).facts
        names = {f.key: f for f in facts}
        self.assertIn("run_loop", names, f"имя функции не извлечено: {list(names)}")
        self.assertEqual(names["run_loop"].file, "src/kernel/core.py")
        # и оно должно находиться адресным поиском
        keys = [f.key for f in facts]
        self.assertIn("run_loop", keys)

    def test_key_from_prose_is_linked_to_file(self):
        text = "размер окна задаётся в config.yaml ключом num_ctx"
        facts = ex.extract(text).facts
        names = {f.key for f in facts}
        self.assertIn("num_ctx", names, f"ключ не извлечён: {names}")

    def test_no_facts_from_plain_text(self):
        facts = ex.extract("Сегодня хорошая погода и ничего не происходит").facts
        self.assertEqual(len(facts), 0, f"ложные срабатывания: {[f.key for f in facts]}")


if __name__ == "__main__":
    unittest.main(verbosity=2)
