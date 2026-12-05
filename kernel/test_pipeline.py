"""Contextor Kernel — сквозной тест пайплайна.

Проверяет то, что нельзя проверить по модулям: система держит нить
через компакцию и рестарт.

Запуск: python -m unittest kernel.test_pipeline -v
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from .budget import Budget, BudgetManager, HeuristicCounter
from .compact import Compactor
from .model import AddressedFact, Ledger
from .store import Store


class TestCompactionPipeline(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.budget = BudgetManager(
            HeuristicCounter(),
            Budget(num_ctx=1200, reserve_out=200),
        )
        self.ledger = Ledger(max_tokens=600)
        self.compactor = Compactor(
            self.ledger, self.budget, block_tokens=300, keep_messages=3
        )

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _turn(self, i: int, text: str) -> dict:
        return {"role": "user", "content": text}

    def test_compaction_happens_when_budget_exceeded(self):
        msgs = [
            self._turn(i, f"Работаем с src/module_{i}.py, функция handler_{i}() " + "x" * 300)
            for i in range(20)
        ]
        prefix, out, report = self.compactor.compact("system", msgs, turn=20)
        self.assertIsNotNone(report, "компакция не сработала при переполнении")
        self.assertLess(report.fill_after, self.budget.hard)
        self.assertLess(report.fill_after, report.fill_before)
        self.assertGreater(report.facts_absorbed, 0)

    def test_addresses_survive_compaction(self):
        """Главный тест: адрес из выброшенной истории остаётся в блоке."""
        msgs = [
            self._turn(i, f"Файл src/core/engine_{i}.py, класс Engine{i} " + "z" * 300)
            for i in range(20)
        ]
        prefix, out, report = self.compactor.compact("system", msgs, turn=20)
        self.assertIsNotNone(report)

        # адрес из начала беседы (давно выброшен из окна)
        block = self.compactor.build_block()
        self.assertIn("engine_0.py", block, "адрес из выброшенной истории потерян")

    def test_memory_does_not_grow_with_length(self):
        """Размер блока ограничен сверху при любой длине сессии."""
        sizes = []
        for round_no in range(6):
            msgs = [
                self._turn(i, f"Шаг {round_no}.{i}: src/file_{round_no}_{i}.py " + "q" * 300)
                for i in range(10)
            ]
            prefix, out, _ = self.compactor.compact(
                "system", msgs, turn=round_no * 10 + 10, force=True
            )
            sizes.append(self.budget.counter.count(self.compactor.build_block()))
        # Инвариант: блок не превышает лимит и стабилизируется (не растёт бесконечно).
        self.assertLessEqual(max(sizes), 300, f"блок вырос выше лимита: {sizes}")
        tail_sizes = sizes[-3:]
        self.assertLessEqual(
            max(tail_sizes) - min(tail_sizes), 5, f"блок не стабилизирован: {sizes}"
        )

    def test_anchor_never_lost_across_many_compactions(self):
        self.ledger.anchor("goal", "project", "Ядро памяти Contextor", turn=0)
        for round_no in range(10):
            msgs = [
                self._turn(i, f"src/tmp_{round_no}_{i}.py " + "w" * 400)
                for i in range(15)
            ]
            self.compactor.compact("system", msgs, turn=round_no * 15 + 15, force=True)
        goal = self.ledger.get("goal", "project")
        self.assertIsNotNone(goal, "anchor потерян после 10 компакций")
        self.assertIn("Contextor", goal.content)

    def test_tool_cycle_not_broken_on_compaction(self):
        msgs = [
            self._turn(0, "a" * 500),
            {"role": "assistant", "content": "calling", "tool_calls": [{"id": "1"}]},
            {"role": "tool", "content": "result " + "r" * 300},
        ]
        prefix, out, _ = self.compactor.compact("system", msgs, turn=1, force=True)
        roles = [m["role"] for m in out]
        if "tool" in roles:
            self.assertNotEqual(roles[0], "tool", "tool-результат без инициатора")
            self.assertIn("assistant", roles)


class TestAssembleAlwaysInjects(unittest.TestCase):
    """Пункт 3: блок инжектируется КАЖДЫЙ ход, а не только при компакции.

    Прогон при num_ctx=8192 дал 0 компакций — и память вообще не доходила
    до модели (ответ main.py вместо src/kernel/core.py).
    """

    def test_assemble_injects_block_without_compaction(self):
        budget = BudgetManager(HeuristicCounter(), Budget(num_ctx=8192, reserve_out=2048))
        ledger = Ledger(max_tokens=400)
        comp = Compactor(ledger, budget, block_tokens=250)

        comp.ingest(
            {"role": "user", "content": "Нужно реализовать src/kernel/core.py, функция run_loop"},
            turn=1,
        )

        prefix, messages = comp.assemble("system", [{"role": "user", "content": "привет"}])

        self.assertIn("Memory", prefix, "блок не инжектирован без компакции")
        self.assertIn("core.py", prefix, "адрес не попал в промпт")
        self.assertEqual(len(messages), 1)

    def test_assemble_without_memory_keeps_prefix(self):
        budget = BudgetManager(HeuristicCounter(), Budget(num_ctx=8192, reserve_out=2048))
        ledger = Ledger(max_tokens=400)
        comp = Compactor(ledger, budget, block_tokens=250)

        prefix, messages = comp.assemble("system", [{"role": "user", "content": "x"}])
        self.assertEqual(prefix, "system", "пустая память не должна менять prefix")


class TestPrefixStability(unittest.TestCase):
    """Инвариант видения: блок байт-идентичен между компакциями.

    Если блок меняется сам по себе, ломается KV-кэш и каждый ход
    платит полный prefill — это убивает единственное преимущество ядра.
    """

    def test_block_is_stable_without_new_facts(self):
        budget = BudgetManager(HeuristicCounter(), Budget(num_ctx=2048, reserve_out=512))
        ledger = Ledger(max_tokens=500)
        comp = Compactor(ledger, budget, block_tokens=300)

        for i in range(10):
            comp.ingest(
                {"role": "user", "content": f"src/stable/m_{i}.py функция fn_{i}"},
                turn=i,
            )

        first = comp.build_block()
        second = comp.build_block()
        third = comp.build_block(query="")

        self.assertEqual(first, second, "блок меняется без новых фактов — KV-кэш сломается")
        self.assertEqual(first, third, "пустой query не должен менять блок")

    def test_block_changes_only_after_new_fact(self):
        budget = BudgetManager(HeuristicCounter(), Budget(num_ctx=2048, reserve_out=512))
        ledger = Ledger(max_tokens=500)
        comp = Compactor(ledger, budget, block_tokens=300)

        comp.ingest({"role": "user", "content": "src/a/x.py функция alpha"}, turn=1)
        before = comp.build_block()

        comp.ingest({"role": "user", "content": "src/b/y.py функция beta"}, turn=2)
        after = comp.build_block()

        self.assertNotEqual(before, after, "новый факт обязан менять блок")
        self.assertIn("beta", after)


class TestEnrich(unittest.TestCase):
    """ENRICH: забытое должно возвращаться в промпт по запросу.

    Без этой ветки бенчмарк дал in_prompt_block_pct = 0.0 —
    ровно та ошибка, что в старом коде (retrieve недостижим).
    """

    def test_cold_fact_appears_in_block_only_with_query(self):
        budget = BudgetManager(HeuristicCounter(), Budget(num_ctx=2048, reserve_out=512))
        ledger = Ledger(max_tokens=30)  # крошечный: всё уйдёт в холодный слой
        comp = Compactor(ledger, budget, block_tokens=300)

        for i in range(10):
            comp.ingest(
                {
                    "role": "user",
                    "content": f"Работаем с файлом src/module_{i}/handler_{i}.py, функция process_{i}",
                },
                turn=i,
            )

        self.assertGreater(len(ledger.cold), 0, "ничего не вытеснено — тест не воспроизводит сценарий")

        block_without = comp.build_block()
        self.assertNotIn("handler_0.py", block_without, "вытесненное не должно быть в блоке без запроса")

        block_with = comp.build_block(query="handler_0")
        self.assertIn("handler_0.py", block_with, "ENRICH не вернул забытый адрес в промпт")
        self.assertIn("recalled", block_with)

    def test_enrich_respects_block_budget(self):
        budget = BudgetManager(HeuristicCounter(), Budget(num_ctx=2048, reserve_out=512))
        ledger = Ledger(max_tokens=20)
        comp = Compactor(ledger, budget, block_tokens=60)
        for i in range(40):
            comp.ingest(
                {"role": "user", "content": f"src/many/m_{i}.py функция fn_{i}"},
                turn=i,
            )
        block = comp.build_block(query="m_1")
        self.assertLessEqual(
            budget.counter.count(block), 60, "ENRICH раздул блок выше лимита"
        )


class TestPersistencePipeline(unittest.TestCase):
    """Рестарт не должен терять память, включая не-ASCII."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "ledger.json"

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_restart_preserves_cyrillic(self):
        store = Store(self.path)
        led = Ledger(max_tokens=10_000)
        led.anchor("goal", "g", "Реализовать ядро памяти Contextor", turn=1)
        led.upsert(
            AddressedFact(kind="file", key="src/модуль.py", content="обработчик событий"),
            turn=2,
        )
        for f in led.all():
            store.append(f, turn=led.current_turn)
        store.save_snapshot(led)

        restored = store.load(max_tokens=10_000)
        self.assertEqual(restored.size(), 2)
        goal = restored.get("goal", "g")
        self.assertIsNotNone(goal)
        self.assertEqual(goal.content, "Реализовать ядро памяти Contextor")
        self.assertIsNotNone(restored.get("file", "src/модуль.py"))

    def test_journal_replays_after_snapshot(self):
        store = Store(self.path)
        led = Ledger(max_tokens=10_000)
        f1 = AddressedFact(kind="file", key="a.py", content="v1")
        led.upsert(f1, turn=1)
        store.append(f1, turn=1)
        store.save_snapshot(led)

        # после снапшота появился новый факт (только в журнале)
        f2 = AddressedFact(kind="file", key="b.py", content="new")
        led.upsert(f2, turn=2)
        store.append(f2, turn=2)

        restored = store.load(max_tokens=10_000)
        self.assertIsNotNone(restored.get("file", "a.py"))
        self.assertIsNotNone(restored.get("file", "b.py"), "журнал не доигран")

    def test_corrupted_journal_line_is_skipped(self):
        store = Store(self.path)
        led = Ledger(max_tokens=10_000)
        f = AddressedFact(kind="file", key="ok.py", content="fine")
        led.upsert(f, turn=1)
        store.append(f, turn=1)
        with open(store.journal_path, "a", encoding="utf-8") as fh:
            fh.write("{это не json\n")
        restored = store.load(max_tokens=10_000)
        self.assertIsNotNone(restored.get("file", "ok.py"), "битая строка убила журнал")

    def test_atomic_snapshot_has_no_partial_file(self):
        store = Store(self.path)
        led = Ledger(max_tokens=10_000)
        led.upsert(AddressedFact(kind="file", key="x.py", content="x"), turn=1)
        store.save_snapshot(led)
        self.assertFalse(
            Path(str(store.snapshot_path) + ".tmp").exists(), "временный файл не убран"
        )


