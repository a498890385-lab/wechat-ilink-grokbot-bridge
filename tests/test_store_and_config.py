import json
import os
import stat

import pytest

from wechat_ilink_grokbot_bridge.config import (
    DEFAULT_CALLBACK_HOST,
    DEFAULT_ILINK_BASE_URL,
    load_settings,
)
from wechat_ilink_grokbot_bridge.errors import ConfigError
from wechat_ilink_grokbot_bridge.redact import configure_logging
from wechat_ilink_grokbot_bridge.store import StateStore


def test_session_permissions_context_token_and_dedupe_across_restarts(tmp_path):
    store = StateStore(tmp_path / "data")
    saved = store.save_login(
        {
            "bot_token": "bot-token-VERY-SECRET-VALUE-ABCDEF",
            "baseurl": "http://127.0.0.1:9",
            "ilink_bot_id": "bot-1",
            "ilink_user_id": "owner",
        }
    )
    assert saved["bot_token"].startswith("bot-token-")
    assert stat.S_IMODE(store.data_dir.stat().st_mode) == 0o700
    assert stat.S_IMODE(store.session_path.stat().st_mode) == 0o600

    other = StateStore(tmp_path / "other")
    other.ensure()
    other.session_path.write_text(store.session_path.read_text(encoding="utf-8"), encoding="utf-8")
    os.chmod(other.session_path, 0o644)
    loaded = other.load_session()
    assert loaded["ilink_bot_id"] == "bot-1"
    assert stat.S_IMODE(other.session_path.stat().st_mode) == 0o600

    store.remember_context_token("wxid_user", "ctx-SECRET-VALUE-SHOULD-NOT-LEAK")
    assert stat.S_IMODE(store.contacts_path.stat().st_mode) == 0o600
    restarted = StateStore(store.data_dir)
    assert restarted.context_token_for("wxid_user") == "ctx-SECRET-VALUE-SHOULD-NOT-LEAK"

    messages = [
        {"message_id": 7, "message_type": 1},
        {"message_id": "7", "message_type": 1},
        {"message_id": 8, "message_type": 1},
    ]
    first = store.select_unseen(messages)
    assert [item["message_id"] for item in first] == [7, 8]
    store.mark_seen(["7", "8"])
    again = StateStore(store.data_dir)
    assert again.select_unseen(messages) == []
    assert again.load_seen() == ["7", "8"]


def test_corrupt_session_is_quarantined_without_leaking_into_logs(tmp_path, capsys):
    configure_logging("INFO")
    store = StateStore(tmp_path / "data")
    store.ensure()
    secret = "bot-token-CORRUPT-FILE-SECRET-VALUE"
    store.session_path.write_text('{"bot_token": "%s", ' % secret, encoding="utf-8")
    os.chmod(store.session_path, 0o600)
    assert store.load_session() == {}
    quarantined = list(store.data_dir.glob("session.json.corrupt-*"))
    assert len(quarantined) == 1
    captured = capsys.readouterr()
    assert secret not in captured.err
    assert secret not in captured.out


def test_symlink_state_file_is_refused(tmp_path):
    store = StateStore(tmp_path / "data")
    store.ensure()
    target = tmp_path / "outside.json"
    target.write_text("{}", encoding="utf-8")
    store.session_path.symlink_to(target)
    with pytest.raises(Exception, match="symlink"):
        store.load_session()


def test_config_secrets_callback_defaults_and_rejected_urls(tmp_path, capsys):
    configure_logging("WARNING")
    secret_file = tmp_path / "webhook.token"
    secret_file.write_text("webhook-token-from-file-0123456789\n", encoding="utf-8")
    os.chmod(secret_file, 0o644)
    settings = load_settings(
        environ={
            "GROK_WEBHOOK_TOKEN_FILE": str(secret_file),
            "GROK_WEBHOOK_URL": "https://bot.example/routine",
        },
        require_webhook=True,
    )
    assert settings.webhook_token == "webhook-token-from-file-0123456789"
    assert settings.callback_host == DEFAULT_CALLBACK_HOST
    assert settings.ilink_base_url == DEFAULT_ILINK_BASE_URL
    warning = capsys.readouterr().err
    assert "webhook-token-from-file" not in warning
    assert "GROK_WEBHOOK_TOKEN_FILE" in warning

    with pytest.raises(ConfigError, match="disagree"):
        load_settings(
            environ={
                "GROK_WEBHOOK_TOKEN": "webhook-token-from-env-0123456789",
                "GROK_WEBHOOK_TOKEN_FILE": str(secret_file),
            }
        )
    with pytest.raises(ConfigError, match="credentials"):
        load_settings(
            callback_enabled=True,
            environ={
                "BRIDGE_CALLBACK_TOKEN": "ab12cd34ef56ab12cd34ef56ab12cd34",
                "BRIDGE_CALLBACK_PUBLIC_URL": "https://user:secret@example.com/send",
            },
        )
    with pytest.raises(ConfigError, match="query"):
        load_settings(webhook_url="https://bot.example/hook?token=abc123456789")
    with pytest.raises(ConfigError, match="32 characters"):
        load_settings(
            callback_enabled=True,
            environ={"BRIDGE_CALLBACK_TOKEN": "too-short"},
        )
    with pytest.raises(ConfigError, match="too weak"):
        load_settings(
            callback_enabled=True,
            environ={"BRIDGE_CALLBACK_TOKEN": "passwordpasswordpasswordpassword"},
        )

    allow = tmp_path / "allow.json"
    allow.write_text(json.dumps(["wxid_a", "wxid_b"]), encoding="utf-8")
    configured = load_settings(allowlist_file=str(allow), environ={})
    assert configured.allowlist == {"wxid_a", "wxid_b"}
