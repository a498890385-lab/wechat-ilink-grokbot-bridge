"""Durable session, per-user context tokens, and inbound message-id dedupe.

Every state file is written atomically and forced to mode 0600. The data
directory is mode 0700. Symlinked state files are refused so a link cannot
redirect a credential write.
"""

from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path

from .errors import BridgeError
from .redact import get_logger, get_redactor

SEEN_CAP = 2000
logger = get_logger()


class StateStore:
    def __init__(self, data_dir: Path) -> None:
        self.data_dir = Path(data_dir)
        self.session_path = self.data_dir / "session.json"
        self.contacts_path = self.data_dir / "contacts.json"
        self.seen_path = self.data_dir / "seen_ids.json"
        self.lock_path = self.data_dir / "daemon.lock"
        self.qr_path = self.data_dir / "qrcode.png"

    def ensure(self) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        os.chmod(self.data_dir, 0o700)

    def _refuse_symlink(self, path: Path) -> None:
        if path.is_symlink():
            raise BridgeError(f"refusing to use symlinked state file {path.name}")

    def _quarantine(self, path: Path) -> None:
        self._refuse_symlink(path)
        dest = path.with_name(f"{path.name}.corrupt-{int(time.time())}")
        try:
            os.replace(path, dest)
            os.chmod(dest, 0o600)
            logger.warning("moved unreadable state file %s aside", path.name)
        except OSError:
            logger.warning("could not move unreadable state file %s aside", path.name)

    def _read_json(self, path: Path, default):
        if not path.exists():
            return default
        self._refuse_symlink(path)
        try:
            with path.open("r", encoding="utf-8") as handle:
                data = json.load(handle)
        except (OSError, json.JSONDecodeError) as exc:
            logger.warning(
                "state file %s is unreadable (%s); moving it aside",
                path.name,
                type(exc).__name__,
            )
            self._quarantine(path)
            return default
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
        return data

    def _atomic_write(self, path: Path, text: str, mode: int = 0o600) -> None:
        self.ensure()
        self._refuse_symlink(path)
        tmp = path.with_name(f".{path.name}.tmp-{os.getpid()}-{threading.get_ident()}")
        replaced = False
        try:
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(text)
                handle.flush()
                os.fsync(handle.fileno())
            os.chmod(tmp, mode)
            os.replace(tmp, path)
            replaced = True
            os.chmod(path, mode)
        finally:
            if not replaced and tmp.exists():
                try:
                    tmp.unlink()
                except OSError:
                    pass

    def _write_json(self, path: Path, data) -> None:
        payload = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
        self._atomic_write(path, payload)

    def load_session(self) -> dict:
        data = self._read_json(self.session_path, {})
        if not isinstance(data, dict):
            logger.warning("session file is not an object; moving it aside")
            self._quarantine(self.session_path)
            return {}
        token = data.get("bot_token")
        if isinstance(token, str):
            get_redactor().add(token)
        return data

    def save_session(self, session: dict) -> None:
        token = session.get("bot_token")
        if isinstance(token, str):
            get_redactor().add(token)
        self._write_json(self.session_path, session)

    def save_login(self, fields: dict) -> dict:
        current = self.load_session()
        new_id = fields.get("ilink_bot_id")
        old_id = current.get("ilink_bot_id")
        if old_id and new_id and old_id != new_id:
            current.pop("get_updates_buf", None)
        current.update(fields)
        current["login_at"] = int(time.time())
        self.save_session(current)
        return current

    def save_cursor(self, cursor: str) -> None:
        session = self.load_session()
        if not session.get("bot_token"):
            raise BridgeError("refusing to store a cursor without a session")
        session["get_updates_buf"] = cursor
        self.save_session(session)

    def load_contacts(self) -> dict:
        data = self._read_json(self.contacts_path, {})
        if not isinstance(data, dict):
            logger.warning("contacts file is not an object; moving it aside")
            self._quarantine(self.contacts_path)
            return {}
        for entry in data.values():
            if isinstance(entry, dict) and isinstance(entry.get("context_token"), str):
                get_redactor().add(entry["context_token"])
        return data

    def remember_context_token(self, user_id: str, token: str) -> None:
        if not user_id or not token:
            return
        get_redactor().add(token)
        contacts = self.load_contacts()
        entry = contacts.get(user_id)
        if not isinstance(entry, dict):
            entry = {}
        entry["context_token"] = token
        entry["updated_at"] = int(time.time())
        contacts[user_id] = entry
        self._write_json(self.contacts_path, contacts)

    def context_token_for(self, user_id: str) -> str | None:
        entry = self.load_contacts().get(user_id)
        if not isinstance(entry, dict):
            return None
        token = entry.get("context_token")
        if isinstance(token, str) and token.strip():
            get_redactor().add(token.strip())
            return token.strip()
        return None

    def load_seen(self) -> list[str]:
        data = self._read_json(self.seen_path, [])
        if not isinstance(data, list):
            logger.warning("seen-id file is not a list; moving it aside")
            self._quarantine(self.seen_path)
            return []
        return [str(item) for item in data if item is not None and str(item) != ""]

    def mark_seen(self, ids: list[str]) -> None:
        if not ids:
            return
        current = self.load_seen()
        have = set(current)
        for item in ids:
            text = str(item)
            if text and text not in have:
                current.append(text)
                have.add(text)
        if len(current) > SEEN_CAP:
            current = current[-SEEN_CAP:]
        self._write_json(self.seen_path, current)

    def select_unseen(self, messages: list) -> list:
        """Drop messages whose id was already handled, including duplicates in this batch.

        Messages without an id are kept. They cannot be deduped, and the cursor
        is what stops the server from handing them back.
        """
        seen = set(self.load_seen())
        batch: set[str] = set()
        kept = []
        for raw in messages:
            if not isinstance(raw, dict):
                continue
            mid = message_id_of(raw)
            if mid is None:
                kept.append(raw)
                continue
            if mid in seen or mid in batch:
                continue
            batch.add(mid)
            kept.append(raw)
        return kept

    def write_qr_image(self, content: bytes, suffix: str = ".png") -> Path:
        self.ensure()
        path = self.data_dir / f"qrcode{suffix}"
        self._refuse_symlink(path)
        self._atomic_write_bytes(path, content)
        return path

    def _atomic_write_bytes(self, path: Path, content: bytes, mode: int = 0o600) -> None:
        self.ensure()
        tmp = path.with_name(f".{path.name}.tmp-{os.getpid()}-{threading.get_ident()}")
        replaced = False
        try:
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
            with os.fdopen(fd, "wb") as handle:
                handle.write(content)
                handle.flush()
                os.fsync(handle.fileno())
            os.chmod(tmp, mode)
            os.replace(tmp, path)
            replaced = True
            os.chmod(path, mode)
        finally:
            if not replaced and tmp.exists():
                try:
                    tmp.unlink()
                except OSError:
                    pass

    def public_status(self) -> dict:
        session = self.load_session()
        return {
            "logged_in": bool(session.get("bot_token")),
            "ilink_bot_id": session.get("ilink_bot_id"),
            "ilink_user_id": session.get("ilink_user_id"),
            "baseurl": session.get("baseurl"),
            "login_at": session.get("login_at"),
            "has_cursor": bool(session.get("get_updates_buf")),
            "contacts": len(self.load_contacts()),
            "seen": len(self.load_seen()),
        }


def message_id_of(raw: dict) -> str | None:
    mid = raw.get("message_id")
    if mid is None:
        return None
    text = str(mid).strip()
    if not text:
        return None
    return text
