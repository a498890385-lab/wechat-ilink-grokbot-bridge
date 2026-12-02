"""Runtime settings. Secrets come from the environment or a mode-0600 file, never from argv."""

from __future__ import annotations

import os
import stat
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlparse

from .errors import ConfigError
from .redact import get_logger, get_redactor

DEFAULT_ILINK_BASE_URL = "https://ilinkai.weixin.qq.com"
DEFAULT_CALLBACK_HOST = "127.0.0.1"
DEFAULT_CALLBACK_PORT = 8787
DEFAULT_CHUNK_BYTES = 1800
DEFAULT_DATA_DIR = Path("data")

_WEAK_TOKENS = {
    "password",
    "changeme",
    "secret",
    "token",
    "letmein",
    "bridgecallback",
    "wechat",
    "1234567890",
}


@dataclass
class Settings:
    data_dir: Path
    ilink_base_url: str
    webhook_url: str | None
    webhook_token: str | None
    webhook_hmac_secret: str | None
    callback_enabled: bool
    callback_host: str
    callback_port: int
    callback_token: str | None
    callback_public_url: str | None
    allowlist: set[str] | None
    chunk_bytes: int
    echo: bool
    long_poll_timeout: float
    api_timeout: float
    webhook_attempts: int
    log_level: str


def _mapping_get(env: dict, key: str) -> str | None:
    value = env.get(key)
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def read_secret(env: dict, name: str, file_name: str) -> str | None:
    """Load a secret from ``name`` or the file named by ``file_name``.

    A file wins when both are set to the same value. Disagreement is an error.
    The secret itself is registered for redaction and is never logged.
    """
    direct = _mapping_get(env, name)
    file_path = _mapping_get(env, file_name)
    file_value = None
    if file_path:
        path = Path(file_path).expanduser()
        if path.is_symlink():
            raise ConfigError(f"{file_name} must not be a symlink")
        if not path.is_file():
            raise ConfigError(f"{file_name} does not point to a readable file")
        mode = stat.S_IMODE(path.stat().st_mode)
        if mode & 0o077:
            get_logger().warning(
                "%s is readable by group or others; chmod 600 is recommended",
                file_name,
            )
        try:
            file_value = path.read_text(encoding="utf-8").strip()
        except OSError as exc:
            raise ConfigError(f"{file_name} could not be read ({type(exc).__name__})") from None
        if not file_value:
            raise ConfigError(f"{file_name} is empty")
    if direct and file_value and direct != file_value:
        raise ConfigError(f"{name} and {file_name} disagree")
    value = file_value or direct
    if value:
        get_redactor().add(value)
    return value or None


