import hashlib
import hmac
import json
import os
import stat
import threading
import urllib.error
import urllib.request

import pytest

from wechat_ilink_grokbot_bridge.callback_server import build_callback_server
from wechat_ilink_grokbot_bridge.cli import main
from wechat_ilink_grokbot_bridge.config import Settings, load_settings
from wechat_ilink_grokbot_bridge.daemon import BridgeDaemon, held_daemon_lock
from wechat_ilink_grokbot_bridge.errors import ConfigError
from wechat_ilink_grokbot_bridge.ilink_client import IlinkClient
from wechat_ilink_grokbot_bridge.login import run_login
from wechat_ilink_grokbot_bridge.redact import configure_logging, get_redactor
from wechat_ilink_grokbot_bridge.store import StateStore
from wechat_ilink_grokbot_bridge.webhook import WebhookClient

from tests.mock_http import MockServer, QueueRouter, json_body

BOT_TOKEN = "bot-token-VERY-SECRET-VALUE-ABCDEF"
WEBHOOK_TOKEN = "whsec-TEST-WEBHOOK-9f3a2c7b6e1d4a80"
CALLBACK_TOKEN = "ab12cd34ef56ab12cd34ef56ab12cd34"
CONTEXT = "ctx-SECRET-VALUE-SHOULD-NOT-LEAK"
PNG = (
    b"iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
)


def _user_message(text="你好", message_id=1001, sender="wxid_user", context=CONTEXT):
    return {
        "message_type": 1,
        "from_user_id": sender,
        "to_user_id": "bot-1",
        "message_id": message_id,
        "create_time_ms": 1_700_000_000_000,
        "context_token": context,
        "item_list": [{"type": 1, "text_item": {"text": text}}],
    }


def _settings(tmp_path, ilink_url, webhook_url=None, **overrides) -> Settings:
    values = dict(
        data_dir=tmp_path / "data",
        ilink_base_url=ilink_url,
        webhook_url=webhook_url,
        webhook_token=WEBHOOK_TOKEN if webhook_url else None,
        webhook_hmac_secret=None,
        callback_enabled=False,
        callback_host="127.0.0.1",
        callback_port=8787,
        callback_token=None,
        callback_public_url=None,
        allowlist=None,
        chunk_bytes=1800,
        echo=False,
        long_poll_timeout=2.0,
        api_timeout=2.0,
        webhook_attempts=3,
        log_level="INFO",
    )
    values.update(overrides)
    return Settings(**values)


def _login_store(tmp_path, base_url, token=BOT_TOKEN) -> StateStore:
    store = StateStore(tmp_path / "data")
    store.save_login(
        {
            "bot_token": token,
            "baseurl": base_url,
            "ilink_bot_id": "bot-1",
            "ilink_user_id": "owner",
        }
    )
    return store


@pytest.fixture
def servers():
    started = []

    def start(router=None):
        server = MockServer(router or QueueRouter())
        started.append(server)
        return server

    yield start
    for server in started:
        server.stop()


