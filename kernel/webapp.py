"""Contextor — веб-клиент чата поверх ядра.

Без внешних зависимостей: только stdlib. Причина простая — тестовый клиент
не должен тянуть FastAPI и uvicorn ради двух эндпоинтов.

API:
  GET  /              — страница чата
  GET  /api/state     — состояние памяти и статистика
  POST /api/chat      — {message} -> {reply, stats}
  POST /api/reset     — очистить историю (память сохраняется)

Безопасность:
  W1. Сервер слушает только 127.0.0.1 по умолчанию.
  W2. Сессия защищена Lock: ядро не потокобезопасно, гонки недопустимы.
  W3. Тело запроса ограничено по размеру.
"""

from __future__ import annotations

import argparse
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

from .chat import ChatSession
from .backend import BackendError, detect_backend

MAX_BODY = 64 * 1024  # W3
STATIC_DIR = Path(__file__).parent / "web"


class App:
    """Серверное состояние: одна сессия чата, один lock."""

    def __init__(
        self,
        model: str,
        num_ctx: int,
        storage: str,
        backend: str | None = None,
        backend_url: str | None = None,
    ) -> None:
        self.lock = threading.Lock()  # W2
        self.chat = ChatSession(
            model,
            num_ctx=num_ctx,
            storage=storage,
            prefer_backend=backend,
            backend_url=backend_url,
        )
        self.model = model

    def state(self) -> dict:
        chat = self.chat
        ledger = chat.ledger
        window = chat.window()
        return {
            "model": self.model,
            "turn": chat.turn,
            "compactions": chat.compactions,
            "ledger_hot": ledger.size(),
            "ledger_cold": len(ledger.cold),
            "history_messages": len(chat.history),
            "block_tokens": chat.counter.count(chat.compactor.build_block()),
            # Заполнение окна простыми числами: сколько занято, сколько осталось.
            "window": window,
            "facts": [
                {"kind": f.kind, "key": f.key, "tier": f.tier}
                for f in ledger.all()[:30]
            ],
        }

    def compact_now(self) -> dict:
        with self.lock:
            result = self.chat.compact_now()
            result["state"] = self.state()
            return result

    def send(self, message: str) -> dict:
        with self.lock:
            reply, stats = self.chat.send(message)
            return {"reply": reply, "stats": stats, "state": self.state()}

    def reset(self) -> dict:
        with self.lock:
            self.chat.history = []
            return {"ok": True, "state": self.state()}


class Handler(BaseHTTPRequestHandler):
    app: App  # задаётся при создании сервера

    server_version = "Contextor/1.0"

    # ── утилиты ответа ──────────────────────────────────────

    def _send(self, code: int, body: bytes, ctype: str) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, code: int, payload: dict) -> None:
        self._send(
            code,
            json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            "application/json; charset=utf-8",
        )

    def _read_json(self) -> dict:
        length = int(self.headers.get("Content-Length", 0) or 0)
        if length <= 0 or length > MAX_BODY:
            return {}
        raw = self.rfile.read(length)
        try:
            data = json.loads(raw.decode("utf-8"))
            return data if isinstance(data, dict) else {}
        except (json.JSONDecodeError, UnicodeDecodeError):
            return {}

    def log_message(self, fmt: str, *args) -> None:
        # Тихий лог: только ошибки, чтобы не засорять терминал.
        if args and str(args[1] if len(args) > 1 else "").startswith("4"):
            super().log_message(fmt, *args)

    # ── маршруты ────────────────────────────────────────────

    def do_GET(self) -> None:
        path = urlparse(self.path).path
        if path in ("/", "/index.html"):
            index = STATIC_DIR / "index.html"
            if not index.exists():
                self._send(500, b"UI not found", "text/plain; charset=utf-8")
                return
            self._send(200, index.read_bytes(), "text/html; charset=utf-8")
            return
        if path == "/api/state":
            self._json(200, self.app.state())
            return
        self._send(404, b"not found", "text/plain; charset=utf-8")

    def do_POST(self) -> None:
        path = urlparse(self.path).path
        if path == "/api/chat":
            data = self._read_json()
            message = str(data.get("message", "")).strip()
            if not message:
                self._json(400, {"error": "empty message"})
                return
            try:
                self._json(200, self.app.send(message))
            except Exception as e:  # не роняем сервер из-за одного запроса
                self._json(500, {"error": str(e)[:300]})
            return
        if path == "/api/compact":
            try:
                self._json(200, self.app.compact_now())
            except Exception as e:
                self._json(500, {"error": str(e)[:300]})
            return
        if path == "/api/reset":
            try:
                self._json(200, self.app.reset())
            except Exception as e:
                self._json(500, {"error": str(e)[:300]})
            return
        self._send(404, b"not found", "text/plain; charset=utf-8")


# ── запуск ──────────────────────────────────────────────────

def main() -> int:
    ap = argparse.ArgumentParser(description="Contextor web chat")
    ap.add_argument("--model", default="mimo-v2.6:9b")
    ap.add_argument("--num-ctx", type=int, default=2048)
    ap.add_argument("--port", type=int, default=5006)
    ap.add_argument("--host", default="127.0.0.1")  # W1
    ap.add_argument("--session", default="kernel/web_ledger.json")
    ap.add_argument(
        "--backend",
        choices=["ollama", "llamacpp"],
        default=None,
        help="движок; по умолчанию выбирается автоматически",
    )
    ap.add_argument(
        "--url",
        default=None,
        help="адрес движка, напр. http://192.168.65.254:8090",
    )
    args = ap.parse_args()

    probe = {"model": args.model, "prefer": args.backend}
    if args.url:
        probe["llamacpp_url" if args.backend == "llamacpp" else "ollama_url"] = args.url
    try:
        client = detect_backend(**probe)
    except BackendError as e:
        print(f"движок недоступен: {e}")
        return 2

    info = client.info()
    if hasattr(client, "has_model") and not client.has_model(args.model):
        print(f"модель {args.model} не найдена в {info.name}")
        return 2

    print(f"движок: {info.name} ({info.base_url}), точный счётчик: {info.exact_tokens}")
    print(f"модель: {args.model}")
    app = App(
        args.model,
        args.num_ctx,
        args.session,
        backend=args.backend,
        backend_url=args.url,
    )

    handler = type("BoundHandler", (Handler,), {"app": app})
    server = ThreadingHTTPServer((args.host, args.port), handler)
    server.daemon_threads = True

    print(f"Contextor UI: http://{args.host}:{args.port}")
    print(f"память: {app.chat.ledger.size()} фактов, ход: {app.chat.turn}")
    print("Ctrl+C — остановить\n")

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nостановлено")
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
