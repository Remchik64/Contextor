"""Contextor Kernel — персистентность.

Две структуры:
  - журнал (append-only JSONL) — полная история изменений, переживает сбой;
  - снапшот (атомарная запись) — быстрое восстановление.

Инварианты:
  S1. Только utf-8, всегда.
  S2. Атомарная замена файла (tmp + fsync + os.replace) — не бывает полузаписанного снапшота.
  S3. Восстановление = снапшот + доигрывание журнала.
  S4. Не-ASCII переживает рестарт без потерь.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

from .model import AddressedFact, Ledger


class Store:
    """Хранилище ledger на диске."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.journal_path = self.path.with_name(self.path.name + ".jsonl")
        self.snapshot_path = self.path.with_name(self.path.name + ".snapshot.json")

    # ── атомарная запись (S2) ────────────────────────────────

    @staticmethod
    def _atomic_write(path: Path, text: str) -> None:
        tmp = path.with_name(path.name + ".tmp")
        with open(tmp, "w", encoding="utf-8", newline="\n") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)

    # ── сериализация факта ───────────────────────────────────

    @staticmethod
    def fact_to_dict(f: AddressedFact) -> dict:
        return {
            "kind": f.kind,
            "key": f.key,
            "content": f.content,
            "file": f.file,
            "symbol": f.symbol,
            "lines": list(f.lines) if f.lines else None,
            "version": f.version,
            "seen_count": f.seen_count,
            "first_turn": f.first_turn,
            "last_turn": f.last_turn,
            "digest": f.digest,
            "tier": f.tier,
            "has_action": f.has_action,
            "terms": list(f.terms),
            # Связь «провал после правки» обязана переживать рестарт.
            # Дефект: поле было в факте, но не в сериализации, и после
            # перезапуска связь терялась (проверено: after='' после load).
            "after": f.after,
            # Источник факта обязан переживать рестарт: иначе после
            # перезапуска память теряет разницу между «модель сказала»
            # и «инструмент подтвердил» (тот же дефект, что был с after).
            "source": f.source,
            # Счётчик попыток обязан переживать рестарт: «пробовал 5 раз
            # и всё упало» — это знание, а не деталь реализации.
            "attempts": f.attempts,
            # Исход последней попытки тоже обязан переживать рестарт:
            # «пробовал 3 раза» без исхода бесполезно модели.
            "outcome": f.outcome,
        }

    @staticmethod
    def dict_to_fact(d: dict) -> AddressedFact:
        lines = d.get("lines")
        f = AddressedFact(
            kind=d["kind"],
            key=d["key"],
            content=d.get("content", ""),
            file=d.get("file"),
            symbol=d.get("symbol"),
            lines=tuple(lines) if lines else None,
            version=int(d.get("version", 1)),
            seen_count=int(d.get("seen_count", 1)),
            first_turn=int(d.get("first_turn", 0)),
            last_turn=int(d.get("last_turn", 0)),
            digest=d.get("digest", ""),
            tier=d.get("tier", "warm"),
            has_action=bool(d.get("has_action", False)),
            terms=list(d.get("terms", [])),
            after=d.get("after", ""),
            # Старые снапшоты не имеют source — считаем их неизвестными,
            # а не «подтверждёнными»: честнее признать незнание.
            source=d.get("source", "unknown"),
            # Старые снапшоты не имеют attempts — считаем одну попытку,
            # а не ноль: факт ведь существует.
            attempts=int(d.get("attempts", 1)),
            # Исход неизвестен, если его нет: честнее, чем выдать за успех.
            outcome=d.get("outcome", "unknown"),
        )
        return f

    # ── запись ───────────────────────────────────────────────

    def append(self, fact: AddressedFact, turn: int, event: str = "upsert") -> None:
        """Дописать событие в журнал (append-only, не переписывает историю)."""
        rec = {"event": event, "turn": turn, "fact": self.fact_to_dict(fact)}
        with open(self.journal_path, "a", encoding="utf-8", newline="\n") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
            f.flush()
            os.fsync(f.fileno())

    def save_snapshot(self, ledger: Ledger) -> None:
        data = {
            "version": 1,
            "turn": ledger.current_turn,
            "max_tokens": ledger.max_tokens,
            "facts": [self.fact_to_dict(f) for f in ledger.all()],
            # Вытесненное обязано пережить рестарт: иначе память теряется
            # ровно так же, как в старом коде (retrieve был недостижим).
            "cold": [self.fact_to_dict(f) for f in ledger.cold.values()],
        }
        self._atomic_write(
            self.snapshot_path, json.dumps(data, ensure_ascii=False, indent=2)
        )

    # ── восстановление (S3, S4) ──────────────────────────────

    def load(self, max_tokens: int = 1000) -> Ledger:
        """Снапшот + доигрывание журнала. Никогда не бросает на битой строке."""
        ledger = Ledger(max_tokens=max_tokens)

        if self.snapshot_path.exists():
            try:
                data = json.loads(self.snapshot_path.read_text(encoding="utf-8"))
                ledger.max_tokens = int(data.get("max_tokens", max_tokens))
                ledger.current_turn = int(data.get("turn", 0))
                for d in data.get("facts", []):
                    f = self.dict_to_fact(d)
                    ledger._facts[f.address] = f
                for d in data.get("cold", []):
                    f = self.dict_to_fact(d)
                    ledger._cold[f.address] = f
            except (json.JSONDecodeError, KeyError, OSError):
                pass  # битый снапшот не фатален: журнал всё равно доиграем

        if self.journal_path.exists():
            with open(self.journal_path, "r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        rec = json.loads(line)
                        fact = self.dict_to_fact(rec["fact"])
                        turn = int(rec.get("turn", ledger.current_turn))
                    except (json.JSONDecodeError, KeyError, ValueError, TypeError):
                        continue  # повреждённая строка журнала пропускается
                    if rec.get("event") == "delete":
                        ledger._facts.pop(fact.address, None)
                    else:
                        # последнее событие побеждает
                        ledger._facts[fact.address] = fact
                    ledger.current_turn = max(ledger.current_turn, turn)

        return ledger

    def rotate(self) -> None:
        """Сжать журнал: снапшот состояния + пустой журнал."""
        return  # реализуется вызывающей стороной через save_snapshot + усечение

    def __repr__(self) -> str:
        return f"Store(path={self.path})"
