# Установка

Три шага: зависимости, токенизаторы, движок.

---

## 1. Зависимости

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install tokenizers
```

`tokenizers` — единственная внешняя зависимость ядра. Всё остальное
стандартная библиотека Python.

Проверка версии:
```bash
python --version    # нужно 3.10+
```

---

## 2. Токенизаторы

```bash
./scripts/fetch-tokenizers.sh
```

Скачивает ~27 МБ. Нужны для точного подсчёта токенов: без них бюджет
считается эвристикой (4 символа на токен), что на русском языке
занижает на 20%.

Проверка:
```bash
python -c "
from kernel.budget import LocalTokenizerCounter
c = LocalTokenizerCounter('kernel/tokenizers/qwen2.5-tokenizer.json')
print('привет →', c.count('привет'), 'токенов')
"
```

---

## 3. Движок

Ядро не содержит генератора. Нужен один из двух движков.

### Вариант A: Ollama

```bash
ollama pull qwen3:8b
ollama serve &
```

Проверка:
```bash
curl -s http://127.0.0.1:11434/api/version
```

Плюс: простая установка, автоскачивание моделей.
Минус: нет `/tokenize` — ядро считает токены локальным `tokenizer.json`
плюс калиброванный overhead шаблона (+29 токенов). Точность сохраняется.

### Вариант B: llama.cpp

```bash
./llama-server \
  -m model.gguf \
  --port 8090 \
  --host 0.0.0.0 \
  -fa on \
  --ctx-size 16384 \
  --parallel 1
```

Проверка:
```bash
curl -s http://127.0.0.1:8090/health
# {"status":"ok"}
```

Плюс: точный `/tokenize` — расхождений с моделью **ноль** (проверено).

**Важно:** `--host 0.0.0.0`, не `127.0.0.1`. Иначе из другого
контейнера/машины не достучитесь.

**Важно:** `--ctx-size` держите 8–16K. Больше — это VRAM на пустоту:
ядро всё равно не даст окну вырасти.

---

## 4. Запуск

```bash
# CLI — движок определится сам
python -m kernel.chat --num-ctx 16384

# явно llama.cpp
python -m kernel.chat \
  --backend llamacpp \
  --url http://127.0.0.1:8090 \
  --num-ctx 16384

# веб-интерфейс
python -m kernel.webapp \
  --backend llamacpp \
  --url http://127.0.0.1:8090 \
  --port 5006 --host 0.0.0.0
```

Открыть `http://localhost:5006`.

### Если движок на другой машине

`--url` принимает любой адрес:

```bash
python -m kernel.chat --backend llamacpp --url http://192.168.1.50:8090
```

В Docker Desktop адрес хоста — `host.docker.internal`, но **не всегда**.
Проверить фактический:
```bash
getent hosts host.docker.internal
```

Шлюз `172.17.0.1` в Docker Desktop **не работает** — он не хост.

---

## 5. Тесты

```bash
python -m unittest kernel.test_kernel kernel.test_pipeline \
    kernel.test_verifier kernel.test_dedup kernel.test_summarize
```

Ожидается `Ran 91 tests ... OK`.

Живые тесты (верификатор на модели, дедупликация на эмбеддингах)
пропускаются, если движок недоступен — это `skipped=N`, а не сбой.

---

## Перенос памяти на другой носитель

Память можно выгрузить в папку (рабочий стол, флешка, сетевой диск)
и восстановить на другой машине с проверкой целостности.

### Выгрузить

```bash
python -m kernel.export_cli export \
    --ledger kernel/web_llamacpp.json \
    --to ~/Desktop
```

Создаётся папка `contextor-memory-YYYYMMDD-HHMMSS`:

```
manifest.json    что внутри: сколько фактов, ход, контрольная сумма
memory.json      вся память (в работе + в запасе), читаемый JSON
```

### Посмотреть, что внутри

```bash
python -m kernel.export_cli inspect ~/Desktop/contextor-memory-20261130-152019
```

### Проверить целостность после переноса

```bash
python -m kernel.export_cli verify /media/usb/contextor-memory-20261130-152019
# [OK] цело (фактов: 4, ход: 3)
```

Если файл повреждён при копировании:

```
[ПОВРЕЖДЁН] контрольная сумма не совпала: 268eec2e6ae7 != a1b2c3d4e5f6
```

### Восстановить

```bash
python -m kernel.export_cli import \
    /media/usb/contextor-memory-20261130-152019 \
    --ledger kernel/web_llamacpp.json
```

Если память уже существует, импорт **откажется** перезаписывать без флага
`--force`. С флагом — сначала делает резервную копию `.before-import`.

### Что переносится

| | |
|---|---|
| Факты в работе | да |
| Факты в запасе (cold) | да |
| Связи «провал после правки» | да |
| Номер хода | да |
| Кириллица | без искажений (UTF-8) |
| Векторы эмбеддингов | **нет** — пересчитываются при первом поиске |

Векторы не переносятся намеренно: они зависят от конкретной модели
эмбеддингов, и тащить их между машинами — источник тихой несовместимости.
Пересчёт занимает ~150 мс на факт.

---

## Что делать, если

| Симптом | Причина | Решение |
|---|---|---|
| `движок недоступен` | ни Ollama, ни llama.cpp не отвечают | проверить `/health` вручную |
| `модель не найдена` | имя модели не совпадает | `ollama list` или `/v1/models` |
| ответ медленный (10–20 с) | первая загрузка модели в VRAM | второй запрос быстрее |
| `no usable GPU found` | llama.cpp собран без CUDA | пересобрать с `-DGGML_CUDA=ON` |
| бюджет врёт на 20% | нет токенизатора | `./scripts/fetch-tokenizers.sh` |
