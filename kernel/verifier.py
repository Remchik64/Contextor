"""Contextor Kernel — генеративный верификатор (библиотекарь).

Единственная часть ядра, где нужна модель. Она здесь не «пишет текст»,
а отвечает на проверяемые вопросы о состоянии памяти:

  - противоречит ли новое решение уже принятому?
  - существует ли упомянутый адрес во входном тексте?

Принципы (generator-validator gap):
  1. Модель верифицирует, а не порождает.
  2. Выход — строгий JSON по схеме. Невалидный ответ отбрасывается.
  3. Верификация якорей: цитата в evidence обязана быть подстрокой источника.
     Иначе это галлюцинация — ответ отбрасывается.
  4. Мягкая деградация: падение модели не ломает ядро (возвращается UNKNOWN).

Инварианты:
  V1. Невалидный JSON не меняет память.
  V2. Выдуманный evidence не принимается.
  V3. Верификатор не удаляет anchor — только помечает замену.
  V4. Ошибка модели -> UNKNOWN, работа продолжается.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from enum import Enum
from typing import Callable

from .model import AddressedFact

logger = logging.getLogger(__name__)


class Verdict(str, Enum):
    CONFIRMED = "confirmed"
    CONTRADICTED = "contradicted"
    SUPERSEDED = "superseded"
    UNKNOWN = "unknown"


_ALLOWED_VERDICTS = {v.value for v in Verdict}


@dataclass
class VerificationAnswer:
    verdict: Verdict
    reason: str = ""
    evidence: list[str] = field(default_factory=list)
    valid: bool = True
    error: str = ""

    @property
    def is_contradiction(self) -> bool:
        return self.valid and self.verdict in (
            Verdict.CONTRADICTED,
            Verdict.SUPERSEDED,
        )


CONTRADICTION_PROMPT = (
    "Ты — верификатор памяти. Сравни два решения и определи, противоречат ли они.\n"
    "Противоречие = взаимоисключающие утверждения об одном и том же: разные значения,\n"
    "разные технологии, разное поведение. Разная степень детализации — НЕ противоречие.\n\n"
    "СТАРОЕ: {old}\n"
    "НОВОЕ: {new}\n\n"
    "Ответь ТОЛЬКО JSON без пояснений:\n"
    '{{"verdict": "contradicted" | "confirmed", "reason": "кратко", '
    '"evidence": ["дословная цитата из СТАРОГО или НОВОГО"]}}\n'
    "evidence обязан быть дословной подстрокой одного из двух текстов."
)

ADDRESS_PROMPT = (
    "Ты — верификатор памяти. Проверь, есть ли указанный адрес в тексте.\n\n"
    "АДРЕС: {address}\n"
    "ТЕКСТ: {text}\n\n"
    "Ответь ТОЛЬКО JSON:\n"
    '{{"verdict": "confirmed" | "contradicted", "reason": "кратко", '
    '"evidence": ["дословная подстрока из ТЕКСТА"]}}'
)


class Verifier:
    """Верификатор состояния памяти.

    llm_call(prompt: str) -> str — любой адаптер (Ollama, HTTP, мок в тестах).
    """

    def __init__(
        self,
        llm_call: Callable[[str], str],
        max_evidence: int = 3,
        strict_evidence: bool = True,
    ) -> None:
        self._llm = llm_call
        self.max_evidence = max_evidence
        self.strict_evidence = strict_evidence
        self.calls = 0
        self.rejected = 0
        self.hallucinations = 0

    # ── парсинг и валидация ─────────────────────────────────

    @staticmethod
    def _parse_json(raw: str) -> dict | None:
        if not raw:
            return None
        try:
            parsed = json.loads(raw)
            return parsed if isinstance(parsed, dict) else None
        except json.JSONDecodeError:
            pass
        start, end = raw.find("{"), raw.rfind("}")
        if start >= 0 and end > start:
            try:
                parsed = json.loads(raw[start : end + 1])
                return parsed if isinstance(parsed, dict) else None
            except json.JSONDecodeError:
                pass
        return None

    def _validate(
        self, data: dict | None, source_texts: list[str]
    ) -> VerificationAnswer:
        """V1: схема. V2: evidence обязан быть подстрокой источника."""
        if not isinstance(data, dict):
            self.rejected += 1
            return VerificationAnswer(Verdict.UNKNOWN, valid=False, error="invalid_json")

        verdict_raw = str(data.get("verdict", "")).strip().lower()
        if verdict_raw not in _ALLOWED_VERDICTS:
            self.rejected += 1
            return VerificationAnswer(
                Verdict.UNKNOWN, valid=False, error=f"bad_verdict:{verdict_raw[:20]}"
            )

        evidence_raw = data.get("evidence") or []
        if not isinstance(evidence_raw, list):
            evidence_raw = [evidence_raw]
        evidence = [str(e) for e in evidence_raw if str(e).strip()][: self.max_evidence]

        if self.strict_evidence and evidence:
            haystack = " ".join(source_texts).lower()
            verified: list[str] = []
            for quote in evidence:
                if quote.strip().lower() in haystack:
                    verified.append(quote)
                else:
                    # V2: цитата, которой нет в источнике, — галлюцинация.
                    self.hallucinations += 1
                    logger.warning("[verifier] hallucinated evidence: %r", quote[:80])
            if not verified:
                self.rejected += 1
                return VerificationAnswer(
                    Verdict.UNKNOWN, valid=False, error="unverified_evidence"
                )
            evidence = verified

        return VerificationAnswer(
            verdict=Verdict(verdict_raw),
            reason=str(data.get("reason", ""))[:300],
            evidence=evidence,
            valid=True,
        )

    # ── вызов модели ────────────────────────────────────────

    def _ask(self, prompt: str, sources: list[str]) -> VerificationAnswer:
        self.calls += 1
        try:
            raw = self._llm(prompt)
        except Exception as e:  # V4: мягкая деградация
            logger.warning("[verifier] llm failed: %s", e)
            return VerificationAnswer(Verdict.UNKNOWN, valid=False, error=f"llm_error:{e}")
        return self._validate(self._parse_json(raw), sources)

    # ── проверки ────────────────────────────────────────────

    def check_contradiction(
        self, old: AddressedFact, new: AddressedFact
    ) -> VerificationAnswer:
        """Противоречат ли два решения. Модель вызывается, ответ валидируется."""
        prompt = CONTRADICTION_PROMPT.format(old=old.content[:600], new=new.content[:600])
        return self._ask(prompt, [old.content, new.content])

    def check_address(
        self, fact: AddressedFact, source_text: str
    ) -> VerificationAnswer:
        """Существует ли адрес факта в исходном тексте.

        Детерминированно, БЕЗ вызова модели: проверка подстроки — это операция
        сравнения, а не суждения. Тест показал: если отдать её модели, она
        подтверждает выдуманный путь, потому что цитата есть в тексте, но не
        является адресом.
        """
        if not fact.key:
            return VerificationAnswer(Verdict.UNKNOWN, valid=False, error="empty_address")
        if fact.key.lower() in source_text.lower():
            return VerificationAnswer(
                Verdict.CONFIRMED,
                reason="address present in source",
                evidence=[fact.key],
            )
        self.hallucinations += 1
        return VerificationAnswer(
            Verdict.CONTRADICTED,
            reason="address absent from source",
            valid=False,
            error="address_not_in_source",
        )

    # ── применение к ledger ─────────────────────────────────

    def resolve_decision(
        self, old: AddressedFact, new: AddressedFact, ledger
    ) -> VerificationAnswer:
        """При противоречии сохранить историю: старое -> версионированный адрес.

        V3: факт не удаляется. Но и не затирается: если оставить старый по тому
        же адресу и сделать upsert нового, пометка «заменено» исчезнет
        (проверено тестом — история решений терялась).
        """
        answer = self.check_contradiction(old, new)
        if not answer.is_contradiction:
            return answer

        suffix = " [заменено]"
        if not old.content.endswith(suffix):
            old.content = (old.content + suffix)[:600]

        # Старое уходит на версионированный адрес: остаётся в памяти,
        # но больше не выдаётся за актуальное.
        archived = AddressedFact(
            kind=old.kind,
            key=f"{old.key}@v{old.version}",
            content=old.content,
            file=old.file,
            symbol=old.symbol,
            lines=old.lines,
            tier="anchor" if old.is_anchor else old.tier,
        )
        ledger.upsert(archived)
        ledger.upsert(new)
        return answer

    def stats(self) -> dict:
        return {
            "calls": self.calls,
            "rejected": self.rejected,
            "hallucinations": self.hallucinations,
            "accept_rate": round((self.calls - self.rejected) / self.calls, 3)
            if self.calls
            else 0.0,
        }
