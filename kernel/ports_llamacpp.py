"""Contextor Kernel — порт к llama.cpp (llama-server).

Главное преимущество перед Ollama: `/tokenize` существует и даёт точное
число токенов самой модели. Это снимает калибровочный overhead,
который приходилось держать константой (29) для Ollama.

Эндпоинты llama-server:
  GET  /health                  — живость
  POST /tokenize                — {content} -> {tokens:[...]}
  POST /v1/chat/completions     — OpenAI-совместимый чат
  GET  /props                   — параметры загруженной модели

Ядро не импортирует ничего из llama.cpp: только HTTP.
"""

from __future__ import annotations

import json
import urllib.error
import urllib.request

from .budget import HeuristicCounter

DEFAULT_BASE = "http://127.0.0.1:8085"


class LlamaCppError(RuntimeError):
    pass


class LlamaCpp:
    def __init__(self, base_url: str = DEFAULT_BASE, timeout: int = 300) -> None:
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout

    # ── низкий уровень ───────────────────────────────────────

    def _post(self, path: str, payload: dict, timeout: int | None = None) -> dict:
        url = f"{self.base_url}{path}"
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            url, data=data, headers={"Content-Type": "application/json"}, method="POST"
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout or self.timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            body = e.read().decode("utf-8", "replace")[:400]
            raise LlamaCppError(f"HTTP {e.code} on {path}: {body}") from e
        except (urllib.error.URLError, TimeoutError) as e:
            raise LlamaCppError(f"cannot reach {self.base_url}: {e}") from e

    def _get(self, path: str, timeout: int = 10) -> dict:
        try:
            with urllib.request.urlopen(
                f"{self.base_url}{path}", timeout=timeout
            ) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as e:
            raise LlamaCppError(f"cannot GET {path}: {e}") from e

    # ── служебное ────────────────────────────────────────────

    def health(self) -> dict:
        return self._get("/health")

    def is_ready(self) -> bool:
        try:
            return self.health().get("status") == "ok"
        except LlamaCppError:
            return False

    def props(self) -> dict:
        """Параметры загруженной модели: слои, KV-головы, размер окна."""
        return self._get("/props")

    def n_ctx(self) -> int:
        try:
            return int(self.props().get("default_generation_settings", {}).get("n_ctx", 0))
        except (LlamaCppError, TypeError, ValueError):
            return 0

    # ── точный токенизатор ───────────────────────────────────

    def count_tokens(self, text: str) -> int:
        """Точное число токенов модели. Ключевое отличие от Ollama."""
        if not text:
            return 0
        out = self._post("/tokenize", {"content": text}, timeout=60)
        return len(out.get("tokens", []))

    def make_counter(self, fallback: bool = True):
        """Вернуть ExactCounter через /tokenize, иначе эвристику.

        Шаблонный overhead у llama.cpp не нужен: /tokenize считает сам текст,
        а служебные токены чата добавляются сервером отдельно.
        """
        from .budget import ExactCounter

        try:
            self.count_tokens("test")
        except LlamaCppError:
            if not fallback:
                raise
            return HeuristicCounter()

        return ExactCounter(lambda t: self.count_tokens(t), per_message_overhead=0)

    # ── генерация ────────────────────────────────────────────

    def chat(
        self,
        messages: list[dict],
        temperature: float = 0.7,
        max_tokens: int = 800,
        timeout: int | None = None,
    ) -> str:
        payload = {
            "messages": messages,
            "stream": False,
            "temperature": temperature,
            "max_tokens": max_tokens,
        }
        out = self._post("/v1/chat/completions", payload, timeout=timeout)
        try:
            return str(out["choices"][0]["message"]["content"])
        except (KeyError, IndexError, TypeError) as e:
            raise LlamaCppError(f"unexpected chat response: {str(out)[:200]}") from e

    def __repr__(self) -> str:
        return f"LlamaCpp(base={self.base_url})"
