#!/usr/bin/env bash
# ============================================================
# Скачивание токенизаторов моделей
#
# Токенизаторы нужны ядру для ТОЧНОГО подсчёта токенов.
# Без них бюджет считается эвристикой (4 символа на токен),
# что на русском языке занижает на ~20%.
#
# В git они не лежат: 27 МБ, и это данные модели, а не код.
# ============================================================
set -euo pipefail

DIR="$(cd "$(dirname "$0")/.." && pwd)/kernel/tokenizers"
mkdir -p "$DIR"

echo "[1/2] Qwen2.5 tokenizer (для моделей Qwen, MiMo, и как fallback)"
if [ ! -f "$DIR/qwen2.5-tokenizer.json" ]; then
    curl -fsSL -o "$DIR/qwen2.5-tokenizer.json" \
        "https://huggingface.co/Qwen/Qwen2.5-1.5B-Instruct/resolve/main/tokenizer.json"
    echo "      скачан: $(du -h "$DIR/qwen2.5-tokenizer.json" | cut -f1)"
else
    echo "      уже есть"
fi

echo "[2/2] MiMo tokenizer (для MiMo-V2.6)"
if [ ! -f "$DIR/mimo-v2.6-tokenizer.json" ]; then
    curl -fsSL -o "$DIR/mimo-v2.6-tokenizer.json" \
        "https://huggingface.co/XiaomiMiMo/MiMo-V2.6-Distill-Qwen-9B/resolve/main/tokenizer.json"
    echo "      скачан: $(du -h "$DIR/mimo-v2.6-tokenizer.json" | cut -f1)"
else
    echo "      уже есть"
fi

echo ""
echo "Готово. Токенизаторы в: $DIR"
echo ""
echo "Проверка:"
echo "  /opt/venv/bin/python -c \"from kernel.budget import LocalTokenizerCounter; \\"
echo "    c = LocalTokenizerCounter('kernel/tokenizers/qwen2.5-tokenizer.json'); print(c.count('привет'))\""
