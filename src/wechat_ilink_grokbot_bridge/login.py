"""QR login against iLink. The bot token is written to the session file and never printed."""

from __future__ import annotations

import base64
import time
from pathlib import Path

from .errors import EXIT_ERROR, EXIT_OK, IlinkError
from .ilink_client import IlinkClient
from .redact import get_logger
from .store import StateStore

logger = get_logger()

_MAX_QR_REFRESHES = 3
_MAX_QR_IMAGE_BYTES = 2_000_000


def _print_qr(store: StateStore, data: dict) -> str:
    qrcode = str(data["qrcode"])
    image = data.get("qrcode_img_content") or ""
    if isinstance(image, str) and image.startswith("data:image/"):
        _save_data_url(store, image)
    elif isinstance(image, str) and image.startswith("http"):
        print(f"QR_URL:{image}", flush=True)
    print(f"QR_CODE:{qrcode}", flush=True)
    return qrcode


def _save_data_url(store: StateStore, image: str) -> None:
    try:
        header, encoded = image.split(",", 1)
    except ValueError:
        logger.warning("qr image was not a data URL; scan using QR_CODE")
        return
    suffix = ".png"
    if "image/jpeg" in header or "image/jpg" in header:
        suffix = ".jpg"
    elif "image/webp" in header:
        suffix = ".webp"
    try:
        content = base64.b64decode(encoded, validate=False)
    except Exception:
        logger.warning("qr image could not be decoded; scan using QR_CODE")
        return
    if not content or len(content) > _MAX_QR_IMAGE_BYTES:
        logger.warning("qr image was empty or too large; scan using QR_CODE")
        return
    path = store.write_qr_image(content, suffix)
    print(f"QR_IMAGE:{path}", flush=True)


def run_qrcode(store: StateStore, client: IlinkClient) -> int:
    try:
        fetched = client.fetch_qrcode()
    except IlinkError as exc:
        logger.error("could not fetch a login QR code: %s", exc)
        print("LOGIN_FAILED:qrcode", flush=True)
        return EXIT_ERROR
    _print_qr(store, fetched)
    return EXIT_OK


def run_login(
    store: StateStore,
    client: IlinkClient,
    *,
    qrcode: str | None = None,
    timeout: float = 300.0,
    status_interval: float = 1.0,
    verify_code: str | None = None,
    sleeper=time.sleep,
    clock=time.monotonic,
) -> int:
    current = qrcode
    if not current:
        try:
            fetched = client.fetch_qrcode()
        except IlinkError as exc:
            logger.error("could not fetch a login QR code: %s", exc)
            print("LOGIN_FAILED:qrcode", flush=True)
            return EXIT_ERROR
        current = _print_qr(store, fetched)
    deadline = clock() + timeout
    refreshes = 0
    pending_verify = verify_code
    armed_verify = False
    while clock() < deadline:
        use_verify = pending_verify if armed_verify else None
        remaining = max(1.0, deadline - clock())
        try:
            status_payload = client.qrcode_status(
                current,
                use_verify,
                timeout=min(35.0, remaining),
            )
        except IlinkError as exc:
            if exc.code == "timeout":
                continue
            logger.warning("qr status check failed: %s", exc)
            sleeper(status_interval)
            continue
        status = status_payload.get("status")
        status_text = status if isinstance(status, str) else ""
        logger.info("scan status %s", status_text[:40])
        if status_text == "confirmed" or (
            status_text in {"binded", "binded_redirect"} and status_payload.get("bot_token")
        ):
            return _save_confirmed(store, client, status_payload)
        if "need_verifycode" in status_text or status_text == "verify_code":
            if not pending_verify:
                print("VERIFY_CODE_REQUIRED", flush=True)
                print("LOGIN_FAILED:verify_code", flush=True)
                return EXIT_ERROR
            armed_verify = True
            sleeper(status_interval)
            continue
        if status_text == "scaned_but_redirect":
            host = status_payload.get("redirect_host")
            if isinstance(host, str) and host and "://" not in host and "/" not in host:
                client.base_url = "https://" + host
                logger.info("login redirect host accepted")
            sleeper(status_interval)
            continue
        if status_text in {"expired", "verify_code_blocked"}:
            refreshes += 1
            if refreshes > _MAX_QR_REFRESHES:
                print("LOGIN_FAILED:expired", flush=True)
                return EXIT_ERROR
            try:
                fetched = client.fetch_qrcode()
            except IlinkError as exc:
                logger.error("could not refresh the login QR code: %s", exc)
                print("LOGIN_FAILED:qrcode", flush=True)
                return EXIT_ERROR
            current = _print_qr(store, fetched)
            armed_verify = False
            continue
        if status_text in {"canceled", "cancelled"}:
            print("LOGIN_FAILED:canceled", flush=True)
            return EXIT_ERROR
        sleeper(status_interval)
    print("LOGIN_TIMEOUT", flush=True)
    return EXIT_ERROR


def _save_confirmed(store: StateStore, client: IlinkClient, payload: dict) -> int:
    token = payload.get("bot_token")
    if not isinstance(token, str) or not token.strip():
        print("LOGIN_FAILED:missing_token", flush=True)
        return EXIT_ERROR
    baseurl = payload.get("baseurl")
    if not isinstance(baseurl, str) or not baseurl.strip():
        baseurl = client.base_url
    fields = {
        "bot_token": token.strip(),
        "baseurl": baseurl.rstrip("/"),
    }
    for key in ("ilink_bot_id", "ilink_user_id"):
        value = payload.get(key)
        if isinstance(value, str) and value:
            fields[key] = value
    store.save_login(fields)
    bot_id = fields.get("ilink_bot_id", "")
    print(f"LOGIN_OK ilink_bot_id={bot_id}", flush=True)
    return EXIT_OK