def test_login_saves_session_without_printing_the_token(tmp_path, servers, capsys):
    configure_logging("INFO")
    router = QueueRouter()
    router.push(
        "/ilink/bot/get_bot_qrcode",
        200,
        {"qrcode": "qr-1", "qrcode_img_content": "data:image/png;base64," + PNG.decode()},
    )
    router.push(
        "/ilink/bot/get_qrcode_status",
        200,
        {
            "status": "confirmed",
            "bot_token": BOT_TOKEN,
            "ilink_bot_id": "bot-1",
            "ilink_user_id": "owner-9",
            "baseurl": "https://ilink.example",
        },
    )
    ilink = servers(router)
    store = StateStore(tmp_path / "data")
    client = IlinkClient(ilink.base_url, api_timeout=2, long_poll_timeout=2)
    code = run_login(store, client, timeout=5, status_interval=0)
    assert code == 0
    session = json.loads(store.session_path.read_text(encoding="utf-8"))
    assert session["bot_token"] == BOT_TOKEN
    assert session["baseurl"] == "https://ilink.example"
    assert session["ilink_user_id"] == "owner-9"
    assert stat.S_IMODE(store.session_path.stat().st_mode) == 0o600
    assert store.qr_path.with_name("qrcode.png").is_file()
    captured = capsys.readouterr()
    assert "LOGIN_OK" in captured.out
    assert "QR_CODE:qr-1" in captured.out
    assert BOT_TOKEN not in captured.out
    assert BOT_TOKEN not in captured.err
    qr_request = ilink.snapshot()[0]
    assert qr_request["method"] == "POST"
    assert "bot_type=3" in qr_request["path"]
    assert "authorization" not in qr_request["headers"]
    status_request = ilink.snapshot()[1]
    assert status_request["method"] == "GET"
    assert "authorization" not in status_request["headers"]
    assert "authorizationtype" not in status_request["headers"]


def test_login_refreshes_expired_qr_and_submits_verify_code_on_the_next_poll(tmp_path, servers):
    router = QueueRouter()
    router.push("/ilink/bot/get_bot_qrcode", 200, {"qrcode": "qr-old"})
    router.push("/ilink/bot/get_bot_qrcode", 200, {"qrcode": "qr-new"})
    router.push("/ilink/bot/get_qrcode_status", 200, {"status": "expired"})
    router.push(
        "/ilink/bot/get_qrcode_status",
        200,
        {"status": "confirmed", "bot_token": BOT_TOKEN, "ilink_bot_id": "bot-1"},
    )
    ilink = servers(router)
    store = StateStore(tmp_path / "data")
    code = run_login(
        store,
        IlinkClient(ilink.base_url, api_timeout=2, long_poll_timeout=2),
        timeout=5,
        status_interval=0,
    )
    assert code == 0
    assert sum(1 for path in ilink.paths() if path.endswith("get_bot_qrcode")) == 2

    router2 = QueueRouter()
    router2.push("/ilink/bot/get_bot_qrcode", 200, {"qrcode": "qr-pin"})
    router2.push("/ilink/bot/get_qrcode_status", 200, {"status": "need_verifycode"})
    router2.push(
        "/ilink/bot/get_qrcode_status",
        200,
        {"status": "confirmed", "bot_token": BOT_TOKEN, "ilink_bot_id": "bot-2"},
    )
    ilink2 = servers(router2)
    code = run_login(
        StateStore(tmp_path / "pin"),
        IlinkClient(ilink2.base_url, api_timeout=2, long_poll_timeout=2),
        timeout=5,
        status_interval=0,
        verify_code="2468",
    )
    assert code == 0
    status_hits = [item["path"] for item in ilink2.snapshot() if "get_qrcode_status" in item["path"]]
    assert "verify_code" not in status_hits[0]
    assert "verify_code=2468" in status_hits[1]


