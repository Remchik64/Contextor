"""Contextor Kernel — единая точка запуска на любой ОС.

Зачем: запуск вручную требует помнить порты, адреса, флаги и то, что
в WSL хост — это не 127.0.0.1. Ошибка в одном символе даёт «движок
недоступен» без объяснения.

Лаунчер делает за человека всё, что можно проверить:
  1. находит живой движок (Ollama, llama.cpp или оба);
  2. проверяет модели и токенизаторы;
  3. объясняет, чего не хватает, вместо непонятной ошибки;
  4. запускает чат или веб-интерфейс.

Работает одинаково на Windows, Linux и в WSL: Python один и тот же.

Примеры:
  python -m kernel.launch                     # авто: найдёт движок сам
  python -m kernel.launch --web               # веб-интерфейс на 5006
  python -m kernel.launch --backend llamacpp --url http://192.168.65.254:8090
  python -m kernel.launch --check             # только проверка, без запуска
"""

from __future__ import annotations

import argparse
import json
import platform
import socket
import sys
import urllib.error
import urllib.request
from pathlib import Path

OLLAMA_DEFAULT = "http://127.0.0.1:11434"
LLAMACPP_DEFAULT = "http://127.0.0.1:8090"

# В WSL и Docker Desktop хост живёт по другому адресу. Проверяем оба
# кандидата, а не гадаем: в этой среде 172.17.0.1 оказался не хостом.
HOST_CANDIDATES = (
    "127.0.0.1",
    "192.168.65.254",  # Docker Desktop / WSL2
    "172.17.0.1",      # классический docker bridge (часто НЕ хост)
    "host.docker.internal",
)


def _get_json(url: str, timeout: float = 2.0) -> dict | None:
    try:
        with urllib.request.urlopen(url, timeout=timeout) as r:
            return json.loads(r.read())
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, OSError):
        return None


def _port_open(host: str, port: int, timeout: float = 1.0) -> bool:
    s = socket.socket()
    s.settimeout(timeout)
    try:
        return s.connect_ex((host, port)) == 0
    finally:
        s.close()


# ── поиск движков ────────────────────────────────────────


def find_ollama(explicit: str | None = None) -> tuple[str, list[str]] | None:
    """Найти живой Ollama. Возвращает (адрес, список моделей) или None."""
    candidates = [explicit] if explicit else []
    candidates += [f"http://{h}:11434" for h in HOST_CANDIDATES]

    for base in candidates:
        if not base:
            continue
        ver = _get_json(f"{base}/api/version")
        if not ver:
            continue
        tags = _get_json(f"{base}/api/tags") or {}
        models = [m.get("name", "") for m in tags.get("models", [])]
        return base, models
    return None


def find_llamacpp(explicit: str | None = None, port: int = 8090) -> str | None:
    """Найти живой llama.cpp. Возвращает адрес или None."""
    candidates = [explicit] if explicit else []
    candidates += [f"http://{h}:{port}" for h in HOST_CANDIDATES]

    for base in candidates:
        if not base:
            continue
        health = _get_json(f"{base}/health")
        if health and health.get("status") == "ok":
            return base
    return None


def llamacpp_ctx(base: str) -> int | None:
    """Спросить у llama.cpp размер окна. None, если не отдаёт /props."""
    props = _get_json(f"{base}/props")
    if not props:
        return None
    gen = props.get("default_generation_settings") or {}
    n = gen.get("n_ctx")
    return int(n) if isinstance(n, int) else None


# ── проверки ─────────────────────────────────────────────


def check_tokenizers() -> list[str]:
    """Какие токенизаторы на месте. Без них бюджет считается эвристикой."""
    root = Path(__file__).parent / "tokenizers"
    return sorted(p.name for p in root.glob("*.json")) if root.exists() else []


def pick_model(models: list[str], requested: str | None) -> str | None:
    """Выбрать модель: запрошенную, иначе первую разумную."""
    if requested:
        short = requested.split(":")[0]
        for m in models:
            if m == requested or m.split(":")[0] == short:
                return m
        return None
    # предпочитаем не-эмбеддеры
    chat = [m for m in models if "embed" not in m.lower()]
    return (chat or models or [None])[0]


