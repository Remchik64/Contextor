"""Contextor Kernel — порт к Ollama (реальные прогоны).

Ядро не знает про Ollama. Здесь — адаптер:
  - точный токенизатор через /tokenize (если поддерживается);
  - chat-вызов генератора;
  - проверка доступности модели.

Всё, что делает этот модуль, находится на границе ядра, а не внутри него.
"""

from __future__ import annotations

import json
import urllib.error
import urllib.request

from .budget import ExactCounter, HeuristicCounter

DEFAULT_OLLAMA = "http://127.0.0.1:11434"


class OllamaError(RuntimeError):
    pass


class Ollama:
    def __init__(self, base_url: str = DEFAULT_OLLAMA, timeout: int = 300) -> None:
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
            raise OllamaError(f"HTTP {e.code} on {path}: {body}") from e
        except (urllib.error.URLError, TimeoutError) as e:
            raise OllamaError(f"cannot reach {self.base_url}: {e}") from e

    # ── служебное ────────────────────────────────────────────

    def version(self) -> str:
        with urllib.request.urlopen(f"{self.base_url}/api/version", timeout=10) as r:
            return json.loads(r.read())["version"]

    def list_models(self) -> list[str]:
        with urllib.request.urlopen(f"{self.base_url}/api/tags", timeout=10) as r:
            data = json.loads(r.read())
        return [m["name"] for m in data.get("models", [])]

    def has_model(self, name: str) -> bool:
        short = name.split(":")[0]
        return any(m == name or m.split(":")[0] == short for m in self.list_models())

    # ── токенизатор (ExactCounter) ───────────────────────────

    def make_counter(self, model: str, fallback: bool = True):
        """Вернуть ExactCounter через /tokenize, иначе HeuristicCounter.

        Проверяем реально: не все сборки отдают /tokenize.
        """
        try:
            out = self._post("/tokenize", {"model": model, "content": "test"}, timeout=20)
            if "tokens" in out:
                def count_fn(text: str, _model: str = model) -> int:
                    res = self._post(
                        "/tokenize", {"model": _model, "content": text}, timeout=60
                    )
                    return len(res.get("tokens", []))

                return ExactCounter(count_fn)
        except OllamaError:
            pass
        if not fallback:
            raise OllamaError("exact tokenizer unavailable and fallback disabled")
        return HeuristicCounter()

    # ── эмбеддинги ───────────────────────────────────────────

    def make_embedder(self, model: str = "nomic-embed-text", timeout: int = 30):
        """Вернуть функцию embed(text) -> list[float] | None.

        Нужна для гибридного поиска (recall) и дедупликации. Если модель
        недоступна — возвращает функцию, которая отдаёт None: ядро
        продолжает работать на лексике, а не падает (мягкая деградация).
        """

        def embed(text: str) -> list[float] | None:
            try:
                out = self._post(
                    "/api/embeddings",
                    {"model": model, "prompt": text[:512]},
                    timeout=timeout,
                )
                vec = out.get("embedding")
                return vec if isinstance(vec, list) and vec else None
            except OllamaError:
                return None

        return embed

    # ── генерация ────────────────────────────────────────────

    def chat(
        self,
        model: str,
        messages: list[dict],
        temperature: float = 0.2,
        max_tokens: int = 512,
        num_ctx: int = 4096,
        seed: int | None = 42,
    ) -> str:
        payload = {
            "model": model,
            "messages": messages,
            "stream": False,
            "options": {
                "temperature": temperature,
                "num_predict": max_tokens,
                "num_ctx": num_ctx,
            },
        }
        if seed is not None:
            payload["options"]["seed"] = seed
        out = self._post("/api/chat", payload)
        msg = out.get("message") or {}
        return str(msg.get("content", ""))