def test_daemon_forwards_normalizes_dedupes_and_filters_allowlist(tmp_path, servers):
    ilink_router = QueueRouter()
    message = _user_message("第一条", 1001, "wxid_ok")
    stranger = _user_message("陌生人", 1002, "wxid_no")
    batch = {"ret": 0, "get_updates_buf": "cursor-2", "msgs": [stranger, message, dict(message)]}
    ilink_router.push("/ilink/bot/getupdates", 200, batch)
    ilink_router.push("/ilink/bot/getupdates", 200, batch)
    ilink = servers(ilink_router)
    webhook_router = QueueRouter(default=(200, {"ok": True}))
    webhook = servers(webhook_router)
    store = _login_store(tmp_path, ilink.base_url)
    settings = _settings(
        tmp_path,
        ilink.base_url,
        webhook.base_url + "/hook",
        allowlist={"wxid_ok"},
        webhook_hmac_secret="hmac-secret-0123456789abcdef",
    )
    get_redactor().add(WEBHOOK_TOKEN)
    get_redactor().add(settings.webhook_hmac_secret)
    client = WebhookClient(
        settings.webhook_url,
        WEBHOOK_TOKEN,
        hmac_secret=settings.webhook_hmac_secret,
        attempts=3,
        timeout=2,
        sleeper=lambda _seconds: None,
    )
    daemon = BridgeDaemon(settings, store, webhook=client, sleeper=lambda _seconds: None)
    outcome = daemon.poll_once()
    assert outcome.forwarded == 1
    assert outcome.dropped == 1
    assert outcome.cursor_advanced is True
    assert json.loads(store.session_path.read_text(encoding="utf-8"))["get_updates_buf"] == "cursor-2"
    assert store.context_token_for("wxid_ok") == CONTEXT
    assert "1002" in store.load_seen()
    assert "1001" in store.load_seen()

    delivered = webhook.snapshot()
    assert len(delivered) == 1
    payload = json_body(delivered[0])
    assert payload["sender_id"] == "wxid_ok"
    assert payload["message_id"] == "1001"
    assert payload["text"] == "第一条"
    assert payload["event"] == "wechat.message"
    assert CONTEXT not in delivered[0]["body"].decode()
    assert WEBHOOK_TOKEN not in delivered[0]["body"].decode()
    assert delivered[0]["headers"]["authorization"] == f"Bearer {WEBHOOK_TOKEN}"
    signature = delivered[0]["headers"]["x-webhook-signature"]
    expected = hmac.new(settings.webhook_hmac_secret.encode(), delivered[0]["body"], hashlib.sha256).hexdigest()
    assert signature == f"sha256={expected}"
    updates = [item for item in ilink.snapshot() if item["path"].endswith("getupdates")]
    assert updates[0]["headers"]["authorization"] == f"Bearer {BOT_TOKEN}"
    assert updates[0]["headers"]["authorizationtype"] == "ilink_bot_token"
    assert updates[0]["headers"]["ilink-app-id"] == "bot"
    assert json_body(updates[0])["get_updates_buf"] == ""
    assert json_body(updates[0])["base_info"]["channel_version"].startswith("3.0.1/")

    restarted = BridgeDaemon(
        settings,
        StateStore(store.data_dir),
        webhook=client,
        sleeper=lambda _seconds: None,
    )
    second = restarted.poll_once()
    assert second.forwarded == 0
    assert second.dropped == 0
    assert len(webhook.snapshot()) == 1


def test_webhook_retries_then_succeeds_and_permanent_failure_keeps_the_cursor(tmp_path, servers):
    ilink_router = QueueRouter()
    ilink_router.push(
        "/ilink/bot/getupdates",
        200,
        {"ret": 0, "get_updates_buf": "cursor-9", "msgs": [_user_message("重试", 42)]},
    )
    ilink_router.push(
        "/ilink/bot/getupdates",
        200,
        {"ret": 0, "get_updates_buf": "cursor-9", "msgs": [_user_message("失败", 43)]},
    )
    ilink = servers(ilink_router)
    webhook_router = QueueRouter()
    webhook_router.push("/hook", 503, {"error": "busy"})
    webhook_router.push("/hook", 200, {"ok": True})
    webhook_router.push("/hook", 401, {"error": f"denied {WEBHOOK_TOKEN}"})
    webhook = servers(webhook_router)
    store = _login_store(tmp_path, ilink.base_url)
    delays = []
    client = WebhookClient(
        webhook.base_url + "/hook",
        WEBHOOK_TOKEN,
        attempts=3,
        timeout=2,
        sleeper=delays.append,
    )
    settings = _settings(tmp_path, ilink.base_url, webhook.base_url + "/hook")
    daemon = BridgeDaemon(settings, store, webhook=client, sleeper=lambda _seconds: None)
    outcome = daemon.poll_once()
    assert outcome.forwarded == 1
    assert outcome.cursor_advanced is True
    assert delays == [1.0]
    assert len([item for item in webhook.snapshot() if json_body(item)["message_id"] == "42"]) == 2

    failed = daemon.poll_once()
    assert failed.forwarded == 0
    assert failed.cursor_advanced is False
    assert failed.webhook_error
    assert WEBHOOK_TOKEN not in (failed.webhook_error or "")
    session = json.loads(store.session_path.read_text(encoding="utf-8"))
    assert session["get_updates_buf"] == "cursor-9"
    assert "43" not in store.load_seen()
    auth_failures = [item for item in webhook.snapshot() if json_body(item)["message_id"] == "43"]
    assert len(auth_failures) == 1


