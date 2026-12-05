"""Contextor Kernel — проверка устойчивости к отказам.

Обычные тесты проверяют: правильный вход → правильный выход.
Эти проверяют другое: битый вход не роняет ядро и не теряет память
молча. Критерий, который они защищают:

  «ядро не падает при любых раскладах»

Каждая провокация — отдельный тест. Если тест падает, значит заявление
о живучести стало ложью.

Запуск: python -m unittest kernel.test_chaos -v
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from .budget import Budget, BudgetManager, HeuristicCounter
from .compact import Compactor
from .model import AddressedFact, Ledger
from .store import Store


def make_compactor(num_ctx: int = 2048, block_tokens: int = 300):
    ledger = Ledger(max_tokens=10_000)
    budget = BudgetManager(
        HeuristicCounter(), Budget(num_ctx=num_ctx, reserve_out=num_ctx // 4)
    )
    return Compactor(ledger, budget, block_tokens=block_tokens), ledger


class TestCorruptedStorage(unittest.TestCase):
    """Порча файлов памяти не должна терять данные молча."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _seed(self, store: Store, key: str = "src/a.py") -> AddressedFact:
        fact = AddressedFact(kind="file", key=key, content="x", first_turn=1)
        store.append(fact, turn=1)
        ledger = Ledger(max_tokens=1000)
        ledger.upsert(fact, turn=1)
        store.save_snapshot(ledger)
        return fact

    def test_truncated_snapshot_recovers_from_journal(self):
        """Снапшот обрезан на середине — журнал спасает память."""
        path = self.dir / "ledger.json"
        store = Store(path)
        self._seed(store)

        snap = path.with_name(path.name + ".snapshot.json")
        snap.write_text(snap.read_text(encoding="utf-8")[:40], encoding="utf-8")

        restored = store.load(max_tokens=1000)
        self.assertGreater(
            restored.size(), 0, "битый снапшот потерял память, хотя журнал цел"
        )
        self.assertEqual(restored.all()[0].key, "src/a.py")

    def test_garbage_journal_does_not_crash(self):
        """Мусорные строки журнала пропускаются, чтение продолжается."""
        path = self.dir / "ledger.json"
        store = Store(path)
        self._seed(store)

        journal = path.with_name(path.name + ".jsonl")
        with open(journal, "a", encoding="utf-8") as f:
            f.write('это не json\n{}\n{"event":"upsert"}\n')

        restored = store.load(max_tokens=1000)  # не должно бросить
        self.assertGreaterEqual(restored.size(), 1)

    def test_empty_files_are_fine(self):
        """Пустые файлы памяти не ломают загрузку."""
        path = self.dir / "ledger.json"
        store = Store(path)
        path.with_name(path.name + ".snapshot.json").write_text("", encoding="utf-8")
        path.with_name(path.name + ".jsonl").write_text("", encoding="utf-8")

        restored = store.load(max_tokens=1000)
        self.assertEqual(restored.size(), 0)


class TestHostileInput(unittest.TestCase):
    """Враждебный ввод не должен ронять ядро или раздувать блок."""

    def test_huge_message_is_bounded(self):
        """Сообщение 1 МБ: окно не переполняется, блок мал."""
        compactor, ledger = make_compactor()
        huge = "x" * 1_000_000 + " src/huge.py "
        compactor.ingest({"role": "user", "content": huge}, turn=1)

        block = compactor.build_block()
        self.assertLess(
            len(block), 3000, "блок раздулся от огромного сообщения"
        )

    def test_empty_and_none_content(self):
        """Пустая строка и None не ломают ingest."""
        compactor, _ledger = make_compactor()
        self.assertEqual(compactor.ingest({"role": "user", "content": ""}, 1), 0)
        self.assertEqual(compactor.ingest({"role": "user", "content": None}, 2), 0)

    def test_empty_message_dict(self):
        """Пустой словарь сообщения не роняет ingest."""
        compactor, _ledger = make_compactor()
        self.assertEqual(compactor.ingest({}, 1), 0)

    def test_malformed_tool_calls(self):
        """Кривые tool_calls не роняют ingest."""
        compactor, ledger = make_compactor()
        cases = [
            {"role": "assistant", "content": "", "tool_calls": "не список"},
            {"role": "assistant", "content": "", "tool_calls": [None]},
            {"role": "assistant", "content": "", "tool_calls": [{"function": {}}]},
            {"role": "assistant", "content": "", "tool_calls": [
                {"function": {"name": "terminal", "arguments": "не json"}}
            ]},
        ]
        for i, msg in enumerate(cases, 1):
            compactor.ingest(msg, turn=i)  # не должно бросить

        block = compactor.build_block()
        self.assertLess(len(block), 3000, "кривые tool_calls раздули блок")


class TestBlockBomb(unittest.TestCase):
    """Много целей не должны съесть окно."""

    def test_many_anchors_capped(self):
        """300 целей при окне 2048: блок укладывается в потолок."""
        compactor, ledger = make_compactor(num_ctx=2048, block_tokens=300)
        for i in range(300):
            ledger.upsert(
                AddressedFact(
                    kind="goal",
                    key=f"цель_{i}",
                    content=f"цель номер {i}: реализовать модуль ядра",
                    first_turn=1,
                )
            )

        block = compactor.build_block()
        tokens = compactor.budget.counter.count(block)
        available = 2048 - compactor.budget.budget.reserve_out
        self.assertLessEqual(tokens, available, "блок съел всё окно")


if __name__ == "__main__":
    unittest.main(verbosity=2)
