import pytest

from wechat_ilink_grokbot_bridge import redact

_ENV_KEYS = (
    "GROK_WEBHOOK_TOKEN",
    "GROK_WEBHOOK_TOKEN_FILE",
    "GROK_WEBHOOK_HMAC_SECRET",
    "GROK_WEBHOOK_HMAC_SECRET_FILE",
    "GROK_WEBHOOK_URL",
    "GROK_WEBHOOK_ATTEMPTS",
    "BRIDGE_CALLBACK_TOKEN",
    "BRIDGE_CALLBACK_TOKEN_FILE",
    "BRIDGE_CALLBACK_PUBLIC_URL",
    "BRIDGE_CALLBACK_HOST",
    "BRIDGE_CALLBACK_PORT",
    "BRIDGE_DATA_DIR",
    "BRIDGE_ALLOWLIST",
    "BRIDGE_ALLOWLIST_FILE",
    "BRIDGE_CHUNK_BYTES",
    "BRIDGE_LOG_LEVEL",
    "ILINK_BASE_URL",
    "ILINK_LONG_POLL_TIMEOUT",
    "ILINK_API_TIMEOUT",
)


@pytest.fixture(autouse=True)
def isolated_environment(monkeypatch):
    for key in _ENV_KEYS:
        monkeypatch.delenv(key, raising=False)
    redact.reset_redactor()
    yield
    redact.reset_redactor()