def test_echo_mode_does_not_call_the_webhook(tmp_path, servers, capsys):
    ilink_router = QueueRouter()
    ilink_router.push(
        "/ilink/bot/getupdates",
        200,
        {"ret": 0, "get_updates_buf": "c-echo", "msgs": [_user_message("ping", 77)]},
    )
    ilink_router.push("/ilink/bot/sendmessage", 200, {"ret": 0, "message_id": 501})
    ilink = servers(ilink_router)
    webhook = servers(QueueRouter(default=(500, {"error": "should not be called"})))
    store = _login_store(tmp_path, ilink.base_url)
    settings = _settings(tmp_path, ilink.base_url, webhook.base_url, echo=True)
    daemon = BridgeDaemon(settings, store, sleeper=lambda _seconds: None)
    outcome = daemon.poll_once()
    assert outcome.echoed == 1
    assert webhook.snapshot() == []
    sent = [item for item in ilink.snapshot() if item["path"].endswith("sendmessage")]
    assert len(sent) == 1
    body = json_body(sent[0])
    assert body["msg"]["context_token"] == CONTEXT
    assert body["msg"]["item_list"][0]["text_item"]["text"] == "ping"
    echoed = json.loads(capsys.readouterr().out.strip())
    assert echoed["reply_sent"] is True
    assert CONTEXT not in json.dumps(echoed)


def test_poll_backoff_and_long_poll_timeout(tmp_path, servers):
    router = QueueRouter()
    router.push("/ilink/bot/getupdates", 500, {"errmsg": "down"})
    router.push("/ilink/bot/getupdates", 200, {"ret": 0, "msgs": [], "get_updates_buf": ""})
    router.push("/ilink/bot/getupdates", 500, {"errmsg": "down"})
    ilink = servers(router)
    store = _login_store(tmp_path, ilink.base_url)
    delays = []
    settings = _settings(tmp_path, ilink.base_url, echo=True)
    daemon = BridgeDaemon(settings, store, sleeper=delays.append, max_cycles=3)
    assert daemon.run() == 0
    assert len(delays) == 2
    assert delays[0] < 1.5
    assert delays[1] < 1.5

    slow = QueueRouter()
    slow.delay["/ilink/bot/getupdates"] = 0.8
    slow_server = servers(slow)
    client = IlinkClient(slow_server.base_url, token=BOT_TOKEN, long_poll_timeout=0.3, api_timeout=1)
    payload = client.get_updates("cursor-keep")
    assert payload["msgs"] == []
    assert payload["get_updates_buf"] == "cursor-keep"


def test_second_daemon_refuses_the_lock(tmp_path, servers):
    ilink = servers(QueueRouter())
    store = _login_store(tmp_path, ilink.base_url)
    settings = _settings(tmp_path, ilink.base_url, echo=True)
    with held_daemon_lock(store):
        code = BridgeDaemon(settings, store, max_cycles=1, sleeper=lambda _seconds: None).run()
    assert code == 2


