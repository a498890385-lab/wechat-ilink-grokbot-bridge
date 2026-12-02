"""Redact bearer tokens and registered secrets before they reach logs or errors."""

from __future__ import annotations

import logging
import re
import threading

MIN_SECRET_LEN = 12

_BEARER_RE = re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]{8,}")


class Redactor:
    """Replace known secrets and Authorization bearer values with ``***``."""

    def __init__(self) -> None:
        self._secrets: set[str] = set()
        self._lock = threading.Lock()

    def add(self, secret: str | None) -> None:
        if not isinstance(secret, str):
            return
        value = secret.strip()
        if len(value) < MIN_SECRET_LEN:
            return
        with self._lock:
            self._secrets.add(value)

    def redact(self, text: str | None) -> str:
        if not text:
            return "" if text is None else text
        with self._lock:
            secrets = sorted(self._secrets, key=len, reverse=True)
        out = text
        for secret in secrets:
            if secret and secret in out:
                out = out.replace(secret, "***")
        return _BEARER_RE.sub("Bearer ***", out)


_redactor = Redactor()


def get_redactor() -> Redactor:
    return _redactor


def reset_redactor() -> Redactor:
    global _redactor
    _redactor = Redactor()
    return _redactor


class RedactFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        return get_redactor().redact(super().format(record))


def configure_logging(level: str = "INFO") -> logging.Logger:
    logger = logging.getLogger("wechat_ilink_grokbot_bridge")
    logger.handlers.clear()
    logger.setLevel(getattr(logging, level.upper(), logging.INFO))
    logger.propagate = False
    handler = logging.StreamHandler()
    handler.setFormatter(RedactFormatter("%(asctime)s %(levelname)s %(message)s"))
    logger.addHandler(handler)
    return logger


def get_logger() -> logging.Logger:
    return logging.getLogger("wechat_ilink_grokbot_bridge")