class TestEndToEndRetention(unittest.TestCase):
    """Метрика, которую можно честно измерить: удержание адреса после M сжатий."""

    def test_retention_after_many_compactions(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp) / "ledger.json")
            budget = BudgetManager(HeuristicCounter(), Budget(num_ctx=1500, reserve_out=300))
            ledger = Ledger(max_tokens=800)
            compactor = Compactor(ledger, budget, block_tokens=400, keep_messages=3)

            # Реальный цикл: каждый ход → ingest, при переполнении → compact.
            control = {
                "role": "user",
                "content": "Главный файл src/kernel/core.py, функция run_loop()",
            }
            compactor.ingest(control, turn=0)
            history = [control]

            for round_no in range(12):
                for i in range(12):
                    m = {
                        "role": "user",
                        "content": f"round {round_no} noise {i}: src/tmp_{round_no}_{i}.py "
                        + "n" * 400,
                    }
                    history.append(m)
                    compactor.ingest(m, turn=round_no * 12 + i + 1)
                prefix, history, _ = compactor.compact(
                    "system", history, turn=round_no * 12 + 12
                )

            for f in ledger.all():
                store.append(f, turn=ledger.current_turn)
            store.save_snapshot(ledger)

            # рестарт
            restored = store.load(max_tokens=800)
            all_keys = [f.key for f in restored.all()] + [
                f.key for f in restored.cold.values()
            ]
            self.assertIn(
                "src/kernel/core.py",
                all_keys,
                "контрольный адрес не пережил 12 компакций и рестарт",
            )

            # Главное: забытое достаётся по адресу (это и есть механизм восстановления)
            found = restored.search("kernel/core.py")
            self.assertTrue(found, "адрес не находится поиском после рестарта")
            self.assertEqual(found[0].key, "src/kernel/core.py")


