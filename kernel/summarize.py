"""Contextor Kernel — прозаический конспект выброшенной истории.

Единственное место ядра, где модель ПОРОЖДАЕТ текст. Поэтому ограничений
здесь больше, чем где-либо:

  S1. Вызывается только на компакции — редко, а не каждый ход.
  S2. Вход — только выброшенные сообщения, не вся история.
  S3. Выход жёстко ограничен max_tokens.
  S4. Модель не имеет права придумывать адреса: всё, что похоже на путь
      или символ и отсутствует во входе, вычищается.
  S5. Падение модели не ломает ядро: конспект = None, память работает.

Почему проверка адресов (S4) обязательна: конспект — это свободный текст,
а свободный текст модели уже один раз подвёл (выдуманный src/loop.rs).
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from typing import Callable

logger = logging.getLogger(__name__)

SUMMARIZE_PROMPT = (
    "Сожми фрагмент истории разработки в краткий конспект.\n\n"
    "Правила:\n"
    "- Не более {max_words} слов.\n"
    "- Только факты из текста. Не додумывай.\n"
    "- Сохрани имена файлов, функций и решений, если они есть в тексте.\n"
    "- Не используй вводных фраз, пиши по делу.\n\n"
    "ИСТОРИЯ:\n{history}\n\n"
    "КОНСПЕКТ:"
)

# Что считаем «адресом» в конспекте: пути и идентификаторы с подчёркиванием.
_ADDRESS_LIKE = re.compile(r"[\w./\\-]*\.[A-Za-z0-9]{1,8}\b|\b[a-z_]+_[a-z0-9_]+\b")


@dataclass
class SummaryResult:
    """Результат конспекта. text=None означает «модель не справилась»."""

    text: str | None = None
    removed_addresses: list[str] = field(default_factory=list)
    error: str = ""

    @property
    def ok(self) -> bool:
        return bool(self.text)


class Summarizer:
    """Сжимает выброшенную историю в связный текст.

    llm_call(prompt: str) -> str — адаптер модели (Ollama, мок в тестах).
    """

    def __init__(
        self,
        llm_call: Callable[[str], str] | None,
        max_words: int = 120,
        max_input_chars: int = 6000,
    ) -> None:
        self._llm = llm_call
        self.max_words = max_words
        self.max_input_chars = max_input_chars
        self.calls = 0
        self.failures = 0
        self.removed_total = 0

    # ── проверка адресов (S4) ───────────────────────────────

    @staticmethod
    def _strip_invented_addresses(text: str, source: str) -> tuple[str, list[str]]:
        """Убрать из конспекта адреса, которых не было во входе.

        Это защита от той же галлюцинации, что модель выдала в прогоне:
        уверенный, правдоподобный, несуществующий путь.
        """
        source_low = source.lower()
        removed: list[str] = []

        def repl(match: re.Match) -> str:
            token = match.group(0)
            if token.lower() in source_low:
                return token
            removed.append(token)
            return ""

        cleaned = _ADDRESS_LIKE.sub(repl, text)
        # подчистить двойные пробелы после удаления
        cleaned = re.sub(r"\s{2,}", " ", cleaned).strip()
        return cleaned, removed

    # ── генерация ───────────────────────────────────────────

    def summarize(self, messages: list[dict]) -> SummaryResult:
        """Сжать выброшенные сообщения. Ничего не пишет в ledger."""
        if self._llm is None:
            return SummaryResult(error="no_llm")

        history = "\n".join(
            f"{m.get('role', 'user')}: {str(m.get('content', ''))[:500]}"
            for m in messages
            if str(m.get("content", "")).strip()
        )[: self.max_input_chars]

        if not history.strip():
            return SummaryResult(error="empty_history")

        prompt = SUMMARIZE_PROMPT.format(max_words=self.max_words, history=history)
        self.calls += 1

        try:
            raw = self._llm(prompt)
        except Exception as e:  # S5
            self.failures += 1
            logger.warning("[summarize] llm failed: %s", e)
            return SummaryResult(error=f"llm_error:{e}")

        text = (raw or "").strip()
        if not text:
            self.failures += 1
            return SummaryResult(error="empty_answer")

        # Ограничение длины (S3): режем по словам, а не по символам.
        words = text.split()
        if len(words) > self.max_words:
            text = " ".join(words[: self.max_words])

        # Проверка адресов (S4)
        text, removed = self._strip_invented_addresses(text, history)
        self.removed_total += len(removed)
        if removed:
            logger.warning("[summarize] removed invented addresses: %s", removed[:5])

        if not text.strip():
            self.failures += 1
            return SummaryResult(error="all_content_removed", removed_addresses=removed)

        return SummaryResult(text=text, removed_addresses=removed)

    def stats(self) -> dict:
        return {
            "calls": self.calls,
            "failures": self.failures,
            "removed_invented": self.removed_total,
            "ok_rate": round((self.calls - self.failures) / self.calls, 3)
            if self.calls
            else 0.0,
        }
