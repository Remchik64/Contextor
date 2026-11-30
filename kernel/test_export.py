"""Contextor Kernel — тесты переноса памяти.

Проверяют то, что нельзя проверить глазами: целостность копии,
обнаружение повреждения и сохранность кириллицы при переносе.

Запуск: python -m unittest kernel.test_export -v
"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from .export import (
    ExportError,
    export_memory,
    import_memory,
    inspect_export,
    verify_export,
)
from .model import AddressedFact, Ledger


def make_ledger() -> Ledger:
    led = Ledger(max_tokens=1000)
    led.upsert(
        AddressedFact(
            kind="goal", key="цель проекта", content="ядро памяти для агентов", first_turn=1
        ),
        turn=1,
    )
    led.upsert(
        AddressedFact(kind="file", key="src/auth.py", content="авторизация", first_turn=2),
        turn=2,
    )
    led.upsert(
        AddressedFact(
            kind="tool",
            key="exit=1",
            content="FAILED",
            first_turn=3,
            after="file:src/auth.py",
        ),
        turn=3,
    )
    return led


class TestExportImport(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_roundtrip_preserves_facts(self):
        """Экспорт и импорт возвращают ту же память."""
        led = make_ledger()
        folder = export_memory(led, self.dir)
        restored = import_memory(folder)

        self.assertEqual(restored.size(), led.size(), "потеряны факты при переносе")
        self.assertEqual(restored.current_turn, led.current_turn)
        keys = {f.key for f in restored.all()}
        self.assertIn("src/auth.py", keys)
        self.assertIn("цель проекта", keys)

    def test_cyrillic_survives(self):
        """E5: кириллица переживает перенос без искажений."""
        led = make_ledger()
        folder = export_memory(led, self.dir)
        restored = import_memory(folder)

        goals = [f for f in restored.all() if f.kind == "goal"]
        self.assertTrue(goals)
        self.assertEqual(goals[0].content, "ядро памяти для агентов")

    def test_link_survives_export(self):
        """Связь «провал после правки» переживает перенос."""
        led = make_ledger()
        folder = export_memory(led, self.dir)
        restored = import_memory(folder)

        linked = [f for f in restored.all() if f.after]
        self.assertTrue(linked, "связь потерялась при переносе")
        self.assertEqual(linked[0].after, "file:src/auth.py")

    def test_source_unchanged(self):
        """E1: экспорт не меняет исходную память."""
        led = make_ledger()
        before = {f.address for f in led.all()}
        before_turn = led.current_turn
        export_memory(led, self.dir)
        self.assertEqual({f.address for f in led.all()}, before)
        self.assertEqual(led.current_turn, before_turn)

    def test_digest_is_stable(self):
        """E2: одинаковое состояние даёт одинаковую сумму."""
        led = make_ledger()
        f1 = export_memory(led, self.dir)
        f2 = export_memory(led, self.dir)
        d1 = inspect_export(f1)["digest"]
        d2 = inspect_export(f2)["digest"]
        self.assertEqual(d1, d2, "сумма зависит от времени, а не от содержимого")


class TestIntegrity(unittest.TestCase):
    """E3: повреждённая копия не восстанавливается молча."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_valid_export_passes(self):
        folder = export_memory(make_ledger(), self.dir)
        ok, reason = verify_export(folder)
        self.assertTrue(ok, reason)

    def test_corrupted_memory_detected(self):
        folder = export_memory(make_ledger(), self.dir)
        memory_path = folder / "memory.json"
        data = json.loads(memory_path.read_text(encoding="utf-8"))
        data["facts"][0]["content"] = "подменённый текст"
        memory_path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")

        ok, reason = verify_export(folder)
        self.assertFalse(ok, "подмена содержимого не обнаружена")
        self.assertIn("контрольная сумма", reason)

    def test_import_refuses_corrupted(self):
        folder = export_memory(make_ledger(), self.dir)
        memory_path = folder / "memory.json"
        data = json.loads(memory_path.read_text(encoding="utf-8"))
        data["facts"] = []
        memory_path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")

        with self.assertRaises(ExportError):
            import_memory(folder)

    def test_missing_manifest_raises(self):
        empty = self.dir / "пусто"
        empty.mkdir()
        with self.assertRaises(ExportError):
            inspect_export(empty)

    def test_broken_json_raises(self):
        folder = export_memory(make_ledger(), self.dir)
        (folder / "manifest.json").write_text("{ это не json", encoding="utf-8")
        with self.assertRaises(ExportError):
            inspect_export(folder)


class TestFolderLayout(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_creates_manifest_and_memory(self):
        folder = export_memory(make_ledger(), self.dir)
        self.assertTrue((folder / "manifest.json").exists())
        self.assertTrue((folder / "memory.json").exists())

    def test_does_not_overwrite_previous(self):
        """Два экспорта подряд не затирают друг друга."""
        f1 = export_memory(make_ledger(), self.dir)
        f2 = export_memory(make_ledger(), self.dir)
        self.assertNotEqual(f1, f2, "второй экспорт затёр первый")
        self.assertTrue(f1.exists())
        self.assertTrue(f2.exists())


if __name__ == "__main__":
    unittest.main(verbosity=2)
