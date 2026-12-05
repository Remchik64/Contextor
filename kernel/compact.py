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
        block_share: float = 0.35,
        recall=None,
    ) -> None:
        self.ledger = ledger
        self.budget = budget
        self.block_tokens = block_tokens
        self.keep_messages = keep_messages
        # Гибридный поиск забытого по смыслу (kernel/recall.py).
        # Без него работает подстрочный поиск — мягкая деградация (R1).
        self.recall = recall
        # Потолок доли окна под блок памяти. 35% — компромисс:
        # anchors получают гарантию, но история и ответ не вытесняются.
        self.block_share = block_share
        # Верификатор, дедупликатор и конспект опциональны:
        # ядро работает и без моделей (мягкая деградация).
        self.verifier = verifier
        self.dedup = dedup
        self.summarizer = summarizer
        self.verified_conflicts = 0
        self.contradictions_found = 0
        self.dedup_merges = 0
        self.summaries_created = 0
        # Сколько успешных исходов записано. Нужно для проверки, что история
        # успехов ведётся, а не только провалов (модель не должна повторять
        # то, что уже сработало).
        self.successes_recorded = 0

    # ── блок памяти ──────────────────────────────────────────

    def build_block(self, query: str | None = None) -> str:
        """Собрать блок для системного префикса. Никакой модели.

        Если задан query — режим ENRICH: подтягиваем релевантные факты из
        холодного слоя. Без этого забытое остаётся на диске и до модели не доходит
        (бенчмарк показал in_prompt_block_pct = 0.0 без этой ветки).
        """
        anchors = [f for f in self.ledger.all() if f.is_anchor]
        # Порядок важен: при усечении блока выживают ПЕРВЫЕ строки.
        # Дефект, который это закрывает: алфавитная сортировка (kind, key)
        # сохраняла случайные цели — при 300 целях выживало 17 произвольных.
        # Теперь первыми идут самые значимые: часто упоминаемые и свежие.
        anchors.sort(
            key=lambda f: (
                f.seen_count,                              # чаще вспоминали
                f.weight(self.ledger.current_turn),        # свежее и весомее
            ),
            reverse=True,
        )

        parts: list[str] = []
        if anchors:
            parts.append("[Memory — invariants]")
            for f in anchors:
                parts.append(f"- {f.kind}/{f.key}: {f.content}")

        # ENRICH идёт ПЕРЕД адресами намеренно: обрезка по бюджету срезает
        # хвост блока. Если recalled ставить последней, она срезается первой —
        # и забытое до модели не доходит (проверено: enrich_recall_pct = 0.0).
        if query:
            cold_hits = self._recall_cold(query)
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
        # Провалы важнее успехов при равной релевантности: повторять
        # неудачу дороже, чем успех. Ключ отсортирован: провал выше.
        for lst in (significant, minor):
            lst.sort(key=self._urgency, reverse=True)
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
                elif f.source == "model_action":
                    # История собственных попыток модели: без неё после сброса
                    # окна она не знает, что уже пробовала и чем кончилось.
                    # Формат однострочный — бюджет 8-16K не резиновый.
                    mark = {"ok": "успех", "fail": "провал"}.get(f.outcome, "?")
                    if f.attempts > 1:
                        parts.append(
                            f"- действие {loc} (попыток: {f.attempts}, последняя — {mark})"
                        )
                    else:
                        parts.append(f"- действие {loc} ({mark})")
                elif f.after:
                    # Связь видна модели: «этот провал после той правки».
                    # Без рендера связь существовала бы в ledger, но не
                    # доходила до промпта (класс дефектов, что уже ловили).
                    # Источник печатается честно: модель должна отличать
                    # подтверждённый провал от утверждения в тексте.
                    if f.source == "tool_output":
                        parts.append(f"- {f.kind} {loc} ← после {f.after} [подтверждено]")
                    else:
                        parts.append(f"- {f.kind} {loc} ← после {f.after} [сказано]")
                elif f.kind in {"error", "tool"} and f.source == "model_said":
                    # Провал без связи, но из текста модели — помечаем,
                    # чтобы он не выглядел проверенным фактом.
                    parts.append(f"- {f.kind} {loc} [сказано]")
                elif f.kind in {"error", "tool"} and f.source == "unknown":
                    parts.append(f"- {f.kind} {loc} [источник неизвестен]")
                else:
                    parts.append(f"- {f.kind} {loc}")

        block = "\n".join(parts)
        return self._fit_block(block)

    def _fit_block(self, block: str) -> str:
        """Уложить блок в бюджет, не теряя anchors.

        Дефект, который это закрывает: обрезка с конца срезала anchors
        вместе с шумом. Замер: 20 целей при лимите 200 → в блок попало 7,
        потеряно 13 молча.

        Правило: anchors священны. Если они сами не влезают в лимит,
        лимит расширяется — лучше отдать токены цели, чем потерять её.
        Остаток бюджета делится: significant → minor.
        """
        count = self.budget.counter.count
        if count(block) <= self.block_tokens:
            return block

        # Жёсткий потолок: блок не может съесть окно целиком.
        # Дефект, который это закрывает: 300 целей при окне 2048 дали блок
        # 9085 токенов (444% окна) — модель не смогла бы ответить вообще.
        # Потолок = 35% от доступного места под историю.
        ceiling = max(
            self.block_tokens,
            int(self.budget.budget.history_limit * self.block_share),
        )

        lines = block.split("\n")
        # Строки anchors — всё до первой пустой строки (разделителя секций).
        keep: list[str] = []
        rest: list[str] = []
        in_head = True
        for ln in lines:
            if in_head and (ln.startswith("- ") or ln.startswith("[Memory")):
                keep.append(ln)
            else:
                in_head = False
                rest.append(ln)

        head = "\n".join(keep)
        head_tokens = count(head)

        # anchors не влезают в свой лимит → поднимаем лимит до потолка,
        # а если и потолка не хватает — режем anchors по одной строке с
        # конца и явно сообщаем, сколько потеряно. Молча терять цель нельзя.
        #
        # Важно: лимит вычисляется ЛОКАЛЬНО и не пишется в self.block_tokens.
        # Дефект, который это закрывает: мутация раздувала лимит навсегда
        # (300 → 755 после 40 целей), и следующие лёгкие блоки получали
        # право расти без нужды.
        limit = self.block_tokens
        if head_tokens > limit:
            limit = min(head_tokens + 50, ceiling)

        if head_tokens > limit:
            anchor_lines = head.split("\n")
            kept: list[str] = []
            # первая строка — заголовок секции, его оставляем всегда
            for ln in anchor_lines:
                candidate = "\n".join(kept + [ln])
                if count(candidate) > limit:
                    break
                kept.append(ln)
            lost = max(0, len(anchor_lines) - len(kept))
            head = "\n".join(kept)
            if lost:
                # видимая пометка, чтобы потеря не была молчаливой
                head += f"\n- [усечено целей: {lost}]"
            head_tokens = count(head)

        # остаток распределяем жадно, пока влезает
        out = head
        for ln in rest:
            if not ln.strip() and not out.endswith("\n\n"):
                candidate = out + "\n\n"
            else:
                candidate = out + "\n" + ln
            if count(candidate) > limit:
                continue
            out = candidate
        return out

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

    def _urgency(self, f: AddressedFact) -> tuple:
        """Ключ сортировки: провал важнее успеха при равной релевантности.

        Почему так: повторение неудачи дороже повторения успеха. Если
        модель после сброса окна видит «пробовал — сработало», она может
        просто не повторять. А если видит успех выше провала, то с большой
        вероятностью повторит именно провал.

        Порядок: провал (2) > неизвестно (1) > успех (0), затем вес.
        """
        # Группировка для читаемости: сначала действие модели, затем его
        # результаты, затем всё остальное. Без этого провал печатался ВЫШЕ
        # самого действия, и модель читала следствие раньше причины.
        if f.source == "model_action":
            group = 2
        elif f.after:
            group = 1
        else:
            group = 0
        rank = {"fail": 2, "unknown": 1, "ok": 0}.get(f.outcome, 1)
        return (group, rank, f.weight(self.ledger.current_turn), f.seen_count)

    def _recall_cold(self, query: str) -> list[AddressedFact]:
        """Найти забытые факты по вопросу. Гибрид, а с без модели — подстрока.

        Замер: подстрочный поиск находил 2 из 4 человеческих вопросов
        («где хранится пароль» → промах). Гибридный находит 5 из 5.

        Деградация (R1): без recall работает старый подстрочный поиск,
        чтобы ядро оставалось работоспособным без модели эмбеддингов.
        """
        cold = list(self.ledger.cold.values())
        if not cold:
            return []

        # Основной путь: смысл + лексика.
        if self.recall is not None:
            found = self.recall.find(query, cold, limit=10)
            if found:
                return [f for _score, f in found]
            # Если ни один не прошёл порог — падаем на подстроку ниже:
            # лучше найти точное совпадение, чем ничего.

        # Откат: подстрочный поиск (R1).
        q = query.lower()
        hits = [
            f
            for f in cold
            if q in (f.key + " " + (f.file or "") + " " + f.content).lower()
            or any(t in f.key.lower() for t in q.split() if len(t) >= 3)
        ]
        # То же правило и в откате: провал важнее успеха.
        hits.sort(key=self._urgency, reverse=True)
        return hits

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
        # Ранний выход допустим только когда нет и tool_calls: при вызове
        # инструмента content пуст, а действие лежит в структурном поле.
        # Дефект: ход с pytest отбрасывался здесь и давал 0 фактов.
        if not text and not message.get("tool_calls"):
            return 0
        # tool_calls — структурное поле: вызов инструмента часто лежит там,
        # а content пуст. Без передачи ход с pytest давал 0 фактов, и после
        # сброса окна модель не знала, что уже пробовала (проверено).
        res = ex.extract(
            text,
            role=message.get("role", "user"),
            tool_calls=message.get("tool_calls"),
        )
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
            # Обратная связь «правка → результат»: связываем ТОЛЬКО
            # реальный вывод инструмента. Дефект, который это закрывает:
            # «exit code: 1» из текста модели тоже считался провалом, и
            # ядро сохраняло утверждение модели как проверенный факт.
            # Правило: источник истины — исполнение, а не утверждение.
            # Исход попытки записывается на САМО действие модели:
            # «пробовал 3 раза, все провалились» — это знание, а не деталь.
            # Правило: источник истины — исполнение, а не утверждение.
            if fact.source == "tool_output" and fact.kind in {"error", "tool"}:
                last_action = self._last_action()
                if last_action is not None:
                    if self._looks_like_failure(fact):
                        last_action.outcome = "fail"
                        fact.after = f"{last_action.kind}:{last_action.key}"
                    elif self._looks_like_success(fact):
                        last_action.outcome = "ok"
                        self.successes_recorded += 1
                    # replace, а не upsert: запись исхода — это обновление
                    # уже случившейся попытки, а не новая попытка.
                    # Дефект: два запуска давали attempts=4 (каждый исход
                    # через upsert считался ещё одной попыткой).
                    self.ledger.replace(last_action)

            if (
                fact.kind in {"error", "tool"}
                and self._looks_like_failure(fact)
                and fact.source == "tool_output"
            ):
                edited = self._last_edited()
                if edited is not None:
                    fact.after = f"{edited.kind}:{edited.key}"
            self.ledger.upsert(fact, turn=turn)
        return len(res.facts)

    @staticmethod
    def _looks_like_failure(fact: AddressedFact) -> bool:
        """Провал ли это: ошибка или ненулевой код возврата."""
        if fact.kind == "error":
            return True
        if fact.key.startswith("exit="):
            return not fact.key.startswith("exit=0")
        return False

    def _last_action(self) -> AddressedFact | None:
        """Последнее действие самой модели (tool_calls).

        Нужно, чтобы записать на него исход: «запускала pytest → упало».
        Берём именно model_action, а не любую правку файла: исход должен
        относиться к команде, а не к упомянутому рядом пути.
        """
        actions = [
            f for f in self.ledger.all() if f.source == "model_action"
        ]
        if not actions:
            return None
        actions.sort(key=lambda f: (f.last_turn, f.seen_count), reverse=True)
        return actions[0]

    @staticmethod
    def _looks_like_success(fact: AddressedFact) -> bool:
        """Успех: явный exit=0 или слово о прохождении."""
        if fact.key.startswith("exit=0"):
            return True
        text = (fact.key + " " + fact.content).lower()
        return any(
            m in text
            for m in ("passed", "all tests pass", "успешно", "прошли", "ok", "success")
        )

    def _last_edited(self) -> AddressedFact | None:
        """Последний файл/символ, с которым работали (has_action)."""
        edited = [f for f in self.ledger.all() if f.has_action]
        if not edited:
            return None
        edited.sort(key=lambda f: (f.last_turn, f.seen_count), reverse=True)
        return edited[0]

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
