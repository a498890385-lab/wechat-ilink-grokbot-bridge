"""Authenticated ``POST /send`` for a Grok Bot routine that cannot run the local CLI.

The server binds to 127.0.0.1 unless configured otherwise, and it refuses to
start unless ``BRIDGE_CALLBACK_TOKEN`` is present and strong.
"""

from __future__ import annotations

import hmac
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

from .config import Settings, assert_strong_bearer
from .errors import ConfigError
from .outbound import send_reply
from .redact import get_logger, get_redactor
from .store import StateStore

logger = get_logger()

MAX_BODY_BYTES = 262144


def secrets_equal(presented: str, expected: str) -> bool:
    left = presented.encode("utf-8")
    right = expected.encode("utf-8")
    if len(left) != len(right):
        return False
    return hmac.compare_digest(left, right)


def extract_bearer(header: str | None) -> str | None:
    if not header:
        return None
    parts = header.strip().split(None, 1)
    if len(parts) != 2 or parts[0].lower() != "bearer":
        return None
    token = parts[1].strip()
    return token or None


class CallbackHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, server_address, handler, settings: Settings, store: StateStore) -> None:
        super().__init__(server_address, handler)
        self.settings = settings
        self.store = store
        self.send_lock = threading.Lock()


class CallbackHandler(BaseHTTPRequestHandler):
    server_version = "wechat-ilink-grokbot-bridge"
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt: str, *args) -> None:
        logger.info("callback %s", get_redactor().redact(fmt % args))

    def do_GET(self) -> None:
        path = urlparse(self.path).path
        if path == "/health":
            self._send_json(200, {"ok": True, "service": "wechat-ilink-grokbot-bridge"})
            return
        self._send_json(404, {"ok": False, "error": "not_found", "message": "unknown path"})

    def do_POST(self) -> None:
        path = urlparse(self.path).path
        if path != "/send":
            self._send_json(404, {"ok": False, "error": "not_found", "message": "unknown path"})
            return
        auth_error = self._authorize()
        if auth_error is not None:
            status, code, message = auth_error
            self._send_json(status, {"ok": False, "error": code, "message": message})
            return
        content_type = self.headers.get("Content-Type")
        if not _is_json(content_type):
            self._send_json(415, {"ok": False, "error": "unsupported_media_type", "message": "Content-Type must be application/json"})
            return
        raw_length = self.headers.get("Content-Length")
        if raw_length is None:
            self._send_json(411, {"ok": False, "error": "length_required", "message": "Content-Length is required"})
            return
        try:
            length = int(raw_length)
        except ValueError:
            self._send_json(400, {"ok": False, "error": "bad_request", "message": "Content-Length is not an integer"})
            return
        if length < 0 or length > MAX_BODY_BYTES:
            self._send_json(413, {"ok": False, "error": "payload_too_large", "message": "body exceeds 262144 bytes"})
            return
        raw = self.rfile.read(length) if length else b""
        try:
            payload = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            self._send_json(400, {"ok": False, "error": "bad_json", "message": "body is not valid JSON"})
            return
        if not isinstance(payload, dict):
            self._send_json(400, {"ok": False, "error": "bad_request", "message": "JSON body must be an object"})
            return
        to_user = payload.get("to_user_id")
        text = payload.get("text")
        if not isinstance(to_user, str) or not isinstance(text, str):
            self._send_json(
                400,
                {"ok": False, "error": "bad_request", "message": "to_user_id and text must be strings"},
            )
            return
        context = payload.get("context_token")
        if context is not None and not isinstance(context, str):
            self._send_json(400, {"ok": False, "error": "bad_request", "message": "context_token must be a string"})
            return
        settings: Settings = self.server.settings
        try:
            with self.server.send_lock:
                result = send_reply(
                    self.server.store,
                    to_user,
                    text,
                    context_token=context,
                    chunk_bytes=settings.chunk_bytes,
                    fallback_base_url=settings.ilink_base_url,
                    api_timeout=settings.api_timeout,
                )
        except Exception as exc:
            logger.error("callback send crashed (%s)", type(exc).__name__)
            self._send_json(500, {"ok": False, "error": "internal", "message": "send failed"})
            return
        http_status = _status_for(result.exit_code, result.ok)
        self._send_json(http_status, result.to_json())

    def _authorize(self) -> tuple[int, str, str] | None:
        expected = self.server.settings.callback_token or ""
        presented = extract_bearer(self.headers.get("Authorization"))
        if presented is None:
            return 401, "missing_token", "Authorization: Bearer token is required"
        get_redactor().add(presented)
        if not expected or not secrets_equal(presented, expected):
            return 401, "invalid_token", "bearer token was rejected"
        return None

    def _send_json(self, status: int, payload: dict) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)


def _is_json(value: str | None) -> bool:
    if not value:
        return False
    return value.split(";", 1)[0].strip().lower() == "application/json"


def _status_for(exit_code: int, ok: bool) -> int:
    if ok:
        return 200
    if exit_code == 2 or exit_code == 3:
        return 409
    if exit_code == 5:
        return 400
    if exit_code == 4:
        return 502
    return 500


def build_callback_server(settings: Settings, store: StateStore | None = None) -> CallbackHTTPServer:
    if not settings.callback_token:
        raise ConfigError(
            "BRIDGE_CALLBACK_TOKEN or BRIDGE_CALLBACK_TOKEN_FILE is required when the callback is enabled"
        )
    assert_strong_bearer(settings.callback_token, "BRIDGE_CALLBACK_TOKEN")
    if settings.callback_host not in {"127.0.0.1", "localhost", "::1"}:
        logger.warning(
            "callback host %s is not loopback; put TLS in front and keep the bearer token",
            settings.callback_host,
        )
    state = store or StateStore(settings.data_dir)
    state.ensure()
    server = CallbackHTTPServer(
        (settings.callback_host, settings.callback_port),
        CallbackHandler,
        settings,
        state,
    )
    return server


def serve_callback(settings: Settings, store: StateStore | None = None) -> None:
    server = build_callback_server(settings, store)
    host, port = server.server_address[:2]
    logger.info("callback listening on %s:%s", host, port)
    try:
        server.serve_forever()
    finally:
        server.server_close()
