"""Minimal client for the WeChat iLink Bot HTTP API.

Wire format follows the public @tencent-weixin/openclaw-weixin
implementation (MIT License, Tencent). This module is an independent
reimplementation; see NOTICE.

Scope boundary, by protocol design: a bot is bound 1:1 to the WeChat
account that scans the QR code, and it can only reply to messages that
account sends it, carrying the ``context_token`` from the inbound
message. It cannot start conversations, message other people, or join
group chats. This client implements exactly that surface and nothing
that works around it.
"""

from __future__ import annotations

import base64
import json
import random
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable

from . import __version__
from .config import CHANNEL_VERSION, CLIENT_VERSION, Config

# Transport callable: (method, url, body_bytes_or_None, headers, timeout)
#   -> (status, response_headers_dict, response_body_bytes)
# Injectable so tests can run fully offline.
Transport = Callable[[str, str, "bytes | None", dict, float], "tuple[int, dict, bytes]"]


class SessionDead(Exception):
    """Server returned errcode -14: the binding is dead, rebind needed."""


class ILinkError(RuntimeError):
    """The iLink service rejected a request."""


def _urllib_transport(method, url, body, headers, timeout):
    req = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, dict(resp.headers.items()), resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, dict(exc.headers.items()), exc.read()


def random_uin() -> str:
    return base64.b64encode(str(random.randint(0, 2**32 - 1)).encode()).decode()


class ILinkClient:
    """Authenticated iLink Bot API client for one bound account."""

    def __init__(self, config: Config, session: dict, transport: Transport | None = None):
        self.config = config
        self.token = session["bot_token"]
        self.bot_id = session.get("ilink_bot_id")
        self.user_id = session.get("ilink_user_id")
        base = session.get("baseurl") or config.base_url
        self.base = base.rstrip("/")
        self.transport = transport or _urllib_transport

    # -- plumbing --------------------------------------------------------
    def _headers(self) -> dict:
        return {
            "Content-Type": "application/json",
            "AuthorizationType": "ilink_bot_token",
            "Authorization": f"Bearer {self.token}",
            "X-WECHAT-UIN": random_uin(),
            "iLink-App-Id": "bot",
            "iLink-App-ClientVersion": CLIENT_VERSION,
            "User-Agent": f"{self.config.bot_agent}/{__version__}",
        }

    def _base_info(self) -> dict:
        # Keep the protocol body identical to the reference client;
        # project identity goes in the User-Agent header instead.
        return {"channel_version": CHANNEL_VERSION}

    def _post(self, path: str, body: dict, timeout: float) -> dict:
        url = self.base + path
        data = json.dumps(body).encode("utf-8")
        status, _headers, raw = self.transport(
            "POST", url, data, self._headers(), timeout
        )
        if status >= 400:
            snippet = raw.decode("utf-8", "replace")[:200]
            raise ILinkError(f"HTTP {status} on {path}: {snippet}")
        if not raw:
            return {}
        return json.loads(raw.decode("utf-8"))

    @staticmethod
    def _check(data: dict, where: str) -> dict:
        err = data.get("errcode")
        if err is not None and err != 0:
            if err == -14:
                raise SessionDead(f"{where}: session timeout (errcode -14)")
            raise ILinkError(f"{where}: errcode={err} errmsg={data.get('errmsg')}")
        return data

    # -- API -------------------------------------------------------------
    def get_updates(self, buf: str, timeout: float | None = None) -> dict:
        """Long-poll for inbound messages.

        Pass the ``get_updates_buf`` cursor from the previous response
        (empty string for the first call). A successful response carries
        ``msgs`` and a fresh ``get_updates_buf``.
        """
        data = self._post(
            "/ilink/bot/getupdates",
            {"get_updates_buf": buf, "base_info": self._base_info()},
            timeout=timeout if timeout is not None else self.config.poll_timeout,
        )
        return self._check(data, "getupdates")

    def send_message(self, msg: dict) -> dict:
        """Send one reply message. Success is HTTP 200, often empty body.

        A refusal comes back as a dict with a non-zero ``ret`` (``-2``
        when the per-message reply cap is hit); the caller decides how
        to record it.
        """
        return self._post(
            "/ilink/bot/sendmessage",
            {"msg": msg, "base_info": self._base_info()},
            timeout=15,
        )

    def get_upload_url(self, body: dict) -> dict:
        payload = dict(body)
        payload.setdefault("base_info", self._base_info())
        return self._check(
            self._post("/ilink/bot/getuploadurl", payload, timeout=15),
            "getuploadurl",
        )

    def get_config(self) -> dict:
        return self._check(
            self._post(
                "/ilink/bot/getconfig",
                {"ilink_user_id": self.user_id, "base_info": self._base_info()},
                timeout=10,
            ),
            "getconfig",
        )

    def send_typing(self, ticket: str, status: int) -> dict:
        """status 1 = typing, 2 = stop typing."""
        return self._check(
            self._post(
                "/ilink/bot/sendtyping",
                {
                    "ilink_user_id": self.user_id,
                    "typing_ticket": ticket,
                    "status": status,
                    "base_info": self._base_info(),
                },
                timeout=10,
            ),
            "sendtyping",
        )

    def notify(self, start: bool, log: Callable[[str], None]) -> None:
        """Best-effort start/stop notification; never fatal."""
        path = "/ilink/bot/msg/notifystart" if start else "/ilink/bot/msg/notifystop"
        label = "start" if start else "stop"
        try:
            data = self._post(path, {"base_info": self._base_info()}, timeout=10)
            log(f"notify {label}: {data}")
        except Exception as exc:  # noqa: BLE001 - notifications are best-effort
            log(f"notify {label} failed (ignored): {exc}")