def test_cli_send_uses_persisted_context_token_chunks_and_reports_missing_state(tmp_path, servers, capsys):
    router = QueueRouter()
    router.push("/ilink/bot/sendmessage", 200, {"ret": 0, "message_id": 9007199254740993})
    router.push("/ilink/bot/sendmessage", 200, {"ret": 0, "message_id": 11})
    router.push("/ilink/bot/sendmessage", 200, {"ret": -2, "errmsg": "prepare failed"})
    router.push("/ilink/bot/sendmessage", 200, {"ret": 0, "message_id": 12})
    router.push(
        "/ilink/bot/sendmessage",
        200,
        {"ret": 1, "errmsg": f"nope {BOT_TOKEN}"},
    )
    ilink = servers(router)
    store = _login_store(tmp_path, ilink.base_url)
    store.remember_context_token("wxid_user", CONTEXT)
    configure_logging("INFO")

    code = main(
        [
            "send",
            "--data-dir",
            str(store.data_dir),
            "--to",
            "wxid_user",
            "--text",
            "你好世界",
            "--chunk-bytes",
            "6",
        ]
    )
    captured = capsys.readouterr()
    assert code == 0
    result = json.loads(captured.out)
    assert result["ok"] is True
    assert result["chunks_sent"] == 2
    assert result["message_ids"] == ["9007199254740993", "11"]
    sent = [json_body(item) for item in ilink.snapshot() if item["path"].endswith("sendmessage")]
    assert [item["msg"]["item_list"][0]["text_item"]["text"] for item in sent] == ["你好", "世界"]
    assert all(item["msg"]["context_token"] == CONTEXT for item in sent)
    assert BOT_TOKEN not in captured.out
    assert BOT_TOKEN not in captured.err
    assert CONTEXT not in captured.err

    stale = main(
        ["send", "--data-dir", str(store.data_dir), "--to", "wxid_user", "--text", "再来"]
    )
    stale_out = json.loads(capsys.readouterr().out)
    assert stale == 0
    assert stale_out["message_ids"] == ["12"]
    retried = [json_body(item) for item in ilink.snapshot() if item["path"].endswith("sendmessage")]
    assert "context_token" not in retried[-1]["msg"]

    leaked = main(
        ["send", "--data-dir", str(store.data_dir), "--to", "wxid_user", "--text", "失败"]
    )
    failed_cap = capsys.readouterr()
    assert leaked == 4
    assert BOT_TOKEN not in failed_cap.out
    assert BOT_TOKEN not in failed_cap.err
    assert json.loads(failed_cap.out)["error"] == "send_failed"

    missing = StateStore(tmp_path / "empty")
    code = main(["send", "--data-dir", str(missing.data_dir), "--to", "wxid_user", "--text", "hi"])
    assert code == 2
    assert json.loads(capsys.readouterr().out)["error"] == "missing_session"

    bare = _login_store(tmp_path / "bare", ilink.base_url)
    code = main(["send", "--data-dir", str(bare.data_dir), "--to", "wxid_user", "--text", "hi"])
    assert code == 3
    assert json.loads(capsys.readouterr().out)["error"] == "missing_context_token"
    assert sum(1 for path in ilink.paths() if path.endswith("sendmessage")) == 5


