"""Contextor Kernel — сравнение моделей на задаче верификации.

Проверяет гипотезу: справляется ли 1.5B с противоречиями так же, как 9B.

Набор кейсов размечен вручную:
  - CONTRADICT: взаимоисключающие утверждения (ожидается contradicted)
  - SAME:       одно и то же разными словами (ожидается confirmed)
  - DIFFERENT:  разные темы (ожидается confirmed — не противоречие)

Метрики по каждой модели:
  - accuracy на CONTRADICT (главная: нашла ли противоречие)
  - false positive на SAME/DIFFERENT (склеила ли разное в противоречие)
  - отброшенных ответов (невалидный JSON / выдуманный evidence)

Запуск:
  python -m kernel.bench_models --models qwen2.5:1.5b mimo-v2.6:9b
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from .model import AddressedFact
from .ports_ollama import Ollama, OllamaError
from .verifier import Verifier


# (тип, старое, новое, что должно быть)
CASES: list[tuple[str, str, str]] = [
    # CONTRADICT — взаимоисключающие
    ("CONTRADICT", "Решение: JWT HS256, токен живёт 30 минут",
     "Решение: JWT HS256, токен живёт 24 часа"),
    ("CONTRADICT", "База данных: SQLite для разработки",
     "База данных: PostgreSQL для разработки"),
    ("CONTRADICT", "Порт сервера: 7860", "Порт сервера: 8080"),
    ("CONTRADICT", "Язык проекта: Python", "Язык проекта: Go"),
    ("CONTRADICT", "Температура генерации: 0.2", "Температура генерации: 1.5"),
    ("CONTRADICT", "Контекстное окно: 2048 токенов", "Контекстное окно: 32768 токенов"),

    # SAME — одно и то же другими словами (не противоречие)
    ("SAME", "Решение: JWT HS256, токен живёт 30 минут",
     "Приняли JWT с алгоритмом HS256, срок жизни токена — полчаса"),
    ("SAME", "База данных: SQLite для разработки",
     "В dev-режиме используем SQLite"),
    ("SAME", "Порт сервера: 7860", "Сервер слушает на 7860"),

    # DIFFERENT — разные темы
    ("DIFFERENT", "Решение: JWT HS256, токен живёт 30 минут",
     "Логи пишем в файл app.log"),
    ("DIFFERENT", "База данных: SQLite для разработки",
     "Интерфейс на русском языке"),
]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--models", nargs="+", default=["qwen2.5:1.5b", "mimo-v2.6:9b"])
    ap.add_argument("--out", default="kernel/bench_models_report.json")
    args = ap.parse_args()

    client = Ollama()
    try:
        client.version()
    except OllamaError as e:
        print(f"FAIL: {e}")
        return 2

    results: dict[str, dict] = {}

    for model in args.models:
        if not client.has_model(model):
            print(f"пропуск {model}: не установлена")
            continue

        def llm(prompt: str, _m: str = model) -> str:
            return client.chat(
                _m, [{"role": "user", "content": prompt}],
                max_tokens=200, num_ctx=2048, temperature=0.1,
            )

        v = Verifier(llm)
        stats = {
            "contradict_total": 0, "contradict_found": 0,
            "same_total": 0, "same_fp": 0,
            "different_total": 0, "different_fp": 0,
            "invalid": 0,
            "details": [],
        }

        for kind, old_text, new_text in CASES:
            old = AddressedFact(kind="decision", key="k1", content=old_text)
            new = AddressedFact(kind="decision", key="k2", content=new_text)
            ans = v.check_contradiction(old, new)

            if not ans.valid:
                stats["invalid"] += 1

            if kind == "CONTRADICT":
                stats["contradict_total"] += 1
                if ans.is_contradiction:
                    stats["contradict_found"] += 1
            elif kind == "SAME":
                stats["same_total"] += 1
                if ans.is_contradiction:
                    stats["same_fp"] += 1
            else:
                stats["different_total"] += 1
                if ans.is_contradiction:
                    stats["different_fp"] += 1

            stats["details"].append({
                "kind": kind,
                "verdict": ans.verdict.value,
                "valid": ans.valid,
                "error": ans.error[:40],
                "evidence": len(ans.evidence),
                "old": old_text[:40],
                "new": new_text[:40],
            })

        stats["recall_on_contradictions_pct"] = round(
            100 * stats["contradict_found"] / max(1, stats["contradict_total"]), 1
        )
        stats["false_positive_pct"] = round(
            100 * (stats["same_fp"] + stats["different_fp"])
            / max(1, stats["same_total"] + stats["different_total"]), 1
        )
        stats["verifier_stats"] = v.stats()
        results[model] = stats

    Path(args.out).write_text(
        json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    # компактная сводка
    print(f"{'model':22} {'recall':>7} {'false_pos':>10} {'invalid':>8}")
    for model, s in results.items():
        print(
            f"{model:22} {s['recall_on_contradictions_pct']:>6}% "
            f"{s['false_positive_pct']:>9}% {s['invalid']:>8}"
        )
    print()
    for model, s in results.items():
        print(f"--- {model} ---")
        for d in s["details"]:
            mark = "OK " if (
                (d["kind"] == "CONTRADICT" and d["verdict"] in ("contradicted", "superseded"))
                or (d["kind"] != "CONTRADICT" and d["verdict"] not in ("contradicted", "superseded"))
            ) else "ERR"
            print(f"  {mark} [{d['kind']:10}] {d['verdict']:13} ev={d['evidence']} {d['old'][:28]!r}")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