class TestBlockBudget(unittest.TestCase):
    """Бюджет блока памяти: anchors не теряются, окно не съедается.

    Два проверенных дефекта:
    1. 20 целей при лимите 200 → в блок попало 7, потеряно 13 молча.
    2. 300 целей при окне 2048 → блок 9085 токенов (444% окна).
    """

    def setUp(self) -> None:
        self.counter = HeuristicCounter()

    def _make(self, block_tokens: int, num_ctx: int = 16384, reserve: int = 4096):
        budget = BudgetManager(
            self.counter, Budget(num_ctx=num_ctx, reserve_out=reserve)
        )
        ledger = Ledger(max_tokens=100_000)
        compactor = Compactor(ledger, budget, block_tokens=block_tokens)
        return compactor, ledger

    def test_all_anchors_survive_block_overflow(self):
        """Все цели обязаны дойти до модели, даже если не влезают в лимит."""
        compactor, ledger = self._make(block_tokens=50)
        for i in range(20):
            ledger.upsert(
                AddressedFact(
                    kind="goal",
                    key=f"цель_{i}",
                    content=f"нужно реализовать модуль номер {i} для ядра памяти",
                    first_turn=1,
                )
            )
        block = compactor.build_block()
        self.assertEqual(
            block.count("цель_"), 20, "часть целей потеряна при переполнении блока"
        )

    def test_block_cannot_eat_whole_window(self):
        """Блок не имеет права занять всё окно: модель не сможет ответить."""
        compactor, ledger = self._make(block_tokens=300, num_ctx=2048, reserve=512)
        for i in range(300):
            ledger.upsert(
                AddressedFact(
                    kind="goal",
                    key=f"цель_{i}",
                    content=f"цель номер {i}: реализовать модуль ядра памяти для агента",
                    first_turn=1,
                )
            )
        block = compactor.build_block()
        tokens = self.counter.count(block)
        available = 2048 - 512
        self.assertLessEqual(
            tokens, available, f"блок {tokens} токенов съел окно ({available} доступно)"
        )
        self.assertIn(
            "[усечено", block, "потеря целей должна быть видимой, а не молчаливой"
        )

    def test_important_anchor_survives_truncation(self):
        """При усечении выживают значимые цели, а не первые по алфавиту.

        Дефект: сортировка (kind, key) сохраняла случайные цели.
        Замер: при 40 целях выживало 17 произвольных, важная терялась.
        """
        budget = BudgetManager(
            self.counter, Budget(num_ctx=600, reserve_out=100)
        )
        ledger = Ledger(max_tokens=10_000)
        compactor = Compactor(ledger, budget, block_tokens=120)

        # важная цель: упоминалась 10 раз — вес растёт
        for t in range(1, 11):
            ledger.upsert(
                AddressedFact(
                    kind="goal",
                    key="ВАЖНАЯ_цель",
                    content="ядро памяти для агента",
                    first_turn=t,
                ),
                turn=t,
            )
        # шум: по одному упоминанию, но по алфавиту идёт первым
        for i in range(40):
            ledger.upsert(
                AddressedFact(
                    kind="goal",
                    key=f"ааа_шум_{i:02d}",
                    content=f"шум номер {i} описание цели проекта",
                    first_turn=1,
                ),
                turn=1,
            )

        block = compactor.build_block()
        self.assertIn(
            "goal/ВАЖНАЯ_цель",
            block,
            "значимая цель вытеснена алфавитным шумом при усечении",
        )

    def test_block_limit_is_not_mutated(self):
        """Лимит блока — константа, а не состояние, раздуваемое навсегда."""
        compactor, ledger = self._make(block_tokens=200)
        for i in range(20):
            ledger.upsert(
                AddressedFact(
                    kind="goal",
                    key=f"цель_{i}",
                    content=f"модуль {i} для ядра памяти агента",
                    first_turn=1,
                )
            )
        compactor.build_block()
        self.assertEqual(
            compactor.block_tokens, 200, "лимит блока изменился после сборки"
        )


