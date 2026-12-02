"""Minimal iLink / ClawBot HTTP client.

The wire shape follows the public WeChat iLink bot protocol: QR login,
``getupdates`` long-poll, and ``sendmessage``. Message ids are uint64 and are
quoted before ``json.loads`` so they survive past the 53-bit JSON number limit.
"""

from __future__ import annotations

import base64
import json
import secrets
import socket
import urllib.error
import urllib.request
from typing import Any

from .errors import IlinkError
from .redact import get_redactor

# The first three numeric segments must be an iLink channel version the
# backend recognizes. Our own version stays in the suffix and in bot_agent.
CHANNEL_VERSION = "3.0.1/grokbot-bridge-0.1.0"
BOT_AGENT = "GrokBotBridge/0.1.0"
ILINK_APP_ID = "bot"
ILINK_APP_CLIENT_VERSION = str(((3 & 0xFF) << 16) | ((0 & 0xFF) << 8) | (1 & 0xFF))

_ID_KEYS = {"message_id", "msg_id", "svr_id"}


def encode_client_version(major: int, minor: int, patch: int) -> str:
    return str(((major & 0xFF) << 16) | ((minor & 0xFF) << 8) | (patch & 0xFF))


def base_info() -> dict[str, str]:
    return {"channel_version": CHANNEL_VERSION, "bot_agent": BOT_AGENT}


def new_client_id() -> str:
    return "grokbridge-" + secrets.token_hex(8)


def quote_id_numbers(raw: str) -> str:
    """Quote uint64 id fields so ``json.loads`` cannot round them."""
    out: list[str] = []
    index = 0
    length = len(raw)
    while index < length:
        if raw[index] != '"':
            out.append(raw[index])
            index += 1
            continue
        cursor = index + 1
        escaped = False
        while cursor < length:
            char = raw[cursor]
            cursor += 1
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                break
        token = raw[index:cursor]
        out.append(token)
        index = cursor
        look = index
        while look < length and raw[look].isspace():
            look += 1
        if look >= length or raw[look] != ":":
            continue
        try:
            key = json.loads(token)
        except json.JSONDecodeError:
            continue
        if key not in _ID_KEYS:
            continue
        out.append(raw[index : look + 1])
        look += 1
        while look < length and raw[look].isspace():
            out.append(raw[look])
            look += 1
        number_start = look
        if look < length and raw[look] == "-":
            look += 1
        digits = look
        while look < length and raw[look].isdigit():
            look += 1
        if look > digits:
            out.append('"')
            out.append(raw[number_start:look])
            out.append('"')
            index = look
        else:
            index = number_start
    return "".join(out)


def parse_ilink_json(raw: str) -> Any:
    if not raw or not raw.strip():
        return {}
    try:
        return json.loads(quote_id_numbers(raw))
    except json.JSONDecodeError as exc:
        raise IlinkError("bad_json", f"iLink returned invalid JSON ({type(exc).__name__})") from None


def classify_payload(data: dict) -> str:
    """Return ok, session_expired, stale_context, or app_error."""
    if not isinstance(data, dict):
        return "app_error"
    codes: list[int] = []
    for key in ("ret", "errcode", "code"):
        if key not in data or data[key] is None or data[key] == "":
            continue
        try:
            codes.append(int(data[key]))
        except (TypeError, ValueError):
            return "app_error"
    if any(code == -14 for code in codes):
        return "session_expired"
    errmsg = str(data.get("errmsg") or "")
    if any(code == -2 for code in codes) or "prepare failed" in errmsg.lower():
        return "stale_context"
    if any(code != 0 for code in codes):
        return "app_error"
    return "ok"


class _RejectRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise IlinkError("redirect", f"unexpected HTTP redirect {code}")


def _wechat_uin() -> str:
    number = secrets.randbelow(2**32)
    return base64.b64encode(str(number).encode("ascii")).decode("ascii")


