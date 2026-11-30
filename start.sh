#!/usr/bin/env bash
# ============================================================
#  Contextor — запуск одной командой (Linux / WSL / macOS)
#
#  Сам делает всё, что нужно для первого запуска:
#    1. находит Python
#    2. создаёт venv, если его нет
#    3. ставит зависимости
#    4. скачивает токенизаторы
#    5. проверяет движок (Ollama / llama.cpp), при нужде поднимает Ollama
#    6. запускает веб-интерфейс и ждёт готовности
#    7. открывает браузер
#
#  Использование:
#    ./start.sh              веб-интерфейс (обычный запуск)
#    ./start.sh --check      только проверка окружения
#    ./start.sh --cli        чат в терминале
#    ./start.sh --no-open    без открытия браузера
#    остальные флаги передаются ядру: --backend, --url, --model
# ============================================================
set -uo pipefail

cd "$(dirname "$0")"
ROOT="$(pwd)"
PORT="${CONTEXTOR_PORT:-5006}"
VENV="$ROOT/.venv"
PY=""
OPEN_BROWSER=1
MODE="web"
PASSTHRU=()

# ── разбор флагов ────────────────────────────────────────
for arg in "$@"; do
    case "$arg" in
        --check)   PASSTHRU+=("$arg"); MODE="check" ;;
        --cli)     MODE="cli" ;;
        --no-open) OPEN_BROWSER=0 ;;
        *)         PASSTHRU+=("$arg") ;;
    esac
done

say()  { printf '%s\n' "$*" ; }
ok()   { printf '  OK: %s\n' "$*" ; }
warn() { printf '  !!! %s\n' "$*" ; }
step() { printf '\n[%s] %s\n' "$1" "$2" ; }

say ""
say "  ================================================"
say "   Contextor — запуск"
say "  ================================================"

# ── 1. Python ────────────────────────────────────────────
step "1/7" "Python"
if [ -x "$VENV/bin/python" ]; then
    PY="$VENV/bin/python"
    ok "venv найден"
elif command -v python3 >/dev/null 2>&1; then
    PY="python3"
    ok "системный $($PY --version 2>&1)"
elif command -v python >/dev/null 2>&1; then
    PY="python"
    ok "системный $($PY --version 2>&1)"
else
    warn "Python не найден"
    say "     Установи Python 3.10+ и запусти снова."
    exit 1
fi

# Проверка версии: ядру нужен 3.10+ (используется синтаксис union types)
PYVER=$($PY -c 'import sys; print(f"{sys.version_info[0]}.{sys.version_info[1]}")' 2>/dev/null || echo "0.0")
if [ "$(printf '%s\n' "$PYVER" "3.10" | sort -V | head -1)" != "3.10" ]; then
    warn "Python $PYVER старый, нужен 3.10+"
    exit 1
fi

# ── 2. venv ──────────────────────────────────────────────
step "2/7" "Виртуальное окружение"
if [ -x "$VENV/bin/python" ]; then
    ok "уже создано"
else
    say "     создаю .venv ..."
    if ! "$PY" -m venv "$VENV" 2>/dev/null; then
        warn "не удалось создать venv (нет пакета python3-venv?)"
        say "     Продолжаю с системным Python."
        VENV=""
    else
        PY="$VENV/bin/python"
        ok "создано"
    fi
fi

# ── 3. зависимости ───────────────────────────────────────
step "3/7" "Зависимости"
if [ -n "$VENV" ]; then
    if "$PY" -c "import tokenizers" >/dev/null 2>&1; then
        ok "tokenizers уже стоит"
    else
        say "     ставлю tokenizers ..."
        if "$PY" -m pip install -q --disable-pip-version-check tokenizers 2>/dev/null; then
            ok "установлено"
        else
            warn "не удалось поставить tokenizers — бюджет будет приблизительным"
        fi
    fi
else
    ok "пропущено (системный Python)"
fi

# ── 4. токенизаторы ──────────────────────────────────────
step "4/7" "Токенизаторы"
TOKDIR="$ROOT/kernel/tokenizers"
mkdir -p "$TOKDIR"
if [ -f "$TOKDIR/qwen2.5-tokenizer.json" ]; then
    ok "уже на месте"