class TestFailureFeedback(unittest.TestCase):
    """Обратная связь «правка → результат»: модель видит, что сломалось.

    Дефект: правка файла и падение теста лежали в памяти раздельно,
    и агент не видел, что тест ломает именно его изменение.
    """

    def setUp(self) -> None:
        self.counter = HeuristicCounter()
        self.budget = BudgetManager(
            self.counter, Budget(num_ctx=4096, reserve_out=1024)
        )
        self.ledger = Ledger(max_tokens=10_000)
        self.compactor = Compactor(self.ledger, self.budget, block_tokens=500)

    def test_failure_links_to_last_edit(self):
        turns = [
            ("assistant", "Правлю src/auth.py, функция validate_password."),
            ("tool", "FAILED tests/test_auth.py exit code: 1"),
        ]
        for i, (role, text) in enumerate(turns, 1):
            self.compactor.ingest({"role": role, "content": text}, turn=i)

        failures = [f for f in self.ledger.all() if f.after]
        self.assertTrue(failures, "провал не связан с правкой")
        self.assertIn(
            "src/auth.py",
            failures[0].after,
            f"провал связан не с той правкой: {failures[0].after}",
        )

    def test_link_reaches_prompt(self):
        """Связь обязана дойти до промпта, а не остаться в ledger."""
        turns = [
            ("assistant", "Правлю src/auth.py"),
            ("tool", "FAILED test exit code: 1"),
        ]
        for i, (role, text) in enumerate(turns, 1):
            self.compactor.ingest({"role": role, "content": text}, turn=i)

        block = self.compactor.build_block()
        self.assertIn(
            "← после", block, "связь правка-провал не дошла до промпта"
        )

    def test_link_survives_restart(self):
        """Связь «провал после правки» обязана переживать рестарт.

        Дефект: поле after было в факте, но не в сериализации —
        после save/load связь исчезала (проверено: after='' после load).
        """
        import tempfile
        from pathlib import Path
        from .store import Store

        for i, (role, text) in enumerate(
            [
                ("assistant", "Правлю src/auth.py"),
                ("tool", "FAILED test exit code: 1"),
            ],
            1,
        ):
            self.compactor.ingest({"role": role, "content": text}, turn=i)

        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "ledger.json"
            store = Store(path)
            store.save_snapshot(self.ledger)
            restored = store.load(max_tokens=10_000)

        linked = [f for f in restored.all() if f.after]
        self.assertTrue(linked, "связь не пережила рестарт")
        self.assertIn("src/auth.py", linked[0].after)

    def test_success_is_not_linked(self):
        """Успешный прогон не должен помечаться как провал."""
        turns = [
            ("assistant", "Правлю src/auth.py"),
            ("tool", "все тесты прошли exit code: 0"),
        ]
        for i, (role, text) in enumerate(turns, 1):
            self.compactor.ingest({"role": role, "content": text}, turn=i)

        block = self.compactor.build_block()
        self.assertNotIn("exit=0 ← после", block, "успех помечен как провал")


