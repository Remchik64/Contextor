# Быстрый запуск

Два пути (Ollama или llama.cpp), две системы (Windows, Linux/WSL).

Всё сводится к одной команде — лаунчер сам находит движок, проверяет модели
и объясняет, чего не хватает.

---

## Шаг 0: один раз поставить зависимости

### Linux / WSL / macOS

```bash
cd contextor
python3 -m venv .venv
source .venv/bin/activate
pip install tokenizers
./scripts/fetch-tokenizers.sh      # ~27 МБ, нужны для точного бюджета
```

### Windows (PowerShell или cmd)

```bat
cd contextor
python -m venv .venv
.venv\Scripts\activate
pip install tokenizers
```

Токенизаторы на Windows: проще запустить `bash scripts/fetch-tokenizers.sh`
из Git Bash или WSL. Либо скачать два файла вручную в `kernel/tokenizers/`.

**Без токенизаторов ядро работает**, но бюджет считает приблизительно
(4 символа на токен) — на русском это занижает на 20%.

---

## Проверка окружения

Одна команда, ничего не запускает:

```bash
./start.sh --check          # Linux / WSL / macOS
start.bat --check           # Windows
```

Покажет примерно так:

```
==============================================================
  Contextor — проверка окружения
==============================================================
  ОС:        Linux 6.6.87.2-microsoft-standard-WSL2
  Python:    3.13.12

  Ollama:    работает на http://127.0.0.1:11434
             моделей: 3
             чат: qwen2.5:1.5b, mimo-v2.6:9b

  llama.cpp: не найден
             запустить: llama-server -m model.gguf --port 8090 --host 0.0.0.0

  Токенизаторы: mimo-v2.6-tokenizer.json, qwen2.5-tokenizer.json

==============================================================
  Можно запускать
==============================================================
```

---

## Путь A: Ollama

### 1. Поставить движок

| Система | Как |
|---|---|
| Windows | скачать с https://ollama.com/download |
| Linux / WSL | `curl -fsSL https://ollama.com/install.sh \| sh` |

### 2. Скачать модели

```bash
ollama pull qwen3:8b              # чат-модель (сильнее, ~5 ГБ)
ollama pull nomic-embed-text      # эмбеддинги для поиска по смыслу (~274 МБ)
```

Если VRAM мало — `qwen2.5:1.5b` вместо `qwen3:8b`.

### 3. Запустить

```bash
ollama serve &

./start.sh                 # чат
./start.sh --web           # веб на http://localhost:5006
```

На Windows: `start.bat` или `start.bat --web`.

---

## Путь B: llama.cpp

Точнее: llama.cpp отдаёт `/tokenize`, и ядро считает токены **без расхождений**
(проверено: 0 разницы на четырёх текстах).

### 1. Собрать

```bash
curl -fsSL https://ollama.com/download/ollama-linux-amd64.tgz -o /tmp/o.tgz
# или собрать llama.cpp:
git clone https://github.com/ggml-org/llama.cpp && cd llama.cpp
cmake -B build -DGGML_CUDA=ON && cmake --build build -j 8
```

### 2. Запустить движок

```bash
./llama-server \
  -m model.gguf \
  --port 8090 \
  --host 0.0.0.0 \
  -fa on \
  --ctx-size 16384 \
  --parallel 1
```

**Три флага, которые нельзя убрать:**

| Флаг | Почему |
|---|---|
| `--host 0.0.0.0` | иначе из другого процесса/машины не достучитесь |
| `-fa on` | flash attention: быстрее и меньше VRAM |
| `--parallel 1` | иначе KV-кэш умножается на число слотов |

### 3. Запустить ядро

```bash
./start.sh --backend llamacpp --url http://127.0.0.1:8090
```

Окно подхватится из `/props` автоматически, переопределяется `--num-ctx`.

---

## Особая ситуация: движок в WSL, ядро в Docker

Это самый частый источник «движок недоступен». Причина: `127.0.0.1`
в контейнере — это сам контейнер, а не хост.

```bash
# узнать адрес хоста из контейнера
getent hosts host.docker.internal
# 192.168.65.254  host.docker.internal
```

Затем запускать с явным адресом:

```bash
python -m kernel.launch --backend llamacpp --url http://192.168.65.254:8090
```

**Шлюз `172.17.0.1` в Docker Desktop не работает** — проверено, порты там
закрыты, хотя сеть живая. Лаунчер пробует несколько адресов сам, но если
движок на нестандартном порту — `--url` обязателен.

---

## Что делает лаунчер

| Шаг | Действие |
|---|---|
| 1 | Ищет живой движок по четырём адресам хоста |
| 2 | Проверяет модели и токенизаторы |
| 3 | Объясняет, чего не хватает, вместо «недоступен» |
| 4 | Запускает чат или веб |

---

## Все флаги

| Флаг | Значение |
|---|---|
| `--backend ollama\|llamacpp` | явно выбрать движок |
| `--url адрес` | адрес, если нестандартный |
| `--model имя` | модель (для Ollama) |
| `--num-ctx N` | размер окна |
| `--web` | веб-интерфейс вместо чата |
| `--port N` | порт веба (по умолчанию 5006) |
| `--host адрес` | адрес веба (по умолчанию 0.0.0.0) |
| `--session файл` | файл памяти |
| `--check` | только проверка, без запуска |

---

## Если что-то не так

| Симптом | Причина | Решение |
|---|---|---|
| `НУЖЕН ХОТЯ БЫ ОДИН ДВИЖОК` | ни Ollama, ни llama.cpp не запущены | см. Путь A или B |
| `движок недоступен` | запущен на `127.0.0.1`, ядро в другом окружении | `--host 0.0.0.0` на движке |
| `модель не найдена` | имя не совпало | `ollama list` |
| первый ответ 10–15 с | модель грузится в VRAM | второй запрос быстрее |
| бюджет врёт на 20% | нет токенизаторов | `./scripts/fetch-tokenizers.sh` |
| `no usable GPU found` | llama.cpp собран без CUDA | пересобрать с `-DGGML_CUDA=ON` |
