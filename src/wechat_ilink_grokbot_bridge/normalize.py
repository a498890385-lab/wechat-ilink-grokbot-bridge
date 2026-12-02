"""Turn one iLink ``WeixinMessage`` into the JSON body posted to Grok Bot."""

from __future__ import annotations

import shlex
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from .store import message_id_of


@dataclass
class Inbound:
    sender_id: str
    message_id: str | None
    timestamp_ms: int | None
    text: str
    kinds: list[str]
    context_token: str | None
    group_id: str | None


def _item_text(item: dict) -> tuple[str, str]:
    kind_code = item.get("type")
    if kind_code == 1:
        text_item = item.get("text_item") if isinstance(item.get("text_item"), dict) else {}
        return "text", str(text_item.get("text") or "")
    if kind_code == 2:
        return "image", "[图片]"
    if kind_code == 3:
        voice = item.get("voice_item") if isinstance(item.get("voice_item"), dict) else {}
        transcript = voice.get("text")
        if isinstance(transcript, str) and transcript.strip():
            return "voice", transcript.strip()
        return "voice", "[语音]"
    if kind_code == 4:
        file_item = item.get("file_item") if isinstance(item.get("file_item"), dict) else {}
        name = file_item.get("file_name")
        if isinstance(name, str) and name.strip():
            return "file", f"[文件：{name.strip()}]"
        return "file", "[文件]"
    if kind_code == 5:
        return "video", "[视频]"
    return "unknown", f"[未知消息类型 {kind_code}]"


def _timestamp_iso(timestamp_ms: int | None) -> str | None:
    if timestamp_ms is None:
        return None
    try:
        moment = datetime.fromtimestamp(timestamp_ms / 1000, tz=timezone.utc)
    except (OverflowError, OSError, ValueError):
        return None
    return moment.isoformat().replace("+00:00", "Z")


def normalize_message(raw: dict) -> Inbound | None:
    """Normalize a user message. Bot echoes and non-user types return None."""
    if not isinstance(raw, dict):
        return None
    if raw.get("message_type") != 1:
        return None
    sender = raw.get("from_user_id")
    if sender is None:
        return None
    sender_id = str(sender).strip()
    if not sender_id or any(ord(char) < 32 for char in sender_id) or len(sender_id) > 256:
        return None

    parts: list[str] = []
    kinds: list[str] = []
    quoted: str | None = None
    for item in raw.get("item_list") or []:
        if not isinstance(item, dict):
            continue
        kind, text = _item_text(item)
        kinds.append(kind)
        if text:
            parts.append(text)
        ref = item.get("ref_msg")
        if quoted is None and isinstance(ref, dict):
            title = ref.get("title")
            if isinstance(title, str) and title.strip():
                quoted = title.strip()[:200]
    body = "\n".join(part for part in parts if part != "").strip()
    if quoted:
        body = f"「引用：{quoted}」\n{body}".strip()
    if not body:
        body = "[空消息]"
    context = raw.get("context_token")
    context_token = context.strip() if isinstance(context, str) and context.strip() else None
    raw_ts = raw.get("create_time_ms")
    try:
        timestamp_ms = int(raw_ts) if raw_ts is not None else None
    except (TypeError, ValueError):
        timestamp_ms = None
    group = raw.get("group_id")
    group_id = str(group) if isinstance(group, str) and group else None
    return Inbound(
        sender_id=sender_id,
        message_id=message_id_of(raw),
        timestamp_ms=timestamp_ms,
        text=body,
        kinds=kinds or ["unknown"],
        context_token=context_token,
        group_id=group_id,
    )


def build_payload(
    message: Inbound,
    *,
    data_dir: Path,
    callback_enabled: bool,
    callback_public_url: str | None,
) -> dict:
    """JSON posted to the Grok Bot routine. Context tokens and secrets stay out."""
    cli_argv = [
        "python3",
        "-m",
        "wechat_ilink_grokbot_bridge",
        "send",
        "--data-dir",
        str(data_dir),
        "--to",
        message.sender_id,
        "--text",
        "-",
    ]
    reply: dict = {
        "to_user_id": message.sender_id,
        "context_token_cached": bool(message.context_token),
        "preferred": "http" if callback_enabled else "cli",
        "cli": {
            "argv": cli_argv,
            "shell": " ".join(shlex.quote(part) for part in cli_argv),
            "stdin": "<回复正文>",
        },
    }
    if callback_enabled and callback_public_url:
        reply["http"] = {
            "endpoint": callback_public_url,
            "method": "POST",
            "authorization": "Bearer $BRIDGE_CALLBACK_TOKEN",
            "body": {"to_user_id": message.sender_id, "text": "<回复正文>"},
            "hint": (
                "向 endpoint 发送 POST，Authorization 使用环境变量 "
                "BRIDGE_CALLBACK_TOKEN，不要把令牌的值写进正文、命令参数或日志。"
            ),
        }
    else:
        reply["http"] = None
    return {
        "schema_version": 1,
        "source": "wechat-ilink-grokbot-bridge",
        "event": "wechat.message",
        "sender_id": message.sender_id,
        "message_id": message.message_id,
        "timestamp_ms": message.timestamp_ms,
        "timestamp": _timestamp_iso(message.timestamp_ms),
        "text": message.text,
        "kinds": message.kinds,
        "group_id": message.group_id,
        "reply": reply,
    }