class TestProvenance(unittest.TestCase):
    """Источник факта: память не должна выдавать сказанное за проверенное.

    Дефект: «exit code: 1» из ТЕКСТА модели сохранялось как будто ядро
    видело реальный прогон, и связывалось с правкой как факт.
    """

    def setUp(self) -> None:
        self.counter = HeuristicCounter()
        self.budget = BudgetManager(
            self.counter, Budget(num_ctx=4096, reserve_out=1024)
        )
        self.ledger = Ledger(max_tokens=10_000)
        self.compactor = Compactor(self.ledger, self.budget, block_tokens=500)

    def _ingest(self, role: str, text: str, turn: int) -> None:
        self.compactor.ingest({"role": role, "content": text}, turn=turn)

    def test_model_claim_is_not_linked(self):
        """Утверждение модели о провале не привязывается к правке."""
        self._ingest("assistant", "Правлю src/auth.py", 1)
        self._ingest("assistant", "тест упал, exit code: 1", 2)

        linked = [f for f in self.ledger.all() if f.after]
        self.assertEqual(
            linked, [], "утверждение модели сохранено как подтверждённый провал"
        )

    def test_tool_output_is_linked(self):
        """Реальный вывод инструмента — привязывается."""
        self._ingest("assistant", "Правлю src/auth.py", 1)
        self._ingest("tool", "FAILED test exit code: 1", 2)

        linked = [f for f in self.ledger.all() if f.after]
        self.assertTrue(linked, "реальный вывод инструмента не связан с правкой")
        self.assertIn("src/auth.py", linked[0].after)

    def test_source_is_set_by_role(self):
        """Роль сообщения определяет источник факта."""
        self._ingest("user", "Исправь src/auth.py", 1)
        sources = {f.source for f in self.ledger.all()}
        self.assertIn("user_said", sources, "источник не проставлен")

        self._ingest("tool", "exit code: 1", 2)
        sources = {f.source for f in self.ledger.all()}
        self.assertIn("tool_output", sources, "вывод инструмента не помечен")

    def test_source_survives_restart(self):
        """Источник переживает рестарт (как after)."""
        import tempfile
        from pathlib import Path
        from .store import Store

        self._ingest("tool", "FAILED test exit code: 1", 1)

        with tempfile.TemporaryDirectory() as td:
            store = Store(Path(td) / "ledger.json")
            store.save_snapshot(self.ledger)
            restored = store.load(max_tokens=10_000)

        sources = {f.source for f in restored.all()}
        self.assertIn("tool_output", sources, "источник потерян при рестарте")
        self.assertNotIn("unknown", sources, "источник сбросился в unknown")

    def test_confirmation_upgrades_source(self):
        """Реальный вывод повышает источник: сказанное становится подтверждённым.

        Дефект: вывод инструмента сливался в существующий факт «сказано
        моделью», и подтверждение терялось — провал так и оставался
        утверждением, а связь с правкой не возникала.
        """
        self._ingest("assistant", "Правлю src/auth.py", 1)
        self._ingest("assistant", "наверное exit code: 1", 2)

        claims = [f for f in self.ledger.all() if f.key.startswith("exit=1")]
        self.assertTrue(claims)
        self.assertEqual(claims[0].source, "model_said")
        self.assertEqual(claims[0].after, "", "связь до подтверждения не должна быть")

        self._ingest("tool", "FAILED test exit code: 1", 3)

        confirmed = [f for f in self.ledger.all() if f.key.startswith("exit=1")]
        self.assertEqual(len(confirmed), 1, "подтверждение создало дубль вместо слияния")
        self.assertEqual(
            confirmed[0].source, "tool_output", "источник не повысился при подтверждении"
        )
        self.assertIn(
            "src/auth.py", confirmed[0].after, "подтверждённый провал не связан с правкой"
        )

    def test_source_never_downgrades(self):
        """Источник не понижается: подтверждённое не станет «сказано»."""
        self._ingest("tool", "FAILED test exit code: 1", 1)
        self._ingest("assistant", "да, exit code: 1", 2)

        facts = [f for f in self.ledger.all() if f.key.startswith("exit=1")]
        self.assertTrue(facts)
        self.assertEqual(
            facts[0].source, "tool_output", "подтверждение понизилось до утверждения"
        )

    def test_block_marks_claim_vs_confirmed(self):
        """В промпте видно, что подтверждено, а что сказано."""
        self._ingest("assistant", "Правлю src/auth.py", 1)
        self._ingest("tool", "FAILED test exit code: 1", 2)
        block = self.compactor.build_block()
        self.assertIn("подтверждено", block, "метка подтверждения не дошла до промпта")

    def test_model_claim_marked_in_block(self):
        """Провал из текста модели помечен как сказанное."""
        self._ingest("assistant", "наверное exit code: 1", 1)
        block = self.compactor.build_block()
        self.assertIn("сказано", block, "утверждение модели не помечено в промпте")


