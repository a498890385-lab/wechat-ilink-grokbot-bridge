"""Command line interface for the WeChat iLink ↔ Grok Bot bridge."""

from __future__ import annotations

import argparse
import json
import sys

from . import __version__
from .callback_server import serve_callback
from .config import load_settings
from .daemon import BridgeDaemon
from .errors import EXIT_BAD_ARGS, EXIT_INTERRUPTED, EXIT_OK, BridgeError, ConfigError
from .ilink_client import IlinkClient
from .login import run_login, run_qrcode
from .outbound import send_reply
from .redact import configure_logging, get_logger
from .store import StateStore

logger = get_logger()


class BridgeParser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        self.print_usage(sys.stderr)
        sys.stderr.write(f"错误: {message}\n")
        raise SystemExit(EXIT_BAD_ARGS)


def build_parser() -> BridgeParser:
    parser = BridgeParser(
        prog="wechat-ilink-grokbot-bridge",
        description="把微信 iLink / ClawBot 消息转给 Grok Bot Webhook 例程，并把回复送回微信。",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    shared = argparse.ArgumentParser(add_help=False)
    shared.add_argument("--data-dir", help="会话与去重数据目录，默认 ./data 或 BRIDGE_DATA_DIR")
    shared.add_argument("--base-url", help="iLink API 根地址，默认 https://ilinkai.weixin.qq.com")
    shared.add_argument("--log-level", default=None, help="日志级别，默认 INFO")

    sub = parser.add_subparsers(dest="command", required=False)

    login = sub.add_parser("login", parents=[shared], help="获取二维码并等待扫码，登录态写入数据目录")
    login.add_argument("--qrcode", help="使用已打印的二维码值，不再重新取码")
    login.add_argument("--timeout", type=float, default=300.0, help="等待扫码的秒数，默认 300")
    login.add_argument("--status-interval", type=float, default=1.0, help="状态返回后的间隔秒数")
    login.add_argument("--verify-code", help="手机要求数字验证码时，下一次状态轮询带上它")
    login.set_defaults(func=_cmd_login)

    qrcode = sub.add_parser("qrcode", parents=[shared], help="只获取并打印登录二维码")
    qrcode.set_defaults(func=_cmd_qrcode)

    run = sub.add_parser("run", parents=[shared], help="长轮询微信消息并转发给 Grok Bot")
    run.add_argument("--echo", action="store_true", help="把消息原样回给微信，不调用 Grok Bot Webhook")
    run.add_argument("--callback", action="store_true", help="同时监听已认证的 POST /send")
    run.add_argument("--webhook-url", help="Grok Bot 例程 Webhook URL，也可用 GROK_WEBHOOK_URL")
    run.add_argument("--allow-from", help="逗号分隔的发送者允许列表；缺省接受所有人")
    run.add_argument("--allowlist-file", help="允许列表文件，每行一个 id，或 JSON 字符串数组")
    run.add_argument("--callback-host", help="回调监听地址，默认 127.0.0.1")
    run.add_argument("--callback-port", type=int, help="回调端口，默认 8787")
    run.add_argument("--chunk-bytes", type=int, help="单条微信回复的 UTF-8 字节上限，默认 1800")
    run.add_argument("--long-poll-timeout", type=float, help="长轮询客户端超时秒数，默认 45")
    run.set_defaults(func=_cmd_run)

    send = sub.add_parser("send", parents=[shared], help="用已保存的会话给某个微信用户发回复")
    send.add_argument("--to", required=True, help="接收者的 from_user_id")
    send.add_argument("--text", required=True, help="回复正文；用 - 表示从标准输入读取")
    send.add_argument("--context-token", help="显式 context_token；缺省使用该用户最近一次入站缓存")
    send.add_argument("--chunk-bytes", type=int, help="单条消息的 UTF-8 字节上限，默认 1800")
    send.set_defaults(func=_cmd_send)

    callback = sub.add_parser("callback", parents=[shared], help="只启动 POST /send 回调，不长轮询")
    callback.add_argument("--callback-host", help="监听地址，默认 127.0.0.1")
    callback.add_argument("--callback-port", type=int, help="监听端口，默认 8787")
    callback.add_argument("--chunk-bytes", type=int, help="单条消息的 UTF-8 字节上限，默认 1800")
    callback.set_defaults(func=_cmd_callback)

    status = sub.add_parser("status", parents=[shared], help="查看登录态摘要，不打印令牌")
    status.set_defaults(func=_cmd_status)
    return parser


def main(argv: list[str] | None = None) -> int:
    configure_logging("INFO")
    parser = build_parser()
    args_list = list(sys.argv[1:] if argv is None else argv)
    if not args_list:
        parser.print_help()
        return EXIT_OK
    try:
        args = parser.parse_args(args_list)
    except SystemExit as exc:
        code = exc.code
        if code is None:
            return EXIT_OK
        return int(code) if isinstance(code, int) else EXIT_BAD_ARGS
    if getattr(args, "log_level", None):
        configure_logging(args.log_level)
    if not getattr(args, "func", None):
        parser.print_help()
        return EXIT_OK
    try:
        return int(args.func(args))
    except ConfigError as exc:
        logger.error("%s", exc)
        return exc.exit_code
    except BridgeError as exc:
        logger.error("%s", exc)
        return exc.exit_code
    except KeyboardInterrupt:
        logger.error("interrupted")
        return EXIT_INTERRUPTED


def _common_client(args, *, token: str | None = None, long_poll: float = 35.0) -> tuple[StateStore, IlinkClient]:
    settings = load_settings(
        data_dir=args.data_dir,
        ilink_base_url=args.base_url,
        log_level=args.log_level,
    )
    store = StateStore(settings.data_dir)
    store.ensure()
    session = store.load_session()
    base = args.base_url or session.get("baseurl") or settings.ilink_base_url
    client = IlinkClient(
        str(base),
        token=token if token is not None else (session.get("bot_token") if isinstance(session.get("bot_token"), str) else None),
        api_timeout=settings.api_timeout,
        long_poll_timeout=long_poll,
    )
    return store, client


def _cmd_login(args) -> int:
    store, client = _common_client(args, token=None, long_poll=35.0)
    return run_login(
        store,
        client,
        qrcode=args.qrcode,
        timeout=args.timeout,
        status_interval=args.status_interval,
        verify_code=args.verify_code,
    )


def _cmd_qrcode(args) -> int:
    store, client = _common_client(args, token=None)
    return run_qrcode(store, client)


def _cmd_run(args) -> int:
    settings = load_settings(
        data_dir=args.data_dir,
        echo=args.echo,
        callback_enabled=args.callback,
        webhook_url=args.webhook_url,
        allow_from=args.allow_from,
        allowlist_file=args.allowlist_file,
        callback_host=args.callback_host,
        callback_port=args.callback_port,
        chunk_bytes=args.chunk_bytes,
        ilink_base_url=args.base_url,
        long_poll_timeout=args.long_poll_timeout,
        log_level=args.log_level,
        require_webhook=True,
    )
    if args.log_level is None:
        configure_logging(settings.log_level)
    daemon = BridgeDaemon(settings)
    return daemon.run()


def _cmd_send(args) -> int:
    settings = load_settings(
        data_dir=args.data_dir,
        ilink_base_url=args.base_url,
        chunk_bytes=args.chunk_bytes,
        log_level=args.log_level,
    )
    text = args.text
    if text == "-":
        text = sys.stdin.read()
    store = StateStore(settings.data_dir)
    result = send_reply(
        store,
        args.to,
        text,
        context_token=args.context_token,
        chunk_bytes=settings.chunk_bytes,
        fallback_base_url=settings.ilink_base_url,
        api_timeout=settings.api_timeout,
    )
    json.dump(result.to_json(), sys.stdout, ensure_ascii=False)
    sys.stdout.write("\n")
    return result.exit_code


def _cmd_callback(args) -> int:
    settings = load_settings(
        data_dir=args.data_dir,
        callback_enabled=True,
        callback_host=args.callback_host,
        callback_port=args.callback_port,
        chunk_bytes=args.chunk_bytes,
        ilink_base_url=args.base_url,
        log_level=args.log_level,
        require_callback_token=True,
    )
    if args.log_level is None:
        configure_logging(settings.log_level)
    serve_callback(settings)
    return EXIT_OK


def _cmd_status(args) -> int:
    settings = load_settings(data_dir=args.data_dir, ilink_base_url=args.base_url, log_level=args.log_level)
    store = StateStore(settings.data_dir)
    json.dump(store.public_status(), sys.stdout, ensure_ascii=False)
    sys.stdout.write("\n")
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
