"""Contextor Kernel — компакция (обнуление буфера с сохранением памяти).

Это и есть «ядро» в одном файле: событие, после которого генератор теряет историю,
но не теряет нить.

Порядок гарантирован инвариантом C1:
  1. детерминированный проход по выброшенным сообщениям → факты;
  2. upsert в ledger (anchors защищены);
  3. сборка блока из ledger;
  4. хвост истории остаётся;
  5. новый промпт = [system] + [block] + [tail].

C2. Блок собирается ДО того, как генератор его увидит.
C3. Компакция атомарна: либо новый промпт целиком, либо старый.
C4. Компакция не читает сеть и не вызывает модель.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from . import extract as ex
from .budget import BudgetManager, Mode
from .model import AddressedFact, Ledger


@dataclass
class CompactionReport:
    """Что произошло при компакции. Всё измеримо."""

    turn: int
    mode: str
    fill_before: float
    fill_after: float
    messages_before: int
    messages_after: int
    facts_absorbed: int = 0
    facts_total: int = 0
    anchors: int = 0
    dropped_messages: int = 0
    block_tokens: int = 0

    def to_dict(self) -> dict:
        return self.__dict__.copy()


class Compactor:
    """Собирает блок памяти и сжимает историю под бюджет."""

    def __init__(
        self,
        ledger: Ledger,
        budget: BudgetManager,
        block_tokens: int = 1000,
        keep_messages: int = 4,
        verifier=None,
        dedup=None,
        summarizer=None,
    ) -> None:
        self.ledger = ledger
        self.budget = budget
        self.block_tokens = block_tokens
        self.keep_messages = keep_messages
        # Верификатор, дедупликатор и конспект опциональны:
        # ядро работает и без моделей (мягкая деградация).
        self.verifier = verifier
        self.dedup = dedup
        self.summarizer = summarizer
        self.verified_conflicts = 0
        self.contradictions_found = 0
        self.dedup_merges = 0
        self.summaries_created = 0

    # ── блок памяти ──────────────────────────────────────────

    def build_block(self, query: str | None = None) -> str:
        """Собрать блок для системного префикса. Никакой модели.

        Если задан query — режим ENRICH: подтягиваем релевантные факты из
        холодного слоя. Без этого забытое остаётся на диске и до модели не доходит
        (бенчмарк показал in_prompt_block_pct = 0.0 без этой ветки).
        """
        anchors = [f for f in self.ledger.all() if f.is_anchor]
        anchors.sort(key=lambda f: (f.kind, f.key))

        parts: list[str] = []
        if anchors:
            parts.append("[Memory — invariants]")
            for f in anchors:
                parts.append(f"- {f.kind}/{f.key}: {f.content}")

        # ENRICH идёт ПЕРЕД адресами намеренно: обрезка по бюджету срезает
        # хвост блока. Если recalled ставить последней, она срезается первой —
        # и забытое до модели не доходит (проверено: enrich_recall_pct = 0.0).
        if query:
            cold_hits = [
                f
                for f in self.ledger.cold.values()
                if query.lower() in (f.key + " " + (f.file or "") + " " + f.content).lower()
                or any(t in f.key.lower() for t in query.lower().split() if len(t) >= 3)
            ]
            cold_hits.sort(key=lambda f: f.weight(self.ledger.current_turn), reverse=True)
            if cold_hits:
                parts.append("")
                parts.append("[Memory — recalled]")
                for f in cold_hits[:10]:
                    loc = f.key
                    if f.lines:
                        loc += f" {f.lines[0]}-{f.lines[1]}"
                    parts.append(f"- {f.kind} {loc}")

        # Пункт 2: шум не вытесняет значимое, но и не выкидывается совсем.
        # Сначала адреса, с которыми работали (has_action) или которые
        # повторялись; остальные — ниже, в пределах бюджета блока.
        others = [f for f in self.ledger.all() if not f.is_anchor]
        significant = [f for f in others if f.has_action or f.seen_count > 1]
        minor = [f for f in others if not (f.has_action or f.seen_count > 1)]
        for lst in (significant, minor):
            lst.sort(key=lambda f: f.weight(self.ledger.current_turn), reverse=True)
        addresses = significant + minor

        if addresses:
            parts.append("")
            parts.append("[Memory — addresses]")
            for f in addresses:
                loc = f.key
                if f.lines:
                    loc += f" {f.lines[0]}-{f.lines[1]}"
                # Конспект — это проза: без текста он бесполезен модели.
                # Проверено тестом: в блоке был только ключ «note summary turn 10».
                if f.kind == "note":
                    parts.append(f"- {f.kind}: {f.content}")
                else:
                    parts.append(f"- {f.kind} {loc}")

        block = "\n".join(parts)
        # жёсткий бюджет блока: обрезаем по границе строки, не по символу
        while self.budget.counter.count(block) > self.block_tokens and "\n" in block:
            block = block.rsplit("\n", 1)[0]
        return block

    def assemble(
        self, prefix: str, messages: list[dict], query: str = ""
    ) -> tuple[str, list[dict]]:
        """Собрать финальный промпт: [prefix] + [block] + [messages].

        Блок инжектируется ВСЕГДА, не только на компакции. Иначе при большом
        num_ctx компакции не случаются и память вообще не доходит до модели:
        прогон при 8192 дал 0 компакций и ответ без памяти (main.py).
        Это разные скорости: ledger обновляется каждый ход, блок — тоже,
        а сжатие истории — редкое событие.
        """
        block = self.build_block(query=query or None)
        if block:
            base = prefix.split("\n\n[Memory", 1)[0]
            new_prefix = f"{base}\n\n{block}" if base else block
        else:
            new_prefix = prefix
        return new_prefix, list(messages)

    def _find_related_decision(
        self,
        fact: AddressedFact,
        min_overlap: int = 2,
        kind: str = "decision",
    ):
        """Найти уже принятый факт того же вида на ту же тему.

        Сравнение по пересечению значимых терминов, а не по равенству адреса:
        «...токен живёт 30 минут» и «...токен живёт 24 часа» — одно решение
        с разными значениями, значит конфликт должен быть найден.
        Для goal/contract порог ниже: уточнение цели сохраняет общую тему.
        """
        new_terms = set(fact.terms)
        if not new_terms:
            return None
        best = None
        best_overlap = 0
        for other in self.ledger.all():
            if other.kind != kind or other.address == fact.address:
                continue
            overlap = len(new_terms & set(other.terms))
            if overlap >= min_overlap and overlap > best_overlap:
                best, best_overlap = other, overlap
        return best

    # ── пошаговое поглощение ─────────────────────────────────

    def ingest(self, message: dict, turn: int) -> int:
        """Детерминированно разобрать ОДИН ход и записать адреса в ledger.

        Это «быстрая скорость» из видения: бесплатно, каждый ход, без модели.
        Компакция потом добирает то, что осталось в выброшенных сообщениях.
        """
        self.ledger.current_turn = max(self.ledger.current_turn, turn)
        text = str(message.get("content", ""))
        if not text:
            return 0
        res = ex.extract(text, role=message.get("role", "user"))
        for fact in res.facts:
            # Дедуп: только для goal/contract/note и только если не пришёл
            # через действие (иначе можно склеить разные задачи).
            if self.dedup is not None and not fact.has_action:
                duplicate = self.dedup.find_duplicate(fact, self.ledger)
                if duplicate is not None:
                    self.dedup.merge(duplicate, fact, self.ledger)
                    self.dedup_merges += 1
                    continue
            # Верификатор зовём ТОЛЬКО при конфликте anchor-фактов:
            # вызов 9B стоит 2-6 с, поэтому недопустим на каждом факте.
            if self.verifier is not None and fact.kind in {"decision", "goal", "contract"}:
                # Для decision ключ темы может различаться («30 минут» vs
                # «24 часа»), поэтому ищем по пересечению терминов. Для
                # goal/contract адрес и есть тема: ищем по нему.
                # Для decision порог 2: «30 минут» и «24 часа» — одна тема.
                # Для goal/contract порог 1: уточнение цели сохраняет хотя бы
                # один общий термин («нужно», «проект», «реализовать»).
                min_overlap = 2 if fact.kind == "decision" else 1
                existing = self._find_related_decision(
                    fact, min_overlap=min_overlap, kind=fact.kind
                )
                if existing is not None and existing.content.strip() != fact.content.strip():
                    self.verified_conflicts += 1
                    answer = self.verifier.resolve_decision(
                        existing, fact, self.ledger
                    )
                    if answer.is_contradiction:
                        self.contradictions_found += 1
                    continue
            self.ledger.upsert(fact, turn=turn)
        return len(res.facts)

    # ── поглощение выброшенного ──────────────────────────────

    def absorb(self, messages: list[dict], turn: int) -> int:
        """Детерминированно превратить сообщения в факты ledger. Возвращает число.\n
        Модель не вызывается. Всё, что здесь появляется, есть в тексте.
        """
        absorbed = 0
        for m in messages:
            role = m.get("role", "user")
            text = str(m.get("content", ""))
            if not text:
                continue
            res = ex.extract(text, role=role)
            for fact in res.facts:
                self.ledger.upsert(fact, turn=turn)
                absorbed += 1
        return absorbed

    # ── компакция ────────────────────────────────────────────

    def compact(
        self,
        prefix: str,
        messages: list[dict],
        turn: int,
        force: bool = False,
    ) -> tuple[str, list[dict], CompactionReport | None]:
        """Сжать, если нужно. Возвращает (prefix, messages, report|None).

        Если компакция не нужна — report=None и вход возвращается как есть.
        """
        self.ledger.current_turn = max(self.ledger.current_turn, turn)
        fill_before = self.budget.fill(prefix, messages)
        mode = self.budget.mode(fill_before)

        if not force and mode not in (Mode.COMPRESS, Mode.ABORT):
            return prefix, messages, None

        tail = self.budget.keep_last_messages(messages, keep=self.keep_messages)
        # Считаем по длине, а не по равенству: одинаковые сообщения не должны
        # ломать определение выброшенного (это был реальный риск потери данных).
        n_dropped = max(0, len(messages) - len(tail))
        dropped = list(messages[:n_dropped])

        absorbed = self.absorb(dropped, turn)

        # Конспект выброшенного: единственное место, где модель порождает
        # текст. Сжатие истории (S1) — редкое событие, не каждый ход.
        if self.summarizer is not None and dropped:
            res = self.summarizer.summarize(dropped)
            if res.ok:
                self.ledger.upsert(
                    AddressedFact(
                        kind="note",
                        key=f"summary turn {turn}",
                        content=res.text,
                    ),
                    turn=turn,
                )
                self.summaries_created += 1

        block = self.build_block()

        new_prefix = prefix
        if block:
            base = prefix.split("\n\n[Memory", 1)[0]
            new_prefix = f"{base}\n\n{block}" if base else block

        # после сборки блок мог сам раздуть окно — приводим в бюджет
        trimmed, extra_dropped = self.budget.enforce(new_prefix, tail)
        fill_after = self.budget.fill(new_prefix, trimmed)

        # Холостая компакция вредна: она меняет префикс (ломает KV-кэш),
        # ничего не сжимая. Реальный прогон дал 18 таких из 20 ходов.
        if not force and fill_after >= fill_before - 1e-6:
            return prefix, messages, None

        report = CompactionReport(
            turn=turn,
            mode=mode.value,
            fill_before=round(fill_before, 4),
            fill_after=round(fill_after, 4),
            messages_before=len(messages),
            messages_after=len(trimmed),
            facts_absorbed=absorbed,
            facts_total=self.ledger.size(),
            anchors=sum(1 for f in self.ledger.all() if f.is_anchor),
            dropped_messages=len(dropped) + extra_dropped,
            block_tokens=self.budget.counter.count(block),
        )
        return new_prefix, trimmed, report
