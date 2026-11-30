#!/usr/bin/env bash
# ============================================================
# Contextor — запуск на Linux, WSL и macOS
#
#   ./start.sh              чат (движок найдётся сам)
#   ./start.sh --web        веб-интерфейс на http://localhost:5006
#   ./start.sh --check      только проверить окружение
#
# Всё остальное передаётся ядру: --backend, --url, --model, --num-ctx
# ============================================================
set -euo pipefail

cd "$(dirname "$0")"

# Ищем Python: сначала venv проекта, потом системный.
if [ -x ".venv/bin/python" ]; then
    PY=".venv/bin/python"
elif [ -x "/opt/venv/bin/python" ]; then
    PY="/opt/venv/bin/python"
elif command -v python3 >/dev/null 2>&1; then
    PY="python3"
elif command -v python >/dev/null 2>&1; then
    PY="python"
else
    echo "Python не найден. Установи Python 3.10+ и повтори." >&2
    exit 1
fi

# Токенизаторы нужны для точного бюджета. Без них ядро работает,
# но считает токены приблизительно — предупреждаем один раз.
if [ ! -f "kernel/tokenizers/qwen2.5-tokenizer.json" ]; then
    echo "Токенизаторы не найдены. Загрузить сейчас? [y/N]"
    read -r answer
    case "$answer" in
        [yY]*) ./scripts/fetch-tokenizers.sh || true ;;
        *) echo "Продолжаю без них: бюджет будет приблизительным." ;;
    esac
    echo
fi

exec "$PY" -m kernel.launch "$@"