def test_callback_auth_chunking_and_weak_token_refused(tmp_path, servers):
    router = QueueRouter()
    router.push("/ilink/bot/sendmessage", 200, {"ret": 0, "message_id": "c1"})
    router.push("/ilink/bot/sendmessage", 200, {"ret": 0, "message_id": "c2"})
    ilink = servers(router)
    store = _login_store(tmp_path, ilink.base_url)
    store.remember_context_token("wxid_user", CONTEXT)
    settings = _settings(
        tmp_path,
        ilink.base_url,
        callback_enabled=True,
        callback_port=0,
        callback_token=CALLBACK_TOKEN,
        chunk_bytes=6,
    )
    server = build_callback_server(settings, store)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    host, port = server.server_address[:2]
    base = f"http://{host}:{port}"
    try:
        assert host == "127.0.0.1"
        health = urllib.request.urlopen(base + "/health", timeout=2)
        assert health.status == 200
        assert CALLBACK_TOKEN not in health.read().decode()

        missing = _post(base + "/send", None, {"to_user_id": "wxid_user", "text": "hi"})
        assert missing.status == 401
        missing_body = json.loads(missing.body)
        assert missing_body["error"] == "missing_token"

        wrong = "this-is-a-wrong-bearer-token-value-xyz"
        rejected = _post(base + "/send", wrong, {"to_user_id": "wxid_user", "text": "hi"})
        assert rejected.status == 401
        rejected_raw = rejected.body.decode()
        assert json.loads(rejected_raw)["error"] == "invalid_token"
        assert wrong not in rejected_raw
        assert CALLBACK_TOKEN not in rejected_raw
        assert ilink.paths().count("/ilink/bot/sendmessage") == 0

        accepted = _post(base + "/send", CALLBACK_TOKEN, {"to_user_id": "wxid_user", "text": "你好世界"})
        assert accepted.status == 200
        accepted_body = json.loads(accepted.body)
        assert accepted_body["ok"] is True
        assert accepted_body["chunks_sent"] == 2
        assert accepted_body["message_ids"] == ["c1", "c2"]
        texts = [
            json_body(item)["msg"]["item_list"][0]["text_item"]["text"]
            for item in ilink.snapshot()
            if item["path"].endswith("sendmessage")
        ]
        assert texts == ["你好", "世界"]
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)

    with pytest.raises(ConfigError):
        build_callback_server(
            _settings(tmp_path, ilink.base_url, callback_enabled=True, callback_token="short-token"),
            store,
        )


def test_cli_run_requires_webhook_unless_echo_and_status_hides_the_token(tmp_path, capsys):
    store = _login_store(tmp_path, "https://ilink.example")
    configure_logging("INFO")
    code = main(["run", "--data-dir", str(store.data_dir)])
    captured = capsys.readouterr()
    assert code == 5
    assert "GROK_WEBHOOK_URL" in captured.err
    assert BOT_TOKEN not in captured.err

    code = main(["status", "--data-dir", str(store.data_dir)])
    status = json.loads(capsys.readouterr().out)
    assert status["logged_in"] is True
    assert status["ilink_bot_id"] == "bot-1"
    assert "bot_token" not in status
    assert BOT_TOKEN not in json.dumps(status)

    code = main(["send", "--to", "wxid_user"])
    assert code == 5


def test_run_callback_health_and_session_expiry_backoff(tmp_path, servers):
    router = QueueRouter()
    router.push("/ilink/bot/getupdates", 200, {"ret": -14, "errmsg": "session"})
    router.push("/ilink/bot/getupdates", 200, {"ret": 0, "msgs": [], "get_updates_buf": "kept"})
    ilink = servers(router)
    store = _login_store(tmp_path, ilink.base_url)
    delays = []
    ready = {}

    def on_ready(server):
        ready["server"] = server
        host, port = server.server_address[:2]
        with urllib.request.urlopen(f"http://{host}:{port}/health", timeout=2) as response:
            assert response.status == 200

    settings = _settings(
        tmp_path,
        ilink.base_url,
        echo=True,
        callback_enabled=True,
        callback_port=0,
        callback_token=CALLBACK_TOKEN,
    )
    daemon = BridgeDaemon(settings, store, sleeper=delays.append, max_cycles=2, on_ready=on_ready)
    assert daemon.run() == 0
    assert ready["server"] is not None
    assert delays and delays[0] >= 25
    assert settings.callback_public_url.startswith("http://127.0.0.1:")
    assert not settings.callback_public_url.endswith(":0/send")


def _post(url: str, token: str | None, payload: dict):
    data = json.dumps(payload).encode("utf-8")
    headers = {"Content-Type": "application/json"}
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    request = urllib.request.Request(url, data=data, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(request, timeout=2) as response:
            return _Response(response.status, response.read())
    except urllib.error.HTTPError as exc:
        return _Response(exc.code, exc.read())


class _Response:
    def __init__(self, status: int, body: bytes) -> None:
        self.status = status
        self.body = body