def report(ollama, llamacpp, args) -> int:
    """Напечатать состояние окружения. Возвращает 0, если можно запускать."""
    print("=" * 62)
    print("  Contextor — проверка окружения")
    print("=" * 62)
    print(f"  ОС:        {platform.system()} {platform.release()}")
    print(f"  Python:    {platform.python_version()}")
    print()

    ok = False

    if ollama:
        base, models = ollama
        chat_models = [m for m in models if "embed" not in m.lower()]
        print(f"  Ollama:    работает на {base}")
        print(f"             моделей: {len(models)}")
        if chat_models:
            print(f"             чат: {', '.join(chat_models[:3])}")
            ok = True
        else:
            print("             ЧАТ-МОДЕЛИ НЕТ: ollama pull qwen3:8b")
        if not any("embed" in m.lower() for m in models):
            print("             эмбеддингов нет: ollama pull nomic-embed-text")
            print("             (поиск по смыслу будет работать по словам)")
    else:
        print("  Ollama:    не найден")
        print("             запустить: ollama serve")

    print()

    if llamacpp:
        ctx = llamacpp_ctx(llamacpp)
        print(f"  llama.cpp: работает на {llamacpp}")
        if ctx:
            print(f"             окно: {ctx} токенов")
        ok = True
    else:
        print("  llama.cpp: не найден")
        print("             запустить: llama-server -m model.gguf --port 8090 --host 0.0.0.0")

    print()

    toks = check_tokenizers()
    if toks:
        print(f"  Токенизаторы: {', '.join(toks)}")
    else:
        print("  Токенизаторы: НЕТ — бюджет будет неточным")
        print("             ./scripts/fetch-tokenizers.sh")

    print()
    print("=" * 62)
    if ok:
        print("  Можно запускать")
    else:
        print("  НУЖЕН ХОТЯ БЫ ОДИН ДВИЖОК")
    print("=" * 62)
    return 0 if ok else 2


# ── главное ──────────────────────────────────────────────


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description="Быстрый запуск Contextor на любой ОС",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Примеры:
  python -m kernel.launch                  авто: найдёт движок сам
  python -m kernel.launch --check          только проверка окружения
  python -m kernel.launch --web            веб на http://localhost:5006
  python -m kernel.launch --backend llamacpp --url http://192.168.65.254:8090
""",
    )
    ap.add_argument("--backend", choices=["ollama", "llamacpp"], default=None)
    ap.add_argument("--url", default=None, help="адрес движка, если нестандартный")
    ap.add_argument("--model", default=None, help="имя модели (для Ollama)")
    ap.add_argument("--num-ctx", type=int, default=None, help="размер окна")
    ap.add_argument("--web", action="store_true", help="запустить веб-интерфейс")
    ap.add_argument("--port", type=int, default=5006, help="порт веба")
    ap.add_argument("--host", default="0.0.0.0", help="адрес веба")
    ap.add_argument("--session", default=None, help="файл памяти")
    ap.add_argument("--check", action="store_true", help="только проверить окружение")
    args = ap.parse_args(argv)

    # 1. найти движки
    ollama = None
    llamacpp = None

    if args.backend in (None, "ollama"):
        explicit = args.url if args.backend == "ollama" else None
        ollama = find_ollama(explicit)

    if args.backend in (None, "llamacpp"):
        explicit = args.url if args.backend == "llamacpp" else None
        llamacpp = find_llamacpp(explicit)

    if args.check or not (ollama or llamacpp):
        return report(ollama, llamacpp, args)

    # 2. выбрать движок и окно
    if args.backend == "llamacpp" and not llamacpp:
        print(f"llama.cpp не найден по адресу {args.url or LLAMACPP_DEFAULT}", file=sys.stderr)
        return 2
    if args.backend == "ollama" and not ollama:
        print(f"Ollama не найден по адресу {args.url or OLLAMA_DEFAULT}", file=sys.stderr)
        return 2

    use_llamacpp = llamacpp and args.backend != "ollama"
    use_ollama = ollama and not use_llamacpp

    if use_llamacpp:
        url = llamacpp
        ctx = args.num_ctx or llamacpp_ctx(url) or 4096
        model = "local"
        backend = "llamacpp"
    else:
        url = ollama[0]
        model = pick_model(ollama[1], args.model)
        if not model:
            print(
                f"модель {args.model or '(любая чат)'} не найдена в Ollama\n"
                f"доступны: {', '.join(ollama[1])}",
                file=sys.stderr,
            )
            return 2
        ctx = args.num_ctx or 8192
        backend = "ollama"

    # 3. запустить
    if args.web:
        from .webapp import main as web_main

        print(f"движок: {backend} ({url})")
        print(f"модель: {model}  |  окно: {ctx}")
        print(f"веб:    http://localhost:{args.port}")
        print()
        return web_main(
            [
                "--backend", backend,
                "--url", url,
                "--model", model,
                "--num-ctx", str(ctx),
                "--port", str(args.port),
                "--host", args.host,
            ]
            + (["--session", args.session] if args.session else [])
        )

    from .chat import main as chat_main

    print(f"движок: {backend} ({url})")
    print(f"модель: {model}  |  окно: {ctx}")
    print()
    return chat_main(
        [
            "--backend", backend,
            "--url", url,
            "--model", model,
            "--num-ctx", str(ctx),
        ]
        + (["--session", args.session] if args.session else [])
    )


if __name__ == "__main__":
    raise SystemExit(main())
