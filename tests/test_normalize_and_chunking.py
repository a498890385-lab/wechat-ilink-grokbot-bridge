import json
from pathlib import Path

from wechat_ilink_grokbot_bridge.chunking import chunk_text
from wechat_ilink_grokbot_bridge.ilink_client import (
    CHANNEL_VERSION,
    encode_client_version,
    parse_ilink_json,
    quote_id_numbers,
)
from wechat_ilink_grokbot_bridge.normalize import build_payload, normalize_message


def test_normalize_text_voice_image_quote_and_skip_bot_echo():
    user = {
        "message_type": 1,
        "from_user_id": "wxid_user",
        "message_id": 1001,
        "create_time_ms": 1_700_000_000_000,
        "group_id": "",
        "context_token": "ctx-SECRET-VALUE-SHOULD-NOT-LEAK",
        "item_list": [
            {"type": 1, "text_item": {"text": "你好"}, "ref_msg": {"title": "上一句"}},
            {"type": 3, "voice_item": {"text": "语音转写"}},
            {"type": 3, "voice_item": {}},
            {"type": 2, "image_item": {}},
            {"type": 4, "file_item": {"file_name": "a.txt"}},
            {"type": 5, "video_item": {}},
            {"type": 9},
        ],
    }
    inbound = normalize_message(user)
    assert inbound is not None
    assert inbound.sender_id == "wxid_user"
    assert inbound.message_id == "1001"
    assert inbound.timestamp_ms == 1_700_000_000_000
    assert inbound.context_token.endswith("LEAK")
    assert "你好" in inbound.text
    assert "语音转写" in inbound.text
    assert "[语音]" in inbound.text
    assert "[图片]" in inbound.text
    assert "[文件：a.txt]" in inbound.text
    assert "[视频]" in inbound.text
    assert "[未知消息类型 9]" in inbound.text
    assert inbound.text.startswith("「引用：上一句」")
    assert normalize_message({"message_type": 2, "from_user_id": "bot", "item_list": []}) is None
    assert normalize_message({"message_type": 0, "from_user_id": "x", "item_list": []}) is None

    payload = build_payload(
        inbound,
        data_dir=Path("/tmp/bridge-data"),
        callback_enabled=True,
        callback_public_url="http://127.0.0.1:8787/send",
    )
    raw = json.dumps(payload, ensure_ascii=False)
    assert "ctx-SECRET-VALUE-SHOULD-NOT-LEAK" not in raw
    assert payload["sender_id"] == "wxid_user"
    assert payload["reply"]["context_token_cached"] is True
    assert payload["reply"]["preferred"] == "http"
    assert payload["reply"]["http"]["endpoint"] == "http://127.0.0.1:8787/send"
    assert "$BRIDGE_CALLBACK_TOKEN" in payload["reply"]["http"]["authorization"]
    assert payload["reply"]["cli"]["argv"][-2:] == ["--text", "-"]
    assert payload["timestamp"] == "2023-11-14T22:13:20Z"


def test_chunk_text_preserves_characters_and_respects_utf8_bytes():
    english = chunk_text("hello world", 6)
    assert "".join(english) == "hello world"
    assert all(len(part.encode()) <= 6 for part in english)

    chinese = chunk_text("你好世界", 6)
    assert chinese == ["你好", "世界"]
    assert "".join(chinese) == "你好世界"

    assert chunk_text("", 10) == []
    assert chunk_text("ab", 1) == ["a", "b"]
    emoji = chunk_text("😀", 1)
    assert emoji == ["😀"]


def test_uint64_message_ids_survive_json():
    raw = '{"ret":0,"message_id":9007199254740993,"msg":{"msg_id":9007199254740995}}'
    parsed = parse_ilink_json(raw)
    assert parsed["message_id"] == "9007199254740993"
    assert parsed["msg"]["msg_id"] == "9007199254740995"
    assert '"9007199254740993"' in quote_id_numbers(raw)
    assert encode_client_version(3, 0, 1) == "196609"
    assert CHANNEL_VERSION.startswith("3.0.1/")
