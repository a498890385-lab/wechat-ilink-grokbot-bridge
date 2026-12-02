"""Send a reply to a WeChat user through the persisted iLink session."""

from __future__ import annotations

import time
from dataclasses import dataclass, field

from .chunking import chunk_text
from .errors import (
    EXIT_BAD_ARGS,
    EXIT_NO_CONTEXT,
    EXIT_NO_SESSION,
    EXIT_OK,
    EXIT_SEND_FAILED,
    IlinkError,
    SessionExpired,
)
from .ilink_client import IlinkClient, classify_payload, new_client_id
from .redact import get_logger, get_redactor
from .store import StateStore

logger = get_logger()


@dataclass
class SendResult:
    ok: bool
    exit_code: int
    error: str | None = None
    message: str | None = None
    to_user_id: str | None = None
    chunks_sent: int = 0
    chunks_total: int = 0
    message_ids: list[str] = field(default_factory=list)

    def to_json(self) -> dict:
        payload = {
            "ok": self.ok,
            "to_user_id": self.to_user_id,
            "chunks_sent": self.chunks_sent,
            "chunks_total": self.chunks_total,
            "message_ids": self.message_ids,
        }
        if not self.ok:
            payload["error"] = self.error
            payload["message"] = get_redactor().redact(self.message or "")
        return payload


def clean_user_id(value: str) -> str:
    if not isinstance(value, str):
        raise ValueError("invalid to_user_id")
    text = value.strip()
    if not text or len(text) > 256 or any(ord(char) < 32 for char in text):
        raise ValueError("invalid to_user_id")
    return text


def client_for_session(
    store: StateStore,
    *,
    fallback_base_url: str,
    api_timeout: float,
    long_poll_timeout: float,
) -> tuple[dict, IlinkClient]:
    session = store.load_session()
    base = session.get("baseurl") if isinstance(session.get("baseurl"), str) and session.get("baseurl") else fallback_base_url
    token = session.get("bot_token") if isinstance(session.get("bot_token"), str) else None
    client = IlinkClient(
        str(base),
        token=token,
        api_timeout=api_timeout,
        long_poll_timeout=long_poll_timeout,
    )
    return session, client


def send_reply(
    store: StateStore,
    to_user_id: str,
    text: str,
    *,
    context_token: str | None = None,
    chunk_bytes: int = 1800,
    fallback_base_url: str = "https://ilinkai.weixin.qq.com",
    api_timeout: float = 20.0,
    allow_missing_context: bool = False,
    sleeper=time.sleep,
) -> SendResult:
    try:
        user_id = clean_user_id(to_user_id)
    except ValueError:
        return SendResult(
            False,
            EXIT_BAD_ARGS,
            "bad_request",
            "to_user_id is empty or contains control characters",
            to_user_id=None,
        )
    if not isinstance(text, str) or text.strip() == "":
        return SendResult(False, EXIT_BAD_ARGS, "empty_text", "text is empty", to_user_id=user_id)
    if len(text) > 100_000:
        return SendResult(False, EXIT_BAD_ARGS, "text_too_long", "text exceeds 100000 characters", to_user_id=user_id)

    session = store.load_session()
    token = session.get("bot_token")
    if not isinstance(token, str) or not token:
        return SendResult(
            False,
            EXIT_NO_SESSION,
            "missing_session",
            "no iLink session is saved; run the login command",
            to_user_id=user_id,
        )
    base = session.get("baseurl") if isinstance(session.get("baseurl"), str) and session.get("baseurl") else fallback_base_url
    client = IlinkClient(str(base), token=token, api_timeout=api_timeout)

    supplied = context_token.strip() if isinstance(context_token, str) and context_token.strip() else None
    cached = store.context_token_for(user_id)
    ctx = supplied or cached
    if not ctx and not allow_missing_context:
        return SendResult(
            False,
            EXIT_NO_CONTEXT,
            "missing_context_token",
            "no context_token is saved for this sender; ask them to message the bot once",
            to_user_id=user_id,
        )
    if ctx:
        get_redactor().add(ctx)

    try:
        chunks = chunk_text(text, chunk_bytes)
    except ValueError as exc:
        return SendResult(False, EXIT_BAD_ARGS, "bad_request", str(exc), to_user_id=user_id)

    message_ids: list[str] = []
    for index, chunk in enumerate(chunks, start=1):
        try:
            data = _deliver_chunk(client, user_id, chunk, ctx, sleeper)
        except SessionExpired:
            return SendResult(
                False,
                EXIT_SEND_FAILED,
                "session_expired",
                "iLink rejected the session; run the login command again",
                to_user_id=user_id,
                chunks_sent=len(message_ids),
                chunks_total=len(chunks),
                message_ids=message_ids,
            )
        except IlinkError as exc:
            return SendResult(
                False,
                EXIT_SEND_FAILED,
                "send_failed",
                str(exc),
                to_user_id=user_id,
                chunks_sent=len(message_ids),
                chunks_total=len(chunks),
                message_ids=message_ids,
            )
        mid = data.get("message_id")
        if mid is not None and str(mid) != "":
            message_ids.append(str(mid))
        logger.info("sent chunk %s/%s to %s", index, len(chunks), user_id)
    return SendResult(
        True,
        EXIT_OK,
        to_user_id=user_id,
        chunks_sent=len(chunks),
        chunks_total=len(chunks),
        message_ids=message_ids,
    )


def _deliver_chunk(client: IlinkClient, user_id: str, text: str, context_token: str | None, sleeper) -> dict:
    client_id = new_client_id()
    data, error = _try_send(client, user_id, text, context_token, client_id)
    if error is not None and error.retriable:
        sleeper(0.2)
        data, error = _try_send(client, user_id, text, context_token, client_id)
    if error is not None:
        raise error
    assert data is not None
    kind = classify_payload(data)
    if kind == "session_expired":
        raise SessionExpired()
    if kind == "stale_context" and context_token:
        logger.info("context_token was rejected; retrying this chunk without it")
        data, error = _try_send(client, user_id, text, None, new_client_id())
        if error is not None:
            raise error
        assert data is not None
        kind = classify_payload(data)
        if kind == "session_expired":
            raise SessionExpired()
    if kind != "ok":
        errmsg = str(data.get("errmsg") or data.get("message") or kind)
        raise IlinkError("app_error", f"iLink send failed: {get_redactor().redact(errmsg)[:180]}")
    return data


def _try_send(
    client: IlinkClient,
    user_id: str,
    text: str,
    context_token: str | None,
    client_id: str,
) -> tuple[dict | None, IlinkError | None]:
    try:
        return client.send_text(user_id, text, context_token=context_token, client_id=client_id), None
    except IlinkError as exc:
        return None, exc