class TestActionHistory(unittest.TestCase):
    """История собственных попыток модели: что она делала и чем кончилось.

    Дефект: вызов инструмента лежит в tool_calls, а content пуст.
    Экстрактор видел пустую строку, и после сброса окна модель не знала,
    что уже пробовала — повторяла провал снова и снова.
    """

    def setUp(self) -> None:
        self.counter = HeuristicCounter()
        self.budget = BudgetManager(
            self.counter, Budget(num_ctx=8192, reserve_out=2048)
        )
        self.ledger = Ledger(max_tokens=10_000)
        self.compactor = Compactor(self.ledger, self.budget, block_tokens=400)

    def _action(self, cmd: str) -> dict:
        return {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {
                    "id": "1",
                    "type": "function",
                    "function": {
                        "name": "terminal",
                        "arguments": f'{{"command": "{cmd}"}}',
                    },
                }
            ],
        }

    def test_action_extracted_from_tool_calls(self):
        """Действие модели обязано попасть в память из tool_calls."""
        n = self.compactor.ingest(self._action("pytest tests/test_auth.py"), turn=1)
        self.assertGreater(n, 0, "вызов инструмента не дал ни одного факта")

        actions = [f for f in self.ledger.all() if f.source == "model_action"]
        self.assertTrue(actions, "действие модели не сохранено")
        self.assertIn("pytest", actions[0].key)

    def test_attempts_count_repeats(self):
        """Повтор одного действия увеличивает счётчик попыток."""
        for t in (1, 3, 5):
            self.compactor.ingest(self._action("pytest tests/test_auth.py"), turn=t)

        actions = [f for f in self.ledger.all() if f.source == "model_action"]
        self.assertTrue(actions)
        self.assertEqual(
            actions[0].attempts, 3, f"попыток {actions[0].attempts}, ожидалось 3"
        )

    def test_outcome_fail_then_ok(self):
        """Исход записывается на действие: провал, затем успех."""
        self.compactor.ingest(self._action("pytest tests/test_auth.py"), turn=1)
        self.compactor.ingest(
            {"role": "tool", "content": "FAILED exit code: 1"}, turn=2
        )
        actions = [f for f in self.ledger.all() if f.source == "model_action"]
        self.assertEqual(actions[0].outcome, "fail", "провал не записан на действие")

        self.compactor.ingest(self._action("pytest tests/test_auth.py"), turn=3)
        self.compactor.ingest(
            {"role": "tool", "content": "all tests passed exit code: 0"}, turn=4
        )
        actions = [f for f in self.ledger.all() if f.source == "model_action"]
        self.assertEqual(actions[0].outcome, "ok", "успех не записан на действие")

    def test_outcome_write_does_not_inflate_attempts(self):
        """Запись исхода не считается новой попыткой."""
        self.compactor.ingest(self._action("pytest tests/x.py"), turn=1)
        self.compactor.ingest({"role": "tool", "content": "FAILED exit code: 1"}, turn=2)

        actions = [f for f in self.ledger.all() if f.source == "model_action"]
        self.assertEqual(
            actions[0].attempts, 1, "запись исхода завысила число попыток"
        )

    def test_history_reaches_prompt(self):
        """Модель видит свои попытки и исход после сброса окна."""
        for t in (1, 3):
            self.compactor.ingest(self._action("pytest tests/test_auth.py"), turn=t)
            self.compactor.ingest(
                {"role": "tool", "content": "FAILED exit code: 1"}, turn=t + 1
            )

        block = self.compactor.build_block()
        self.assertIn("попыток", block, "история попыток не дошла до промпта")
        self.assertIn("провал", block, "исход попытки не виден модели")

    def test_history_survives_restart(self):
        """Попытки и исход переживают рестарт."""
        import tempfile
        from pathlib import Path
        from .store import Store

        for t in (1, 3):
            self.compactor.ingest(self._action("pytest tests/x.py"), turn=t)
        self.compactor.ingest({"role": "tool", "content": "FAILED exit code: 1"}, turn=4)

        with tempfile.TemporaryDirectory() as td:
            store = Store(Path(td) / "ledger.json")
            store.save_snapshot(self.ledger)
            restored = store.load(max_tokens=10_000)

        actions = [f for f in restored.all() if f.source == "model_action"]
        self.assertTrue(actions, "действие потеряно при рестарте")
        self.assertEqual(actions[0].attempts, 2, "попытки потеряны при рестарте")
        self.assertEqual(actions[0].outcome, "fail", "исход потерян при рестарте")


