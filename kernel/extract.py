"""Contextor Kernel — детерминированное извлечение адресов.

Здесь нет модели и нет сети. Всё, что можно посчитать — считается здесь.
Модель нужна только для того, чего здесь нет (связный конспект, слияние решений).

Извлекается:
  - пути файлов (любые с расширением, windows/posix);
  - символы кода (def/class/func/fn + snake/camel);
  - команды оболочки и их коды возврата;
  - ошибки и трейсбеки (python/node/gcc-ish, generic "Error:");
  - явные решения/цели/контракты (маркеры естественного языка);
  - предпочтения и личные данные пользователя (минимальный набор).

Выход — AddressedFact, готовые к Ledger.upsert().
Верификация якорей: любые path/symbol берутся только из реального текста,
поэтому галлюцинации здесь структурно невозможны.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass

from .model import AddressedFact


# ── паттерны ─────────────────────────────────────────────────

# Точка НЕ входит в запрещающий lookahead: путь в конце предложения
# («... src/noise/mod_20.py.») иначе терялся, а его фрагменты проходили
# как символы (реальный дефект прогона: symbol noise, symbol mod_20).
_PATH_RE = re.compile(
    r"(?<![\w/-])((?:[A-Za-z]:\\|\\.{0,2}/)?(?:[\w.-]+[/\\]){0,10}[\w.-]+\.[A-Za-z0-9]{1,10})(?![\w/-])"
)

_SYMBOL_RE = re.compile(
    r"^[ \t]*(?:async[ \t]+)?(?:def|class|func|fn|function|interface|struct|type)[ \t]+([A-Za-z_][\w]*)",
    re.MULTILINE,
)

_CALL_RE = re.compile(r"\b([a-zA-Z_][a-zA-Z0-9_]{2,})\s*\(")

_TRACEBACK_FILE_RE = re.compile(
    r'File "([^"]+)", line (\d+)(?:, in ([\w.<>]+))?'
)

_ERROR_LINE_RE = re.compile(
    r"^\s*(?:[A-Za-z_.]+(?:Error|Exception|Warning)|error|ERROR|panic:|Traceback|fatal error)\b.*$",
    re.MULTILINE,
)

_COMMAND_RE = re.compile(r"^\s*\$\s+(.+)$", re.MULTILINE)
_EXIT_CODE_RE = re.compile(
    r"(?:exit code|returncode|code|status)[:\s=]+(-?\d+)|\b(?:exited with|exit status)\s+(-?\d+)",
    re.IGNORECASE,
)

_DECISION_MARKERS = (
    "решили", "решение", "договорились", "выбрали", "будем использовать",
    "отказались", "вместо", "decided", "we will use", "rejected", "chosen",
)
_GOAL_MARKERS = (
    "цель", "задача", "нужно сделать", "требуется", "goal", "objective",
    "надо реализовать", "необходимо", "нужно реализовать",
    "нужно написать", "надо написать", "нужно создать", "надо создать",
    "нужно построить", "надо построить", "нужно разработать",
)

# Глаголы действия: цель — это «сделать X», а не «что такое X».
_GOAL_VERBS = (
    "сделать", "реализовать", "создать", "написать", "разработать",
    "построить", "добавить", "исправить", "переписать", "собрать",
    "build", "implement", "create", "write", "develop", "fix", "refactor",
)
_PREFERENCE_MARKERS = (
    "предпочитаю", "мне нравится", "не люблю", "называй меня", "зовут",
    "prefer", "call me", "my name is",
)


@dataclass
class Extracted:
    """Результат детерминированного прохода по одному ходу."""

    facts: list[AddressedFact]
    signals: dict

    def __len__(self) -> int:
        return len(self.facts)


# ── извлечение ────────────────────────────────────────────────


def _lines_of(text: str, start: int, end: int) -> tuple[int, int]:
    return (text.count("\n", 0, start) + 1, text.count("\n", 0, end) + 1)


# Действия над файлом. Просто упомянутый файл — шум, с ним не работали.
#
# Дефект, который закрыт: здесь были только повелительные формы
# («исправь», «правь»). Но в живом чате ассистент пишет от первого лица:
# «Правлю src/auth.py» → has_action=False → файл считался шумом, и связь
# «провал после правки» не устанавливалась (найдено тестом).
# Прошедшее время добавлено по той же причине: «исправил», «добавил».
_ACTION_MARKERS = (
    # инфинитив и повелительное
    "открой", "открыть", "прочитай", "прочитать", "исправь", "исправить",
    "правь", "измени", "изменить", "добавь", "добавить", "удали", "удалить",
    "создай", "создать", "напиши", "написать", "рефактори", "рефакторить",
    "запусти", "запустить", "проверь", "проверить", "обнови", "обновить",
    # первое лицо: «правлю», «исправляю», «меняю»
    "правлю", "исправляю", "изменяю", "добавляю", "удаляю", "создаю",
    "пишу", "проверяю", "обновляю", "запускаю", "читаю", "рефакторю",
    # прошедшее время: «исправил», «добавил»
    "исправил", "исправила", "изменил", "изменила", "добавил", "добавила",
    "удалил", "удалила", "создал", "создала", "обновил", "обновила",
    "проверил", "проверила", "запустил", "запустила", "открыл", "открыла",
    "прочитал", "прочитала", "написал", "написала",
    # английские
    "open", "edit", "fix", "change", "add", "remove", "create", "write",
    "run", "check", "refactor", "update", "editing", "fixing", "adding",
)


def _has_action_near(text: str, pos: int, window: int = 80) -> bool:
    """Есть ли рядом глагол действия. Определяет значимость адреса."""
    lo = max(0, pos - window)
    hi = min(len(text), pos + window)
    fragment = text[lo:hi].lower()
    return any(m in fragment for m in _ACTION_MARKERS)


def extract_paths(text: str) -> list[AddressedFact]:
    seen: set[str] = set()
    out: list[AddressedFact] = []
    for m in _PATH_RE.finditer(text):
        path = m.group(1).replace("\\", "/")
        if path in seen or len(path) < 3:
            continue
        if path.count("/") == 0 and "." not in path:
            continue
        seen.add(path)
        ls, le = _lines_of(text, m.start(), m.end())
        out.append(
            AddressedFact(
                kind="file",
                key=path,
                file=path,
                content=f"mentioned at lines {ls}-{le}",
                lines=(ls, le),
                has_action=_has_action_near(text, m.start()),
            )
        )
    return out


def extract_symbols(text: str, default_file: str | None = None) -> list[AddressedFact]:
    out: list[AddressedFact] = []
    for m in _SYMBOL_RE.finditer(text):
        name = m.group(1)
        ls, le = _lines_of(text, m.start(), m.end())
        out.append(
            AddressedFact(
                kind="symbol",
                key=name,
                symbol=name,
                file=default_file,
                content=m.group(0).strip()[:200],
                lines=(ls, le),
            )
        )
    return out


def extract_errors(text: str) -> list[AddressedFact]:
    out: list[AddressedFact] = []
    consumed: list[tuple[int, int]] = []

    for m in _TRACEBACK_FILE_RE.finditer(text):
        path, line_no, func = m.group(1), m.group(2), m.group(3)
        key = f"{path}:{line_no}" + (f":{func}" if func else "")
        out.append(
            AddressedFact(
                kind="error",
                key=key,
                file=path,
                symbol=func,
                content=f"traceback at {path}:{line_no}" + (f" in {func}" if func else ""),
                lines=(int(line_no), int(line_no)),
            )
        )
        consumed.append((m.start(), m.end()))

    for m in _ERROR_LINE_RE.finditer(text):
        line = m.group(0).strip()
        if any(s <= m.start() < e for s, e in consumed):
            continue
        snippet = line[:180]
        out.append(
            AddressedFact(
                kind="error",
                key=snippet[:80],
                content=snippet,
            )
        )
    return out


def extract_tool_calls(tool_calls: list | None) -> list[AddressedFact]:
    """Извлечь действия модели из структурного поля tool_calls.

    Дефект, который это закрывает: вызов инструмента лежит в отдельном
    поле сообщения, а в content часто пусто. Экстрактор видел пустую
    строку и извлекал 0 фактов — команда терялась полностью.
    Замер: ход с pytest tests/test_auth.py дал 0 фактов, и после сброса
    окна модель не знала, что сама запускала тест.
    """
    out: list[AddressedFact] = []
    if not tool_calls:
        return out
    for call in tool_calls:
        if not isinstance(call, dict):
            continue
        fn = call.get("function") or {}
        name = str(fn.get("name", ""))
        raw_args = fn.get("arguments", "")
        if isinstance(raw_args, dict):
            raw_args = json.dumps(raw_args, ensure_ascii=False)
        # Достаём команду, если она есть в аргументах.
        cmd = ""
        try:
            parsed = json.loads(raw_args) if raw_args else {}
            if isinstance(parsed, dict):
                for k in ("command", "cmd", "script", "code"):
                    if isinstance(parsed.get(k), str):
                        cmd = parsed[k].strip()
                        break
        except (json.JSONDecodeError, TypeError):
            cmd = ""
        if not cmd:
            cmd = str(raw_args)[:200]
        if not cmd:
            continue
        out.append(
            AddressedFact(
                kind="tool",
                key=cmd[:80],
                content=f"{name}: {cmd[:280]}" if name else cmd[:300],
                source="model_action",
            )
        )
    return out


def extract_commands(text: str) -> list[AddressedFact]:
    out: list[AddressedFact] = []
    for m in _COMMAND_RE.finditer(text):
        cmd = m.group(1).strip()
        if not cmd:
            continue
        out.append(
            AddressedFact(
                kind="tool",
                key=cmd[:80],
                content=cmd[:300],
            )
        )
    return out


def extract_exit_codes(text: str) -> list[AddressedFact]:
    out: list[AddressedFact] = []
    for m in _EXIT_CODE_RE.finditer(text):
        code = m.group(1) or m.group(2)
        if code is None:
            continue
        snippet = text[max(0, m.start() - 80) : m.end()].strip().replace("\n", " ")
        out.append(
            AddressedFact(
                kind="tool",
                key=f"exit={code}",
                content=snippet[:200],
            )
        )
    return out


_IDENTIFIER_RE = re.compile(r"\b([a-z_][a-z0-9_]{2,}|[A-Z][A-Za-z0-9]{2,})\b")
_IDENT_MARKERS = (
    "функция", "функции", "функцию", "класс", "метод", "ключ", "ключом",
    "переменная", "модуль", "символ", "function", "method", "class", "key",
)
_STOP_IDENTS = {
    "the", "and", "for", "with", "this", "that", "from", "user", "role",
    "content", "system", "config", "yaml", "json", "jsonl", "python", "http",
}


def extract_identifiers(text: str) -> list[AddressedFact]:
    """Имена функций/классов/ключей из прозы, привязанные к файлу-контексту.

    Реальный прогон показал дефект: «функция run_loop» в src/kernel/core.py
    сохраняла файл, но не имя — и поиск по адресу не находил ничего.
    """
    out: list[AddressedFact] = []
    sentences = re.split(r"(?<=[.!?;])\s+|\n+", text)
    for s in sentences:
        low = s.lower()
        if not any(m in low for m in _IDENT_MARKERS):
            continue
        path_matches = list(_PATH_RE.finditer(s))
        paths = [m.group(1).replace("\\", "/") for m in path_matches]
        file_ctx = next((p for p in paths if "." in p), None)
        # Фрагменты пути (core, py, engine_0) не являются символами кода.
        path_spans = [(m.start(), m.end()) for m in path_matches]

        def inside_path(pos: int) -> bool:
            return any(a <= pos < b for a, b in path_spans)

        # Маркер должен стоять рядом с идентификатором, а не где-то в
        # предложении: иначе шумовый текст даёт «symbol noise» и «symbol m».
        marker_spans = []
        for mk in _IDENT_MARKERS:
            for mm in re.finditer(re.escape(mk), low):
                marker_spans.append((mm.start(), mm.end()))

        def near_marker(pos: int, window: int = 60) -> bool:
            return any(abs(pos - a) <= window for a, _ in marker_spans)

        for m in _IDENTIFIER_RE.finditer(s):
            if inside_path(m.start()):
                continue
            name = m.group(1)
            # Отсекаем повторяющийся мусор (zzzz...) и слишком длинное.
            if not (4 <= len(name) <= 40):
                continue
            if len(set(name.lower())) < 2:
                continue
            # Шум не проходит: нужен маркер рядом.
            if not near_marker(m.start()):
                continue
            if name.lower() in _STOP_IDENTS or len(name) < 4:
                continue
            if "." in name or name.isdigit():
                continue
            out.append(
                AddressedFact(
                    kind="symbol",
                    key=name,
                    symbol=name,
                    file=file_ctx,
                    content=f"{name}()",
                )
            )
    return out


_REMEMBER_MARKERS = (
    "запомни", "запомнить", "не забудь", "важно", "remember", "note that",
    "обрати внимание",
)


def extract_reminders(text: str) -> list[AddressedFact]:
    """Явные указания «запомни это» → anchor-факт.

    Реальный прогон дал anchors=0, хотя пользователь прямо просил запомнить.
    Явное указание — сильнейший сигнал важности, его нельзя терять.
    """
    out: list[AddressedFact] = []
    for s in re.split(r"(?<=[.!?;])\s+|\n+", text):
        raw = s.strip()
        if not (8 <= len(raw) <= 400):
            continue
        low = raw.lower()
        if any(m in low for m in _REMEMBER_MARKERS):
            out.append(
                AddressedFact(
                    kind="goal",
                    key=raw[:60],
                    content=raw,
                    tier="anchor",
                )
            )
    return out


_TOPIC_STOP = {
    "решение", "решили", "договорились", "выбрали", "будем", "использовать",
    "используем", "применяем", "вместо", "отказались", "decision", "decided",
    "the", "and", "for", "with", "this", "that", "from",
}


def decision_terms(text: str) -> list[str]:
    """Значимые термины темы решения (без значений и служебных слов).

    Ключ-строка не годится: «30 минут» и «24 часа» дают разные топ-4 термина,
    поэтому противоречие не находится (проверено тестом).
    Сравнение идёт по ПЕРЕСЕЧЕНИЮ множеств, а не по равенству строк.
    """
    words = re.findall(r"[A-Za-z][A-Za-z0-9_.-]*|[а-яёА-ЯЁ]{5,}", text)
    terms: list[str] = []
    for w in words:
        lw = w.lower()
        if lw in _TOPIC_STOP or lw.isdigit() or len(lw) < 3:
            continue
        if lw not in terms:
            terms.append(lw)
    return terms


def decision_topic_key(text: str, max_terms: int = 4) -> str:
    """Стабильный адрес темы решения — не зависит от значения.

    Реальный дефект: ключом были первые 60 символов, поэтому
    «...токен живёт 30 минут» и «...токен живёт 24 часа» получали РАЗНЫЕ
    адреса, и верификатор не мог найти противоречие.

    Берём значимые термины темы (латиница/цифры/длинные слова), без
    значений и служебных слов: «JWT HS256 срок жизни» -> ключ один для обоих.
    """
    words = re.findall(r"[A-Za-z][A-Za-z0-9_.-]*|\d+[A-Za-z]*|[а-яёА-ЯЁ]{5,}", text)
    terms = []
    for w in words:
        lw = w.lower()
        if lw in _TOPIC_STOP or lw.isdigit():
            continue
        if len(lw) < 3:
            continue
        if lw not in terms:
            terms.append(lw)
    if not terms:
        return text[:60]
    return " ".join(sorted(terms)[:max_terms])


def extract_statements(text: str) -> list[AddressedFact]:
    """Решения / цели / предпочтения по маркерам. Без модели, только локализация."""
    out: list[AddressedFact] = []
    sentences = re.split(r"(?<=[.!?])\s+|\n+", text)
    for s in sentences:
        raw = s.strip()
        if len(raw) < 8 or len(raw) > 400:
            continue
        low = raw.lower()
        is_question = raw.rstrip().endswith("?") or low.startswith(("как ", "что ", "почему ", "зачем ", "где ", "когда "))
        has_goal_marker = any(m in low for m in _GOAL_MARKERS)
        # Цель — это утверждение о намерении сделать, а не вопрос о том, как это делается.
        has_goal_verb = (
            not is_question
            and any(v in low for v in _GOAL_VERBS)
            and any(m in low for m in ("нужно", "надо", "следует", "требуется", "необходимо", "будем"))
        )

        if any(m in low for m in _DECISION_MARKERS):
            # Ключ — тема решения, а не текст: иначе «30 минут» и «24 часа»
            # получают разные адреса и противоречие не находится.
            out.append(
                AddressedFact(
                    kind="decision",
                    key=decision_topic_key(raw),
                    content=raw,
                    terms=decision_terms(raw),
                )
            )
        elif has_goal_marker or has_goal_verb:
            # Ключ цели — тема, а не весь текст: иначе уточнение цели
            # не находит предыдущую и верификатор не вызывается.
            terms = decision_terms(raw)
            out.append(
                AddressedFact(
                    kind="goal",
                    key="goal " + " ".join(sorted(terms)[:3]) if terms else raw[:60],
                    content=raw,
                    terms=terms,
                )
            )
        elif any(m in low for m in _PREFERENCE_MARKERS):
            terms = decision_terms(raw)
            out.append(
                AddressedFact(
                    kind="contract",
                    key="contract " + " ".join(sorted(terms)[:3]) if terms else "user_profile",
                    content=raw,
                    terms=terms,
                )
            )
    return out


def extract(
    text: str,
    default_file: str | None = None,
    role: str = "user",
    tool_calls: list | None = None,
) -> Extracted:
    """Полный детерминированный проход по одному сообщению/выводу."""
    facts: list[AddressedFact] = []
    # Действия модели живут в структурном поле, а не в тексте.
    # Без этой строки команда терялась полностью (замер: 0 фактов на ход
    # с pytest), и после сброса окна модель не знала, что уже пробовала.
    facts += extract_tool_calls(tool_calls)
    facts += extract_paths(text)
    facts += extract_symbols(text, default_file=default_file)
    facts += extract_errors(text)
    facts += extract_commands(text)
    facts += extract_exit_codes(text)
    facts += extract_identifiers(text)
    facts += extract_reminders(text)
    facts += extract_statements(text)

    # Источник факта: роль сообщения определяет степень доверия.
    # Дефект, который это закрывает: «exit code: 1» из ТЕКСТА модели
    # сохранялось как будто ядро видело реальный прогон теста.
    source = {
        "user": "user_said",
        "assistant": "model_said",
        "system": "system_said",
        "tool": "tool_output",
        "function": "tool_output",
    }.get(role, "unknown")
    for f in facts:
        # Не затирать уже установленный источник: действие модели приходит
        # из extract_tool_calls с source="model_action", и присваивание
        # по роли превращало его в model_said (проверено: терялось).
        if f.source == "unknown":
            f.source = source

    signals = {
        "role": role,
        "source": source,
        "chars": len(text),
        "has_code": bool(_SYMBOL_RE.search(text)),
        "has_error": any(f.kind == "error" for f in facts),
        "has_decision": any(f.kind == "decision" for f in facts),
        "facts": len(facts),
    }
    return Extracted(facts=facts, signals=signals)
