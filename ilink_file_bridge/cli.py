"""Command line interface: login (QR bind), run (bridge), status."""

from __future__ import annotations

import argparse
import os
import signal
import sys
import threading
import time
from pathlib import Path

from .client import ILinkClient, ILinkError, SessionDead, fetch_qrcode, wait_for_login
from .config import Config
from .spool import Bridge, load_json, save_json


def _config_from_args(args: argparse.Namespace) -> Config:
    config = Config()
    if getattr(args, "data_dir", None):
        config.data_dir = Path(args.data_dir).expanduser()
    if getattr(args, "base_url", None):
        config.base_url = args.base_url
    if getattr(args, "bot_agent", None):
        config.bot_agent = args.bot_agent
    if getattr(args, "poll_timeout", None) is not None:
        config.poll_timeout = args.poll_timeout
    if getattr(args, "sender_interval", None) is not None:
        config.sender_interval = args.sender_interval
    return config


def cmd_login(args: argparse.Namespace) -> int:
    config = _config_from_args(args)
    config.ensure_dirs()
    try:
        qr = fetch_qrcode(config)
    except Exception as exc:  # noqa: BLE001
        print(f"failed to fetch QR code: {exc}", file=sys.stderr)
        return 2
    qrcode = qr.get("qrcode")
    content = qr.get("qrcode_img_content") or ""
    if not qrcode:
        print("server did not return a QR code", file=sys.stderr)
        return 2
    print("Scan this with WeChat to bind the bot to your account (1:1):")
    print(content)
    _try_render_qr(content)
    print("Waiting for confirmation...")
    try:
        session = wait_for_login(config, qrcode, log=print)
    except ILinkError as exc:
        print(str(exc), file=sys.stderr)
        return 3
    save_json(config.session_file, session, mode=0o600)
    try:
        config.dead_flag_file.unlink()
    except OSError:
        pass
    print(f"Bound. Session saved to {config.session_file} (mode 600).")
    print("Keep that file private: it contains the bot token.")
    return 0


def _try_render_qr(content: str) -> None:
    """Render an ASCII QR code when the optional qrcode package exists."""
    if not content:
        return
    try:
        import qrcode
    except ImportError:
        print("(install the 'qr' extra for an in-terminal QR code: "
              "pip install -e '.[qr]' from a clone)")
        return
    qr = qrcode.QRCode(border=1)
    qr.add_data(content)
    qr.make(fit=True)
    qr.print_ascii(invert=True)


def cmd_run(args: argparse.Namespace) -> int:
    config = _config_from_args(args)
    config.ensure_dirs()
    session = load_json(config.session_file, None)
    if not session or not session.get("bot_token"):
        print("no session: run `wx-file-bridge login` first", file=sys.stderr)
        return 2
    if config.dead_flag_file.exists():
        print(
            "session is marked dead (errcode -14 seen before): "
            "run `wx-file-bridge login` to rebind",
            file=sys.stderr,
        )
        return 2

    client = ILinkClient(config, session)
    bridge = Bridge(config, client)
    config.pid_file.write_text(str(os.getpid()), encoding="utf-8")
    bridge.log("bridge starting")
    client.notify(start=True, log=bridge.log)

    def shutdown(signum, _frame):
        bridge.log(f"signal {signum}, stopping")
        bridge.stop_event.set()

    signal.signal(signal.SIGTERM, shutdown)
    signal.signal(signal.SIGINT, shutdown)

    sender = threading.Thread(target=bridge.sender_loop, daemon=True)
    sender.start()
    code = 0
    try:
        bridge.receiver_loop()
    except SessionDead as exc:
        bridge.log(f"FATAL: {exc} - rebind needed, not a restart")
        save_json(
            config.dead_flag_file,
            {"reason": str(exc), "at": time.strftime("%Y-%m-%d %H:%M:%S")},
        )
        code = 3
    except KeyboardInterrupt:
        pass
    finally:
        bridge.stop_event.set()
        sender.join(timeout=10)
        client.notify(start=False, log=bridge.log)
        try:
            config.pid_file.unlink()
        except OSError:
            pass
        bridge.log(f"bridge stopped (exit {code})")
    return code


def cmd_status(args: argparse.Namespace) -> int:
    config = _config_from_args(args)
    session = load_json(config.session_file, None)
    bound = bool(session and session.get("bot_token"))
    print(f"data_dir: {config.data_dir}")
    print(f"bound: {'yes' if bound else 'no (run login)'}")
    print(f"session_dead: {'yes (rebind needed)' if config.dead_flag_file.exists() else 'no'}")
    pid = None
    try:
        pid = int(config.pid_file.read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        pass
    running = False
    if pid:
        try:
            os.kill(pid, 0)
            running = True
        except OSError:
            running = False
    print(f"running: {'yes (pid ' + str(pid) + ')' if running else 'no'}")
    pending = load_json(config.pending_file, [])
    print(f"pending_inbox: {len(pending)}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="wx-file-bridge",
        description=(
            "Model-agnostic, file-based WeChat iLink Bot bridge: "
            "connect any AI agent or script via local JSON inbox/outbox."
        ),
    )
    parser.add_argument(
        "--data-dir",
        help="runtime data directory (default: $ILINK_DATA_DIR or ./ilink-data)",
    )
    parser.add_argument("--base-url", help="iLink API base URL (default: $ILINK_BASE_URL)")
    parser.add_argument(
        "--bot-agent",
        help="identity reported in base_info (default: $ILINK_BOT_AGENT or wx-file-bridge)",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("login", help="bind a WeChat account by scanning a QR code")

    run = sub.add_parser("run", help="run the bridge (receiver + sender loops)")
    run.add_argument("--poll-timeout", type=float, help="getupdates long-poll timeout, seconds")
    run.add_argument("--sender-interval", type=float, help="outbox scan interval, seconds")

    sub.add_parser("status", help="show binding / running / pending state")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command == "login":
        return cmd_login(args)
    if args.command == "run":
        return cmd_run(args)
    if args.command == "status":
        return cmd_status(args)
    parser.error(f"unknown command {args.command!r}")
    return 2


if __name__ == "__main__":
    sys.exit(main())