def assert_strong_bearer(token: str, name: str) -> None:
    """Reject short or low-diversity callback tokens. Do not echo the token."""
    if len(token) < 32:
        raise ConfigError(
            f"{name} must be at least 32 characters "
            "(generate one with: openssl rand -hex 32)"
        )
    lowered = token.lower()
    if lowered in _WEAK_TOKENS or len(set(token)) < 8:
        raise ConfigError(
            f"{name} is too weak; generate one with: openssl rand -hex 32"
        )
    for size in range(1, 9):
        unit = token[:size]
        if unit and unit * (len(token) // size) == token and len(set(unit)) < 6:
            raise ConfigError(
                f"{name} is too weak; generate one with: openssl rand -hex 32"
            )


def _validate_http_url(url: str, name: str, *, allow_credentials: bool = False) -> str:
    parsed = urlparse(url)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ConfigError(f"{name} must be an absolute http(s) URL")
    if not allow_credentials and (parsed.username or parsed.password):
        raise ConfigError(f"{name} must not embed credentials")
    query = (parsed.query or "").lower()
    if any(part.startswith("token=") or part.startswith("secret=") or "key=" in part for part in query.split("&")):
        raise ConfigError(f"{name} must not carry a token in the query string")
    return url


def _parse_allowlist(env: dict, cli_value: str | None, file_path: str | None) -> set[str] | None:
    values: list[str] = []
    if cli_value:
        values.extend(cli_value.split(","))
    raw = _mapping_get(env, "BRIDGE_ALLOWLIST")
    if raw:
        values.extend(raw.split(","))
    path_text = file_path or _mapping_get(env, "BRIDGE_ALLOWLIST_FILE")
    if path_text:
        path = Path(path_text).expanduser()
        if not path.is_file():
            raise ConfigError("allowlist file does not exist")
        text = path.read_text(encoding="utf-8")
        stripped = text.strip()
        if stripped.startswith("["):
            import json

            try:
                loaded = json.loads(stripped)
            except json.JSONDecodeError as exc:
                raise ConfigError("allowlist file is not valid JSON") from exc
            if not isinstance(loaded, list) or not all(isinstance(item, str) for item in loaded):
                raise ConfigError("allowlist JSON must be a list of strings")
            values.extend(loaded)
        else:
            values.extend(stripped.splitlines())
    cleaned = {item.strip() for item in values if item.strip()}
    if not cleaned and not (cli_value or raw or path_text):
        return None
    return cleaned


def _positive_int(value: str | None, default: int, name: str) -> int:
    if value is None:
        return default
    try:
        number = int(value)
    except ValueError as exc:
        raise ConfigError(f"{name} must be an integer") from exc
    if number <= 0:
        raise ConfigError(f"{name} must be positive")
    return number


def _positive_float(value: str | None, default: float, name: str) -> float:
    if value is None:
        return default
    try:
        number = float(value)
    except ValueError as exc:
        raise ConfigError(f"{name} must be a number") from exc
    if number <= 0:
        raise ConfigError(f"{name} must be positive")
    return number


def load_settings(
    *,
    data_dir: str | None = None,
    echo: bool = False,
    callback_enabled: bool = False,
    webhook_url: str | None = None,
    allow_from: str | None = None,
    allowlist_file: str | None = None,
    callback_host: str | None = None,
    callback_port: int | None = None,
    chunk_bytes: int | None = None,
    ilink_base_url: str | None = None,
    long_poll_timeout: float | None = None,
    api_timeout: float | None = None,
    log_level: str | None = None,
    environ: dict | None = None,
    require_webhook: bool = False,
    require_callback_token: bool = False,
) -> Settings:
    env = os.environ if environ is None else environ
    directory = Path(data_dir or _mapping_get(env, "BRIDGE_DATA_DIR") or DEFAULT_DATA_DIR).expanduser()
    base = ilink_base_url or _mapping_get(env, "ILINK_BASE_URL") or DEFAULT_ILINK_BASE_URL
    base = base.rstrip("/")
    parsed_base = urlparse(base)
    if parsed_base.scheme not in {"http", "https"} or not parsed_base.netloc:
        raise ConfigError("ILINK_BASE_URL must be an absolute http(s) URL")

    url = webhook_url or _mapping_get(env, "GROK_WEBHOOK_URL")
    if url:
        url = _validate_http_url(url, "GROK_WEBHOOK_URL")
    token = read_secret(env, "GROK_WEBHOOK_TOKEN", "GROK_WEBHOOK_TOKEN_FILE")
    hmac_secret = read_secret(env, "GROK_WEBHOOK_HMAC_SECRET", "GROK_WEBHOOK_HMAC_SECRET_FILE")
    callback_token = read_secret(env, "BRIDGE_CALLBACK_TOKEN", "BRIDGE_CALLBACK_TOKEN_FILE")

    host = callback_host or _mapping_get(env, "BRIDGE_CALLBACK_HOST") or DEFAULT_CALLBACK_HOST
    if callback_port is None:
        port = _positive_int(_mapping_get(env, "BRIDGE_CALLBACK_PORT"), DEFAULT_CALLBACK_PORT, "BRIDGE_CALLBACK_PORT")
    else:
        if callback_port < 0 or callback_port > 65535:
            raise ConfigError("callback port is out of range")
        port = callback_port

    public = _mapping_get(env, "BRIDGE_CALLBACK_PUBLIC_URL")
    if public:
        public = _validate_http_url(public, "BRIDGE_CALLBACK_PUBLIC_URL")
        if not public.rstrip("/").endswith("/send"):
            public = public.rstrip("/") + "/send"
    elif callback_enabled:
        public = f"http://{host}:{port}/send"
        if urlparse(public).hostname in {"0.0.0.0", "::", "::0"}:
            get_logger().warning(
                "callback public URL would be %s; set BRIDGE_CALLBACK_PUBLIC_URL to an address Grok Bot can reach",
                public,
            )

    if chunk_bytes is None:
        chunk = _positive_int(
            _mapping_get(env, "BRIDGE_CHUNK_BYTES"),
            DEFAULT_CHUNK_BYTES,
            "BRIDGE_CHUNK_BYTES",
        )
    else:
        if chunk_bytes <= 0:
            raise ConfigError("chunk size must be positive")
        chunk = chunk_bytes

    allowlist = _parse_allowlist(env, allow_from, allowlist_file)
    level = (log_level or _mapping_get(env, "BRIDGE_LOG_LEVEL") or "INFO").upper()
    attempts = _positive_int(_mapping_get(env, "GROK_WEBHOOK_ATTEMPTS"), 3, "GROK_WEBHOOK_ATTEMPTS")
    if long_poll_timeout is None:
        long_poll = _positive_float(
            _mapping_get(env, "ILINK_LONG_POLL_TIMEOUT"), 45.0, "ILINK_LONG_POLL_TIMEOUT"
        )
    elif long_poll_timeout <= 0:
        raise ConfigError("long poll timeout must be positive")
    else:
        long_poll = long_poll_timeout
    if api_timeout is None:
        api_wait = _positive_float(_mapping_get(env, "ILINK_API_TIMEOUT"), 20.0, "ILINK_API_TIMEOUT")
    elif api_timeout <= 0:
        raise ConfigError("API timeout must be positive")
    else:
        api_wait = api_timeout

    if require_webhook and not echo:
        if not url:
            raise ConfigError("GROK_WEBHOOK_URL is required unless --echo is set")
        if not token:
            raise ConfigError(
                "GROK_WEBHOOK_TOKEN or GROK_WEBHOOK_TOKEN_FILE is required unless --echo is set"
            )
    if require_callback_token or callback_enabled:
        if not callback_token:
            raise ConfigError(
                "BRIDGE_CALLBACK_TOKEN or BRIDGE_CALLBACK_TOKEN_FILE is required when the callback is enabled"
            )
        assert_strong_bearer(callback_token, "BRIDGE_CALLBACK_TOKEN")

    return Settings(
        data_dir=directory,
        ilink_base_url=base,
        webhook_url=url,
        webhook_token=token,
        webhook_hmac_secret=hmac_secret,
        callback_enabled=callback_enabled,
        callback_host=host,
        callback_port=port,
        callback_token=callback_token,
        callback_public_url=public if callback_enabled else public,
        allowlist=allowlist,
        chunk_bytes=chunk,
        echo=echo,
        long_poll_timeout=long_poll,
        api_timeout=api_wait,
        webhook_attempts=attempts,
        log_level=level,
    )