class IlinkClient:
    def __init__(
        self,
        base_url: str,
        *,
        token: str | None = None,
        api_timeout: float = 20.0,
        long_poll_timeout: float = 45.0,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.token = token.strip() if isinstance(token, str) and token.strip() else None
        if self.token:
            get_redactor().add(self.token)
        self.api_timeout = api_timeout
        self.long_poll_timeout = long_poll_timeout
        self._opener = urllib.request.build_opener(_RejectRedirect)

    def _headers(self, *, auth: bool, json_body: bool) -> dict[str, str]:
        headers = {
            "iLink-App-Id": ILINK_APP_ID,
            "iLink-App-ClientVersion": ILINK_APP_CLIENT_VERSION,
            "User-Agent": BOT_AGENT,
            "Accept": "application/json",
        }
        if json_body:
            headers["Content-Type"] = "application/json"
            headers["AuthorizationType"] = "ilink_bot_token"
            headers["X-WECHAT-UIN"] = _wechat_uin()
        if auth and self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        return headers

    def _request(
        self,
        method: str,
        path: str,
        body: dict | None = None,
        *,
        timeout: float,
        auth: bool,
    ) -> Any:
        url = f"{self.base_url}/{path.lstrip('/')}"
        payload = None
        if body is not None:
            payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
        request = urllib.request.Request(
            url,
            data=payload,
            headers=self._headers(auth=auth, json_body=body is not None or method != "GET"),
            method=method,
        )
        try:
            with self._opener.open(request, timeout=timeout) as response:
                status = getattr(response, "status", 200)
                raw_bytes = response.read()
        except IlinkError:
            raise
        except urllib.error.HTTPError as exc:
            raw_bytes = exc.read()
            status = exc.code
        except urllib.error.URLError as exc:
            reason = exc.reason
            if isinstance(reason, socket.timeout) or "timed out" in str(reason).lower():
                raise IlinkError("timeout", "iLink request timed out") from None
            raise IlinkError("network", f"iLink network error ({type(reason).__name__})") from None
        except socket.timeout:
            raise IlinkError("timeout", "iLink request timed out") from None
        except TimeoutError:
            raise IlinkError("timeout", "iLink request timed out") from None

        text = raw_bytes.decode("utf-8", errors="replace")
        if status < 200 or status >= 300:
            snippet = get_redactor().redact(text)[:180]
            raise IlinkError(
                "http_error",
                f"iLink HTTP {status}: {snippet}",
                status=status,
            )
        return parse_ilink_json(text)

    def fetch_qrcode(self, local_tokens: list[str] | None = None) -> dict:
        body = {"local_token_list": list(local_tokens or [])}
        data = self._request(
            "POST",
            "ilink/bot/get_bot_qrcode?bot_type=3",
            body,
            timeout=self.api_timeout,
            auth=False,
        )
        if not isinstance(data, dict) or not data.get("qrcode"):
            raise IlinkError("app_error", "iLink did not return a qrcode")
        return data

    def qrcode_status(self, qrcode: str, verify_code: str | None = None, *, timeout: float | None = None) -> dict:
        from urllib.parse import urlencode

        query = {"qrcode": qrcode}
        if verify_code:
            query["verify_code"] = verify_code
        path = "ilink/bot/get_qrcode_status?" + urlencode(query)
        data = self._request(
            "GET",
            path,
            None,
            timeout=timeout if timeout is not None else min(self.long_poll_timeout, 40.0),
            auth=False,
        )
        if not isinstance(data, dict):
            raise IlinkError("bad_json", "qrcode status payload is not an object")
        return data

    def get_updates(self, cursor: str) -> dict:
        body = {"get_updates_buf": cursor, "base_info": base_info()}
        try:
            data = self._request(
                "POST",
                "ilink/bot/getupdates",
                body,
                timeout=self.long_poll_timeout,
                auth=True,
            )
        except IlinkError as exc:
            if exc.code == "timeout":
                return {"ret": 0, "msgs": [], "get_updates_buf": cursor}
            raise
        if not isinstance(data, dict):
            raise IlinkError("bad_json", "getupdates payload is not an object")
        return data

    def send_text(
        self,
        to_user_id: str,
        text: str,
        *,
        context_token: str | None = None,
        client_id: str | None = None,
    ) -> dict:
        message: dict[str, Any] = {
            "from_user_id": "",
            "to_user_id": to_user_id,
            "client_id": client_id or new_client_id(),
            "message_type": 2,
            "message_state": 2,
            "item_list": [{"type": 1, "text_item": {"text": text}}],
        }
        if context_token:
            message["context_token"] = context_token
        data = self._request(
            "POST",
            "ilink/bot/sendmessage",
            {"msg": message, "base_info": base_info()},
            timeout=self.api_timeout,
            auth=True,
        )
        if not isinstance(data, dict):
            raise IlinkError("bad_json", "sendmessage payload is not an object")
        return data

    def notify_start(self) -> None:
        self._request(
            "POST",
            "ilink/bot/msg/notifystart",
            {"base_info": base_info()},
            timeout=min(self.api_timeout, 10.0),
            auth=True,
        )

    def notify_stop(self) -> None:
        self._request(
            "POST",
            "ilink/bot/msg/notifystop",
            {"base_info": base_info()},
            timeout=min(self.api_timeout, 10.0),
            auth=True,
        )