# ---------------------------------------------------------------------------
# QR login (binding). Unauthenticated endpoints; the scan binds the bot
# to the scanning WeChat account, 1:1.
# ---------------------------------------------------------------------------

_LOGIN_HEADERS = {
    "Content-Type": "application/json",
    "AuthorizationType": "ilink_bot_token",
    "iLink-App-ClientVersion": CLIENT_VERSION,
    "User-Agent": f"wx-file-bridge/{__version__}",
}

_EXPIRED_STATUSES = {"expired", "expire", "invalid", "timeout", "overtime"}


def fetch_qrcode(
    config: Config, transport: Transport | None = None
) -> dict:
    """Request a login QR code. Returns the raw response dict.

    The response carries ``qrcode`` (poll key) and ``qrcode_img_content``
    (the content to render/scan with WeChat).
    """
    transport = transport or _urllib_transport
    url = config.base_url.rstrip("/") + "/ilink/bot/get_bot_qrcode?bot_type=3"
    status, _headers, raw = transport("GET", url, None, dict(_LOGIN_HEADERS), 30)
    if status >= 400:
        raise ILinkError(f"HTTP {status} fetching QR code")
    return json.loads(raw.decode("utf-8"))


def poll_qrcode_status(
    config: Config,
    qrcode: str,
    verify_code: str | None = None,
    transport: Transport | None = None,
) -> dict:
    transport = transport or _urllib_transport
    url = (
        config.base_url.rstrip("/")
        + "/ilink/bot/get_qrcode_status?qrcode="
        + urllib.parse.quote(qrcode)
    )
    if verify_code:
        url += "&verify_code=" + urllib.parse.quote(verify_code)
    status, _headers, raw = transport("GET", url, None, dict(_LOGIN_HEADERS), 40)
    if status >= 400:
        raise ILinkError(f"HTTP {status} polling QR status")
    return json.loads(raw.decode("utf-8"))


def wait_for_login(
    config: Config,
    qrcode: str,
    transport: Transport | None = None,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
    log: Callable[[str], None] = lambda _msg: None,
) -> dict:
    """Poll until the QR scan is confirmed; return the session dict.

    Raises ILinkError on expiry, on a verification-code challenge (the
    account holder must complete that in WeChat and retry), or when the
    login deadline passes. The returned dict contains the bot token:
    store it privately (mode 600) and never log it.
    """
    started = clock()
    while clock() - started < config.login_deadline:
        try:
            data = poll_qrcode_status(config, qrcode, transport=transport)
        except Exception as exc:  # noqa: BLE001 - transient network errors retry
            log(f"login poll error: {type(exc).__name__}")
            sleep(2)
            continue
        # Confirmation is signalled by the presence of bot_token.
        if data.get("bot_token"):
            return {
                "bot_token": data.get("bot_token"),
                "ilink_bot_id": data.get("ilink_bot_id"),
                "ilink_user_id": data.get("ilink_user_id"),
                "baseurl": data.get("baseurl") or config.base_url,
            }
        status = str(
            data.get("status")
            or data.get("state")
            or data.get("qrcode_status")
            or data.get("code")
            or ""
        ).lower()
        if status in _EXPIRED_STATUSES:
            raise ILinkError("QR code expired; run login again for a fresh code")
        if "code" in status or "verify" in status or "captcha" in status:
            raise ILinkError(
                "WeChat asked for a verification code; complete it in "
                "WeChat, then run login again"
            )
        # "wait" / "scaned" / "scanned" / empty: keep polling.
        sleep(1)
    raise ILinkError("login timed out waiting for QR confirmation")