class TestFailurePriority(unittest.TestCase):
    """Провал важнее успеха при равной релевантности.

    Почему: повторение неудачи дороже повторения успеха. Если модель
    после сброса окна видит успех выше провала, она с большой вероятностью
    повторит именно провал.
    """

    def setUp(self) -> None:
        self.counter = HeuristicCounter()
        self.budget = BudgetManager(
            self.counter, Budget(num_ctx=4096, reserve_out=1024)
        )

    def _pair(self, max_tokens: int):
        ledger = Ledger(max_tokens=max_tokens)
        compactor = Compactor(ledger, self.budget, block_tokens=400)
        ledger.upsert(
            AddressedFact(
                kind="tool",
                key="pytest tests/test_auth.py",
                content="тест авторизации",
                source="model_action",
                outcome="fail",
                attempts=3,
                first_turn=1,
            )
        )
        ledger.upsert(
            AddressedFact(
                kind="tool",
                key="pytest tests/test_db.py",
                content="тест базы данных",
                source="model_action",
                outcome="ok",
                attempts=1,
                first_turn=2,
            )
        )
        return ledger, compactor

    def test_fail_ranks_above_ok_in_block(self):
        """В блоке провал идёт выше успеха."""
        _ledger, compactor = self._pair(max_tokens=10_000)
        block = compactor.build_block()
        fail_pos = block.find("test_auth")
        ok_pos = block.find("test_db")
        self.assertGreater(fail_pos, -1, "провал не попал в блок")
        self.assertGreater(ok_pos, -1, "успех не попал в блок")
        self.assertLess(
            fail_pos, ok_pos, "успех оказался выше провала — модель повторит неудачу"
        )

    def test_fail_ranks_above_ok_in_cold_search(self):
        """В поиске по холодному слою провал тоже первый."""
        ledger, compactor = self._pair(max_tokens=3)
        ledger.evict()
        self.assertEqual(len(ledger.cold), 2, "оба действия должны быть в cold")

        found = compactor._recall_cold("тест")
        self.assertTrue(found, "поиск не нашёл ничего")
        self.assertEqual(
            found[0].outcome, "fail", "в поиске успех выше провала"
        )


if __name__ == "__main__":
    unittest.main(verbosity=2)
