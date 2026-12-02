"""POST an inbound WeChat message to a Grok Bot webhook routine.

A 2xx response only means the routine run was queued. It is not the reply.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import socket
import time
import urllib.error
import urllib.request

from .redact import get_logger, get_redactor

logger = get_logger()

_RETRY_STATUSES = {408, 429, 500, 502, 503, 504}


class WebhookResult:
    def __init__(self, ok: bool, error: str | None = None, attempts: int = 0, status: int | None = None) -> None:
        self.ok = ok
        self.error = error
        self.attempts = attempts
        self.status = status


class WebhookClient:
    def __init__(
        self,
        url: str,
        token: str,
        *,
        hmac_secret: str | None = None,
        attempts: int = 3,
        timeout: float = 20.0,
        sleeper=time.sleep,
    ) -> None:
        self.url = url
        self.token = token
        self.hmac_secret = hmac_secret
        self.attempts = max(1, attempts)
        self.timeout = timeout
        self.sleeper = sleeper
        redactor = get_redactor()
        redactor.add(token)
        redactor.add(hmac_secret)

    def deliver(self, payload: dict) -> WebhookResult:
        body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        headers = {
            "Content-Type": "application/json; charset=utf-8",
            "Authorization": f"Bearer {self.token}",
            "User-Agent": "wechat-ilink-grokbot-bridge/0.1.0",
            "Accept": "application/json",
        }
        if self.hmac_secret:
            digest = hmac.new(self.hmac_secret.encode("utf-8"), body, hashlib.sha256).hexdigest()
            headers["X-Webhook-Signature"] = f"sha256={digest}"

        last_error = "webhook failed"
        last_status = None
        for attempt in range(1, self.attempts + 1):
            request = urllib.request.Request(self.url, data=body, headers=headers, method="POST")
            try:
                with urllib.request.urlopen(request, timeout=self.timeout) as response:
                    status = getattr(response, "status", 200)
                    response.read()
            except urllib.error.HTTPError as exc:
                status = exc.code
                last_status = status
                try:
                    detail = exc.read().decode("utf-8", errors="replace")[:180]
                except Exception:
                    detail = ""
                last_error = get_redactor().redact(f"webhook HTTP {status} {detail}").strip()
                if status not in _RETRY_STATUSES or attempt == self.attempts:
                    logger.error("webhook rejected the message: %s", last_error)
                    return WebhookResult(False, last_error, attempt, status)
            except urllib.error.URLError as exc:
                reason = exc.reason
                kind = type(reason).__name__
                timed_out = isinstance(reason, socket.timeout) or "timed out" in str(reason).lower()
                last_error = "webhook timed out" if timed_out else f"webhook network error ({kind})"
                last_status = None
                if attempt == self.attempts:
                    logger.error("%s", last_error)
                    return WebhookResult(False, last_error, attempt, None)
            except (TimeoutError, socket.timeout):
                last_error = "webhook timed out"
                if attempt == self.attempts:
                    logger.error("%s", last_error)
                    return WebhookResult(False, last_error, attempt, None)
            else:
                if 200 <= status < 300:
                    logger.info("webhook accepted message on attempt %s (queued, not a reply)", attempt)
                    return WebhookResult(True, None, attempt, status)
                last_error = f"webhook HTTP {status}"
                last_status = status
                if status not in _RETRY_STATUSES or attempt == self.attempts:
                    logger.error("%s", last_error)
                    return WebhookResult(False, last_error, attempt, status)
            delay = _retry_delay(attempt)
            logger.info("retrying webhook in %.1fs (attempt %s)", delay, attempt)
            self.sleeper(delay)
        return WebhookResult(False, last_error, self.attempts, last_status)


def _retry_delay(attempt: int) -> float:
    return float(min(2 ** (attempt - 1), 30))
