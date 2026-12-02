"""Long-poll iLink and forward each new user message to Grok Bot.

The cursor advances only after the batch is handled. A webhook failure leaves
the cursor in place and records only the messages already accepted, so a
restart does not deliver those twice and does not drop the failed one.
"""

from __future__ import annotations

import fcntl
import json
import random
import threading
from contextlib import contextmanager
from dataclasses import dataclass

from .callback_server import build_callback_server
from .config import Settings
from .errors import EXIT_NO_SESSION, EXIT_OK, DaemonBusy, IlinkError, NoSession, SessionExpired
from .ilink_client import IlinkClient, classify_payload
from .normalize import build_payload, normalize_message
from .outbound import send_reply
from .redact import get_logger
from .store import StateStore, message_id_of
from .webhook import WebhookClient

logger = get_logger()


@dataclass
class PollOutcome:
    forwarded: int = 0
    dropped: int = 0
    echoed: int = 0
    skipped: int = 0
    cursor_advanced: bool = False
    webhook_error: str | None = None


class BridgeDaemon:
    def __init__(
        self,
        settings: Settings,
        store: StateStore | None = None,
        *,
        sleeper=None,
        max_cycles: int | None = None,
        on_ready=None,
        webhook: WebhookClient | None = None,
    ) -> None:
        self.settings = settings
        self.store = store or StateStore(settings.data_dir)
        self.sleeper = sleeper or _default_sleep
        self.max_cycles = max_cycles
        self.on_ready = on_ready
        self.webhook = webhook
        self._backoff = 1.0
        self._backoff_max = 60.0
        self._stop = False
        self._lock_handle = None

    def request_stop(self) -> None:
        self._stop = True

    def run(self) -> int:
        self.store.ensure()
        try:
            self._acquire_lock()
        except DaemonBusy as exc:
            logger.error("%s", exc)
            return exc.exit_code
        session = self.store.load_session()
        if not session.get("bot_token"):
            logger.error("no iLink session; run the login command")
            self._release_lock()
            return EXIT_NO_SESSION
        client = self._client(session)
        try:
            client.notify_start()
        except IlinkError as exc:
            logger.warning("notify start failed: %s", exc)
        server = None
        thread = None
        if self.settings.callback_enabled:
            server = build_callback_server(self.settings, self.store)
            thread = threading.Thread(target=server.serve_forever, name="callback", daemon=True)
            thread.start()
            host, port = server.server_address[:2]
            logger.info("callback listening on %s:%s", host, port)
        try:
            if server is not None:
                bound_host, bound_port = server.server_address[:2]
                guessed = f"http://{self.settings.callback_host}:{self.settings.callback_port}/send"
                if self.settings.callback_public_url in {None, guessed} or str(
                    self.settings.callback_public_url
                ).endswith(":0/send"):
                    self.settings.callback_public_url = f"http://{bound_host}:{bound_port}/send"
            if self.on_ready is not None:
                self.on_ready(server)
            cycles = 0
            while not self._stop and (self.max_cycles is None or cycles < self.max_cycles):
                cycles += 1
                try:
                    outcome = self.poll_once()
                except NoSession:
                    logger.error("no iLink session; run the login command")
                    return EXIT_NO_SESSION
                except SessionExpired:
                    logger.error("iLink session expired or was rejected; run login again")
                    self._backoff = max(self._backoff, 30.0)
                    self._backoff_sleep()
                    continue
                except IlinkError as exc:
                    logger.error("iLink poll failed: %s", exc)
                    self._backoff_sleep()
                    continue
                except Exception as exc:
                    logger.error("poll loop error (%s)", type(exc).__name__)
                    self._backoff_sleep()
                    continue
                if outcome.webhook_error == "session_expired":
                    logger.error("iLink session expired while sending; run login again")
                    self._backoff = max(self._backoff, 30.0)
                    self._backoff_sleep()
                elif outcome.webhook_error:
                    self._backoff_sleep()
                else:
                    self._backoff = 1.0
            return EXIT_OK
        finally:
            if server is not None:
                server.shutdown()
                server.server_close()
            if thread is not None:
                thread.join(timeout=2)
            try:
                self._client(self.store.load_session()).notify_stop()
            except Exception as exc:
                logger.warning("notify stop failed (%s)", type(exc).__name__)
            self._release_lock()

    def poll_once(self) -> PollOutcome:
        session = self.store.load_session()
        token = session.get("bot_token")
        if not isinstance(token, str) or not token:
            raise NoSession()
        client = self._client(session)
        old_cursor = session.get("get_updates_buf") if isinstance(session.get("get_updates_buf"), str) else ""
        data = client.get_updates(old_cursor)
        kind = classify_payload(data)
        if kind == "session_expired":
            raise SessionExpired()
        if kind != "ok":
            raise IlinkError("app_error", "iLink getupdates returned an error")
        new_cursor = data.get("get_updates_buf")
        if not isinstance(new_cursor, str) or new_cursor == "":
            new_cursor = old_cursor
        raw_messages = data.get("msgs") if isinstance(data.get("msgs"), list) else []
        fresh = self.store.select_unseen(raw_messages)
        outcome = PollOutcome()
        handled: list[str] = []
        failed = False
        allowlist = self.settings.allowlist
        for raw in fresh:
            mid = message_id_of(raw)
            inbound = normalize_message(raw)
            if inbound is None:
                outcome.skipped += 1
                if mid:
                    handled.append(mid)
                continue
            if allowlist is not None and inbound.sender_id not in allowlist:
                outcome.dropped += 1
                logger.info(
                    "dropped sender not in allowlist sender_id=%s message_id=%s",
                    inbound.sender_id,
                    mid or "",
                )
                if mid:
                    handled.append(mid)
                continue
            if inbound.context_token:
                self.store.remember_context_token(inbound.sender_id, inbound.context_token)
            if self.settings.echo:
                result = send_reply(
                    self.store,
                    inbound.sender_id,
                    inbound.text,
                    context_token=inbound.context_token,
                    chunk_bytes=self.settings.chunk_bytes,
                    fallback_base_url=self.settings.ilink_base_url,
                    api_timeout=self.settings.api_timeout,
                    allow_missing_context=True,
                )
                outcome.echoed += 1
                print(
                    json.dumps(
                        {
                            "echo": True,
                            "sender_id": inbound.sender_id,
                            "message_id": inbound.message_id,
                            "text": inbound.text,
                            "reply_sent": result.ok,
                            "error": result.error,
                        },
                        ensure_ascii=False,
                    ),
                    flush=True,
                )
                if result.error == "session_expired":
                    failed = True
                    outcome.webhook_error = "session_expired"
                    break
                if mid:
                    handled.append(mid)
                continue
            payload = build_payload(
                inbound,
                data_dir=self.settings.data_dir,
                callback_enabled=self.settings.callback_enabled,
                callback_public_url=self.settings.callback_public_url,
            )
            result = self._webhook().deliver(payload)
            if not result.ok:
                failed = True
                outcome.webhook_error = result.error
                logger.error("webhook delivery failed: %s", result.error or "unknown")
                break
            outcome.forwarded += 1
            if mid:
                handled.append(mid)
        if handled:
            self.store.mark_seen(handled)
        if not failed and new_cursor != old_cursor:
            self.store.save_cursor(new_cursor)
            outcome.cursor_advanced = True
        return outcome

    def _webhook(self) -> WebhookClient:
        if self.webhook is not None:
            return self.webhook
        if not self.settings.webhook_url or not self.settings.webhook_token:
            raise IlinkError("config", "webhook URL and token are required")
        self.webhook = WebhookClient(
            self.settings.webhook_url,
            self.settings.webhook_token,
            hmac_secret=self.settings.webhook_hmac_secret,
            attempts=self.settings.webhook_attempts,
            timeout=self.settings.api_timeout,
            sleeper=self.sleeper,
        )
        return self.webhook

    def _client(self, session: dict) -> IlinkClient:
        base = session.get("baseurl") if isinstance(session.get("baseurl"), str) and session.get("baseurl") else self.settings.ilink_base_url
        token = session.get("bot_token") if isinstance(session.get("bot_token"), str) else None
        return IlinkClient(
            str(base),
            token=token,
            api_timeout=self.settings.api_timeout,
            long_poll_timeout=self.settings.long_poll_timeout,
        )

    def _backoff_sleep(self) -> None:
        delay = self._backoff
        jittered = delay * (0.85 + random.random() * 0.30)
        self._backoff = min(delay * 2, self._backoff_max)
        self.sleeper(jittered)

    def _acquire_lock(self) -> None:
        self.store.ensure()
        handle = open(self.store.lock_path, "a+", encoding="utf-8")
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            handle.close()
            raise DaemonBusy()
        self._lock_handle = handle

    def _release_lock(self) -> None:
        handle = self._lock_handle
        self._lock_handle = None
        if handle is None:
            return
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        finally:
            handle.close()


def _default_sleep(seconds: float) -> None:
    import time

    time.sleep(seconds)


@contextmanager
def held_daemon_lock(store: StateStore):
    """Test helper: hold the daemon lock for the duration of the block."""
    store.ensure()
    handle = open(store.lock_path, "a+", encoding="utf-8")
    fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    try:
        yield
    finally:
        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        handle.close()
