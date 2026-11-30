"""Contextor Kernel — тесты гибридного поиска забытого.

Проверяют то, что нельзя проверить без сети иначе: деградацию без модели,
кэш векторов и ранжирование. Эмбеддер подменяется функцией — тесты
проходят без Ollama и без интернета.

Запуск: python -m unittest kernel.test_recall -v
"""

from __future__ import annotations

import unittest

from .model import AddressedFact
from .recall import HybridRecall, lexical_score


def fake_embed_factory(table: dict[str, list[float]]):
    """Эмбеддер по таблице: ищет подстроку в ключах и возвращает вектор.

    Позволяет задать «смысл» явно, не поднимая модель.
    """

    def embed(text: str) -> list[float] | None:
        low = text.lower()
        for key, vec in table.items():
            if key in low:
                return vec
        return [0.0, 0.0, 1.0]  # ни на что не похоже

    return embed


def fact(kind: str, key: str, content: str) -> AddressedFact:
    return AddressedFact(kind=kind, key=key, content=content, first_turn=1)


class TestLexicalFallback(unittest.TestCase):
    """R1: без эмбеддера поиск обязан работать по словам."""

    def test_works_without_embedder(self):
        recall = HybridRecall(embed=None)
        facts = [
            fact("file", "src/auth.py", "модуль авторизации пользователей"),
            fact("file", "src/db.py", "подключение к базе данных SQLite"),
        ]
        found = recall.find("где хранится база данных", facts)
        self.assertTrue(found, "лексический поиск не нашёл ничего без модели")
        self.assertEqual(found[0][1].key, "src/db.py")

    def test_lexical_score_matches_stem(self):
        """«авторизация» должна находить «авторизации»."""
        f = fact("file", "src/auth.py", "модуль авторизации")
        score = lexical_score("как сделана авторизация", f)
        self.assertGreater(score, 0.0, "основа слова не найдена")

    def test_no_match_returns_empty(self):
        recall = HybridRecall(embed=None)
        facts = [fact("file", "src/auth.py", "авторизация")]
        found = recall.find("рецепт борща с капустой", facts)
        self.assertEqual(found, [], "нашлось то, чего нет")


class TestEmbedderFailure(unittest.TestCase):
    """R3: падение модели не роняет поиск."""

    def test_broken_embedder_falls_back_to_lexical(self):
        def broken(text: str):
            raise RuntimeError("модель недоступна")

        recall = HybridRecall(embed=broken)
        facts = [fact("file", "src/auth.py", "модуль авторизации")]
        found = recall.find("авторизация", facts)
        self.assertTrue(found, "при падении модели поиск не откатился на лексику")
        self.assertGreater(recall.failures, 0, "падение не учтено в статистике")


class TestVectorCache(unittest.TestCase):
    """R2: модель не зовётся повторно на тот же текст."""

    def test_vectors_are_cached(self):
        calls = {"n": 0}

        def counting(text: str):
            calls["n"] += 1
            return [1.0, 0.0, 0.0]

        recall = HybridRecall(embed=counting)
        facts = [fact("file", "src/a.py", "факт")]
        recall.find("вопрос", facts)
        after_first = calls["n"]
        recall.find("вопрос", facts)
        self.assertEqual(
            calls["n"], after_first, "векторы не кэшируются: модель зовётся повторно"
        )


class TestHybridRanking(unittest.TestCase):
    """Смысл и лексика вместе разводят близкие адреса кода."""

    def test_semantic_finds_paraphrase(self):
        """Вопрос без точных имён обязан найти адрес по смыслу."""
        table = {
            "проверка пароля": [1.0, 0.0, 0.0],
            "база данных": [0.0, 1.0, 0.0],
            "как у нас сделана проверка": [1.0, 0.0, 0.0],
            "где хранится база": [0.0, 1.0, 0.0],
        }
        recall = HybridRecall(embed=fake_embed_factory(table))
        facts = [
            fact("symbol", "validate_password", "проверка пароля на сложность"),
            fact("file", "src/db.py", "база данных SQLite"),
        ]

        found = recall.find("как у нас сделана проверка", facts)
        self.assertTrue(found, "перефраз не найден")
        self.assertEqual(found[0][1].key, "validate_password")

        found = recall.find("где хранится база", facts)
        self.assertEqual(found[0][1].key, "src/db.py")

    def test_lexical_bonus_breaks_tie(self):
        """При равном смысле выигрывает тот, где совпало слово."""
        table = {
            "одинаковый смысл": [1.0, 0.0, 0.0],
            "вопрос про пароль": [1.0, 0.0, 0.0],
        }
        recall = HybridRecall(embed=fake_embed_factory(table))
        facts = [
            fact("file", "src/a.py", "одинаковый смысл"),
            fact("symbol", "password_check", "одинаковый смысл пароль"),
        ]
        found = recall.find("вопрос про пароль", facts)
        self.assertTrue(found)
        self.assertEqual(
            found[0][1].key,
            "password_check",
            "лексический бонус не развёл равные по смыслу факты",
        )


if __name__ == "__main__":
    unittest.main(verbosity=2)
