"""Contextor Kernel — адаптивный бэкенд под разные движки.

Ядру не важно, кто отвечает: Ollama, llama.cpp или внешний API.
Важно, что у всех одинаковый контракт:

    count(text) -> int          точное или приблизительное число токенов
    chat(messages, ...) -> str  генерация ответа
    name -> str                 человекочитаемое имя бэкенда
    exact_tokens -> bool         точный ли счётчик

Автоопределение (A1): бэкенд выбирается по доступным эндпоинтам, а не
по конфигу вслепую. Если указан явно — конфиг побеждает.

A1. Автоопределение: llama.cpp (/health) -> Ollama (/api/version) -> ошибка.
A2. Каждый бэкенд возвращает точность счётчика: llava.cpp точный, Ollama
    точный через tokenizer.json, внешний API — эвристика.
A3. Падение движка не роняет ядро: ошибка поднимается наверх, вызывающая
    сторона решает (чат покажет сообщение, тесты увидят исключение).
A4. Ни один бэкенд не тянет зависимости: только HTTP.
"""

from __future__ import annotations

import json
import logging
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path

from .budget import ExactCounter, HeuristicCounter

logger = logging.getLogger(__name__)

OLLAMA_DEFAULT = "http://127.0.0.1:11434"
LLAMACPP_DEFAULT = "http://127.0.0.1:8085"
TOKENIZER_PATHS = (
    "kernel/tokenizers/mimo-v2.6-tokenizer.json",
    "kernel/tokenizers/qwen2.5-tokenizer.json",
)


class BackendError(RuntimeError):
    pass


@dataclass
class BackendInfo:
    name: str
    base_url: str
    exact_tokens: bool
    model: str = ""

    def as_dict(self) -> dict:
        return {
            "name": self.name,
            "base_url": self.base_url,
            "exact_tokens": self.exact_tokens,
            "model": self.model,
        }


# ── общий HTTP ────────────────────────────────────────────────

def _post_json(url: str, payload: dict, timeout: int) -> dict:
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url, data=data, headers={"Content-Type": "application/json"}, method="POST"
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", "replace")[:300]
        raise BackendError(f"HTTP {e.code}: {body}") from e
    except (urllib.error.URLError, TimeoutError) as e:
        raise BackendError(f"connection failed: {e}") from e


def _get_json(url: str, timeout: int = 5) -> dict:
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as e:
        raise BackendError(f"GET failed: {e}") from e


# ── бэкенды ───────────────────────────────────────────────────

