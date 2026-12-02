"""Local HTTP server that stands in for iLink and the Grok Bot webhook."""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse


class MockServer:
    def __init__(self, router) -> None:
        self.router = router
        self.requests: list[dict] = []
        self.lock = threading.Lock()
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self.httpd.mock = self  # type: ignore[attr-defined]
        self._thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self._thread.start()

    @property
    def base_url(self) -> str:
        host, port = self.httpd.server_address[:2]
        return f"http://{host}:{port}"

    def snapshot(self) -> list[dict]:
        with self.lock:
            return list(self.requests)

    def paths(self) -> list[str]:
        return [urlparse(item["path"]).path for item in self.snapshot()]

    def stop(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        self._thread.join(timeout=5)


class QueueRouter:
    def __init__(self, default: tuple[int, dict] | None = None) -> None:
        self.queues: dict[str, list[tuple[int, dict]]] = {}
        self.default = default or (200, {"ret": 0, "message_id": "srv-default", "msgs": []})
        self.delay: dict[str, float] = {}

    def push(self, path: str, status: int, body: dict) -> None:
        self.queues.setdefault(path, []).append((status, body))

    def __call__(self, item: dict) -> tuple[int, dict]:
        path = urlparse(item["path"]).path
        delay = self.delay.get(path, 0)
        if delay:
            import time

            time.sleep(delay)
        queue = self.queues.get(path)
        if queue:
            return queue.pop(0)
        return self.default


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def do_GET(self) -> None:
        self._handle()

    def do_POST(self) -> None:
        self._handle()

    def _handle(self) -> None:
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length else b""
        item = {
            "method": self.command,
            "path": self.path,
            "headers": {key.lower(): value for key, value in self.headers.items()},
            "body": body,
        }
        server = self.server.mock
        with server.lock:
            server.requests.append(item)
        status, payload = server.router(item)
        raw = payload if isinstance(payload, bytes) else json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def log_message(self, fmt: str, *args) -> None:
        return


def json_body(item: dict) -> dict:
    if not item["body"]:
        return {}
    return json.loads(item["body"].decode("utf-8"))