else
    say "     скачиваю ~27 МБ ..."
    if [ -x "$ROOT/scripts/fetch-tokenizers.sh" ]; then
        if "$ROOT/scripts/fetch-tokenizers.sh" >/dev/null 2>&1; then
            ok "скачано"
        else
            warn "не скачалось — бюджет будет приблизительным"
        fi
    else
        warn "скрипта скачивания нет"
    fi
fi

# ── 5. движок ────────────────────────────────────────────
step "5/7" "Движок"

ollama_up()  { curl -s --max-time 2 http://127.0.0.1:11434/api/version >/dev/null 2>&1; }
llama_up()   { curl -s --max-time 2 http://127.0.0.1:8090/health >/dev/null 2>&1; }

if llama_up; then
    ok "llama.cpp уже работает на 8090"
    PASSTHRU+=(--backend llamacpp --url http://127.0.0.1:8090)
elif ollama_up; then
    ok "Ollama уже работает"
else
    if command -v ollama >/dev/null 2>&1; then
        say "     запускаю Ollama ..."
        nohup ollama serve >/tmp/contextor-ollama.log 2>&1 &
        for i in $(seq 1 15); do
            sleep 1
            if ollama_up; then break; fi
        done
        if ollama_up; then ok "Ollama поднята"; else warn "Ollama не ответила за 15 с"; fi
    else
        warn "ни llama.cpp, ни Ollama"
        say "     Запусти одно из двух:"
        say "       ollama serve"
        say "       llama-server -m model.gguf --port 8090 --host 0.0.0.0"
        if [ "$MODE" = "check" ]; then
            "$PY" -m kernel.launch "${PASSTHRU[@]}"
        fi
        exit 1
    fi
fi

# ── 6. запуск ────────────────────────────────────────────
step "6/7" "Запуск Contextor"

if [ "$MODE" = "check" ]; then
    "$PY" -m kernel.launch "${PASSTHRU[@]}"
    exit $?
fi

if [ "$MODE" = "cli" ]; then
    exec "$PY" -m kernel.launch "${PASSTHRU[@]}"
fi

# веб-интерфейс: пишем лог, ждём готовности
LOG="/tmp/contextor-web.log"
nohup "$PY" -m kernel.launch --web --port "$PORT" "${PASSTHRU[@]}" >"$LOG" 2>&1 &
WEBPID=$!

READY=0
for i in $(seq 1 40); do
    sleep 1
    if curl -s --max-time 1 "http://127.0.0.1:$PORT/" >/dev/null 2>&1; then
        READY=1; break
    fi
    if ! kill -0 "$WEBPID" 2>/dev/null; then break; fi
done

if [ "$READY" != "1" ]; then
    warn "интерфейс не поднялся за 40 с"
    say "     Последние строки лога:"
    tail -15 "$LOG" 2>/dev/null | sed 's/^/     /'
    exit 1
fi

ok "готово"

# ── 7. браузер ───────────────────────────────────────────
step "7/7" "Браузер"
URL="http://127.0.0.1:$PORT"
if [ "$OPEN_BROWSER" = "1" ]; then
    if grep -qi microsoft /proc/version 2>/dev/null && command -v cmd.exe >/dev/null 2>&1; then
        cmd.exe /c start "" "$URL" >/dev/null 2>&1 || true
    elif command -v xdg-open >/dev/null 2>&1; then
        xdg-open "$URL" >/dev/null 2>&1 || true
    elif command -v open >/dev/null 2>&1; then
        open "$URL" >/dev/null 2>&1 || true
    fi
    ok "открываю $URL"
else
    ok "браузер не открываю (--no-open)"
fi

say ""
say "  ================================================"
say "   Contextor работает"
say "   Адрес: $URL"
say ""
say "   Ctrl+C — остановить"
say "   Лог:   $LOG"
say "  ================================================"
say ""

# держим процесс на переднем плане, чтобы Ctrl+C останавливал
trap 'kill "$WEBPID" 2>/dev/null; exit 0' INT TERM
wait "$WEBPID"