class OllamaBackend:
    """Ollama: точный счётчик через локальный tokenizer.json.

    /tokenize у Ollama отсутствует (это не llama.cpp), поэтому точность
    достигается локальным файлом токенизатора целевой модели.
    """

    name = "ollama"

    def __init__(
        self,
        base_url: str = OLLAMA_DEFAULT,
        model: str = "mimo-v2.6:9b",
        tokenizer_path: str | None = None,
        template_overhead: int = 29,
        timeout: int = 600,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.timeout = timeout
        self._counter = None
        self._tokenizer_path = tokenizer_path
        self._template_overhead = template_overhead

    # токенизатор

    def _build_counter(self):
        path = self._tokenizer_path
        if path is None:
            for candidate in TOKENIZER_PATHS:
                if Path(candidate).exists():
                    path = candidate
                    break
        if path and Path(path).exists():
            try:
                from .budget import LocalTokenizerCounter

                return LocalTokenizerCounter(
                    path, template_overhead=self._template_overhead
                )
            except Exception as e:
                logger.warning("[ollama] tokenizer load failed: %s", e)
        logger.warning("[ollama] токенизатор не найден — эвристика с запасом")
        return HeuristicCounter()

    @property
    def counter(self):
        if self._counter is None:
            self._counter = self._build_counter()
        return self._counter

    @property
    def exact_tokens(self) -> bool:
        return self.counter.exact

    def count(self, text: str) -> int:
        return self.counter.count(text)

    def count_messages(self, messages: list[dict]) -> int:
        return self.counter.count_messages(messages)

    # служебное

    def version(self) -> str:
        return _get_json(f"{self.base_url}/api/version").get("version", "?")

    def has_model(self, model: str | None = None) -> bool:
        target = model or self.model
        try:
            data = _get_json(f"{self.base_url}/api/tags")
        except BackendError:
            return False
        names = {m.get("name", "") for m in data.get("models", [])}
        short = target.split(":")[0]
        return any(n == target or n.split(":")[0] == short for n in names)

    # генерация

    def chat(
        self,
        messages: list[dict],
        temperature: float = 0.7,
        max_tokens: int = 800,
        num_ctx: int = 2048,
        **kwargs,
    ) -> str:
        out = _post_json(
            f"{self.base_url}/api/chat",
            {
                "model": self.model,
                "messages": messages,
                "stream": False,
                "options": {
                    "temperature": temperature,
                    "num_predict": max_tokens,
                    "num_ctx": num_ctx,
                },
            },
            timeout=self.timeout,
        )
        return str((out.get("message") or {}).get("content", ""))

    def info(self) -> BackendInfo:
        return BackendInfo(
            name=self.name,
            base_url=self.base_url,
            exact_tokens=self.exact_tokens,
            model=self.model,
        )


class LlamaCppBackend:
    """llama.cpp: точный счётчик через /tokenize самого движка.

    Это точнее Ollama: число токенов даёт та же модель, что генерирует.
    """

    name = "llamacpp"

    def __init__(
        self,
        base_url: str = LLAMACPP_DEFAULT,
        model: str = "local",
        timeout: int = 600,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.timeout = timeout
        self._counter = None

    # точный токенизатор

    def count(self, text: str) -> int:
        if not text:
            return 0
        out = _post_json(
            f"{self.base_url}/tokenize", {"content": text}, timeout=60
        )
        return len(out.get("tokens", []))

    def count_messages(self, messages: list[dict]) -> int:
        return sum(self.count(str(m.get("content", ""))) for m in messages)

    @property
    def counter(self):
        if self._counter is None:
            self._counter = ExactCounter(self.count, per_message_overhead=0)
        return self._counter

    @property
    def exact_tokens(self) -> bool:
        return True

    # служебное

    def health(self) -> dict:
        return _get_json(f"{self.base_url}/health")

    def is_ready(self) -> bool:
        try:
            return self.health().get("status") == "ok"
        except BackendError:
            return False

    def n_ctx(self) -> int:
        try:
            props = _get_json(f"{self.base_url}/props")
            return int(
                props.get("default_generation_settings", {}).get("n_ctx", 0)
            )
        except (BackendError, TypeError, ValueError):
            return 0

    # генерация

    def chat(
        self,
        messages: list[dict],
        temperature: float = 0.7,
        max_tokens: int = 800,
        **kwargs,
    ) -> str:
        out = _post_json(
            f"{self.base_url}/v1/chat/completions",
            {
                "messages": messages,
                "stream": False,
                "temperature": temperature,
                "max_tokens": max_tokens,
            },
            timeout=self.timeout,
        )
        try:
            return str(out["choices"][0]["message"]["content"])
        except (KeyError, IndexError, TypeError) as e:
            raise BackendError(f"unexpected response: {str(out)[:200]}") from e

    def info(self) -> BackendInfo:
        return BackendInfo(
            name=self.name,
            base_url=self.base_url,
            exact_tokens=True,
            model=self.model,
        )


# ── автоопределение (A1) ──────────────────────────────────────

def detect_backend(
    model: str = "mimo-v2.6:9b",
    prefer: str | None = None,
    ollama_url: str = OLLAMA_DEFAULT,
    llamacpp_url: str = LLAMACPP_DEFAULT,
) -> OllamaBackend | LlamaCppBackend:
    """Выбрать бэкенд по доступным эндпоинтам.

    prefer="ollama" | "llamacpp" | None — явное указание побеждает.
    """
    if prefer == "ollama":
        return OllamaBackend(base_url=ollama_url, model=model)
    if prefer == "llamacpp":
        return LlamaCppBackend(base_url=llamacpp_url, model=model)

    # A1: сначала llama.cpp (точнее), потом Ollama
    try:
        _get_json(f"{llamacpp_url}/health", timeout=3)
        return LlamaCppBackend(base_url=llamacpp_url, model=model)
    except BackendError:
        pass

    try:
        _get_json(f"{ollama_url}/api/version", timeout=3)
        return OllamaBackend(base_url=ollama_url, model=model)
    except BackendError as e:
        raise BackendError(
            f"ни llama.cpp ({llamacpp_url}), ни Ollama ({ollama_url}) не доступны"
        ) from e
