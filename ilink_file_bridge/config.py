"""Runtime configuration for wx-file-bridge.

Every path, timeout, and retry knob can be set through an environment
variable or a CLI flag; nothing is hardcoded to a specific machine.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

DEFAULT_BASE_URL = "https://ilinkai.weixin.qq.com"
DEFAULT_CDN_BASE = "https://novac2c.cdn.weixin.qq.com/c2c"

# Protocol version reported to the iLink service. The wire format follows
# the public @tencent-weixin/openclaw-weixin implementation (MIT); see
# NOTICE. Bump these only when tracking a newer upstream protocol.
CHANNEL_VERSION = "2.1.1"
CLIENT_VERSION = "131073"  # 2.1.1 encoded as 0x00MMNNPP


def _env_float(name: str, default: float) -> float:
    raw = os.environ.get(name)
    if raw is None or raw == "":
        return default
    try:
        return float(raw)
    except ValueError:
        return default


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None or raw == "":
        return default
    try:
        return int(raw)
    except ValueError:
        return default


@dataclass
class Config:
    """All bridge settings. ``data_dir`` holds every runtime file."""

    data_dir: Path = field(
        default_factory=lambda: Path(
            os.environ.get("ILINK_DATA_DIR", "ilink-data")
        ).expanduser()
    )
    base_url: str = field(
        default_factory=lambda: os.environ.get("ILINK_BASE_URL", DEFAULT_BASE_URL)
    )
    cdn_base: str = field(
        default_factory=lambda: os.environ.get("ILINK_CDN_BASE", DEFAULT_CDN_BASE)
    )
    # Identity sent as the HTTP User-Agent. Defaults to this project's name;
    # never impersonate an official client. Set ILINK_BOT_AGENT to
    # override with your own agent name.
    bot_agent: str = field(
        default_factory=lambda: os.environ.get("ILINK_BOT_AGENT", "wx-file-bridge")
    )
    # Long-poll receive timeout (seconds). The server holds the request
    # for up to ~35s, so keep this comfortably above that.
    poll_timeout: float = field(
        default_factory=lambda: _env_float("ILINK_POLL_TIMEOUT", 40.0)
    )
    # Retry delays after a failed getupdates call: the first two
    # failures wait ``retry_delay_fast``, later ones ``retry_delay_slow``.
    retry_delay_fast: float = field(
        default_factory=lambda: _env_float("ILINK_RETRY_DELAY_FAST", 2.0)
    )
    retry_delay_slow: float = field(
        default_factory=lambda: _env_float("ILINK_RETRY_DELAY_SLOW", 5.0)
    )
    # How often the sender scans outbox/ for new reply files.
    sender_interval: float = field(
        default_factory=lambda: _env_float("ILINK_SENDER_INTERVAL", 5.0)
    )
    # The service refuses an 11th reply to the same inbound message
    # (ret=-2). The bridge enforces the same cap locally.
    max_replies_per_message: int = field(
        default_factory=lambda: _env_int("ILINK_MAX_REPLIES", 10)
    )
    # How long a cached typing ticket stays usable.
    typing_ticket_ttl: float = field(
        default_factory=lambda: _env_float("ILINK_TYPING_TICKET_TTL", 24 * 3600.0)
    )
    # QR login: how long to poll for scan confirmation.
    login_deadline: float = field(
        default_factory=lambda: _env_float("ILINK_LOGIN_DEADLINE", 300.0)
    )

    # ---- derived paths -------------------------------------------------
    @property
    def state_dir(self) -> Path:
        return self.data_dir / "state"

    @property
    def inbox_dir(self) -> Path:
        return self.data_dir / "inbox"

    @property
    def outbox_dir(self) -> Path:
        return self.data_dir / "outbox"

    @property
    def attachments_dir(self) -> Path:
        return self.data_dir / "attachments"

    @property
    def logs_dir(self) -> Path:
        return self.data_dir / "logs"

    @property
    def session_file(self) -> Path:
        return self.state_dir / "session.json"

    @property
    def cursor_file(self) -> Path:
        return self.state_dir / "updates_buf.json"

    @property
    def seen_file(self) -> Path:
        return self.state_dir / "seen.json"

    @property
    def counts_file(self) -> Path:
        return self.state_dir / "reply_counts.json"

    @property
    def ticket_file(self) -> Path:
        return self.state_dir / "typing_ticket.json"

    @property
    def pid_file(self) -> Path:
        return self.state_dir / "bridge.pid"

    @property
    def pending_file(self) -> Path:
        return self.state_dir / "pending.json"

    @property
    def dead_flag_file(self) -> Path:
        return self.state_dir / "session_dead.flag"

    @property
    def log_file(self) -> Path:
        return self.logs_dir / "bridge.log"

    def ensure_dirs(self) -> None:
        for directory in (
            self.state_dir,
            self.inbox_dir,
            self.outbox_dir,
            self.attachments_dir,
            self.logs_dir,
        ):
            directory.mkdir(parents=True, exist_ok=True)
        # state/ holds the bot token: keep it private where the OS allows.
        try:
            os.chmod(self.state_dir, 0o700)
        except OSError:
            pass
