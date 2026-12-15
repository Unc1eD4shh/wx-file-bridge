"""The file spool: inbox/ and outbox/ JSON queues.

Filesystem as IPC. The bridge writes each inbound message to
``inbox/<message_id>.json`` and sends replies that any agent or script
drops into ``outbox/<message_id>.json``. No language binding, no
framework coupling: if it can read and write JSON files, it can talk
to WeChat through this bridge.

All JSON writes are atomic (write a temp file, then ``os.replace``),
so a reader never sees a half-written file. Writers on the agent side
should do the same; see README for the exact schemas.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import secrets
import threading
import time
from pathlib import Path

from .client import ILinkClient, SessionDead, Transport
from .config import Config
from .media import download_media, guess_ext, upload_media


def load_json(path: Path, default):
    try:
        with open(path, encoding="utf-8") as handle:
            return json.load(handle)
    except (OSError, ValueError):
        return default


def save_json(path: Path, obj, mode: int | None = None) -> None:
    """Atomically write JSON: temp file in the same dir + os.replace."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp")
    with open(tmp, "w", encoding="utf-8") as handle:
        json.dump(obj, handle, ensure_ascii=False, indent=2)
        handle.flush()
        os.fsync(handle.fileno())
    if mode is not None:
        try:
            os.chmod(tmp, mode)
        except OSError:
            pass  # e.g. Windows ACLs; see README security notes
    os.replace(tmp, path)


def text_of(msg: dict) -> str:
    """Concatenate the text items of an inbound message."""
    parts = []
    for item in msg.get("item_list") or []:
        if item.get("type") == 1 and item.get("text_item"):
            parts.append(item["text_item"].get("text", ""))
    return "\n".join(parts)


def _safe_filename(name: str, fallback: str) -> str:
    """Strip any directory components from a sender-supplied file name."""
    base = os.path.basename(name or "")
    return base if base not in ("", ".", "..") else fallback


class Bridge:
    """Receiver + sender loops over the inbox/outbox spool."""

    def __init__(
        self,
        config: Config,
        client: ILinkClient,
        transport: Transport | None = None,
    ):
        self.config = config
        self.client = client
        self.transport = transport
        self.stop_event = threading.Event()

    # -- logging ---------------------------------------------------------
    def log(self, msg: str) -> None:
        line = f"{time.strftime('%Y-%m-%d %H:%M:%S')} {msg}"
        print(line, flush=True)
        try:
            self.config.logs_dir.mkdir(parents=True, exist_ok=True)
            with open(self.config.log_file, "a", encoding="utf-8") as handle:
                handle.write(line + "\n")
        except OSError:
            pass

    # -- inbound ---------------------------------------------------------
    def save_inbound(self, msg: dict, seen: set) -> bool:
        """Write one inbound message to inbox/, fetching its media.

        Only the bound account's own private chats are accepted; group
        messages and other senders are skipped. Returns True if new.
        """
        cfg = self.config
        mid = str(msg.get("message_id"))
        if mid in seen or (cfg.inbox_dir / f"{mid}.json").exists():
            return False
        if msg.get("message_type") != 1:
            self.log(f"skip {mid}: message_type={msg.get('message_type')}")
            return False
        if msg.get("from_user_id") != self.client.user_id:
            self.log(f"skip {mid}: not from the bound user")
            return False
        if msg.get("group_id"):
            self.log(f"skip {mid}: group message")
            return False

        seen.add(mid)
        save_json(cfg.seen_file, sorted(seen)[-1000:])

        out = dict(msg)
        out["processed"] = False
        attach_dir = cfg.attachments_dir / mid
        attach_dir.mkdir(parents=True, exist_ok=True)
        for idx, item in enumerate(msg.get("item_list") or []):
            try:
                self._save_media_item(out, attach_dir, mid, idx, item)
            except Exception as exc:  # noqa: BLE001 - one bad item must not lose the message
                self.log(f"media {mid} item {idx} type {item.get('type')} failed: {exc}")

        save_json(cfg.inbox_dir / f"{mid}.json", out)
        pending = load_json(cfg.pending_file, [])
        if mid not in pending:
            pending.append(mid)
            save_json(cfg.pending_file, pending)
        self.log(f"inbox {mid} ({len(out.get('item_list') or [])} items)")
        return True

    def _save_media_item(self, out, attach_dir, mid, idx, item) -> None:
        cfg = self.config
        itype = item.get("type")
        if itype == 2:  # image
            image_item = item.get("image_item") or {}
            media = dict(image_item.get("media") or {})
            aeskey = image_item.get("aeskey")
            if aeskey and not media.get("aes_key"):
                media["aes_key"] = base64.b64encode(bytes.fromhex(aeskey)).decode()
            tmp = attach_dir / f"image_{idx}.bin"
            size = download_media(cfg, media, tmp, transport=self.transport)
            ext = guess_ext(tmp.read_bytes()[:16])
            final = attach_dir / f"image_{idx}{ext}"
            os.replace(tmp, final)
            out.setdefault("attachments", []).append(str(final))
            self.log(f"saved image {mid} ({size} bytes)")
        elif itype == 5:  # video
            media = (item.get("video_item") or {}).get("media") or {}
            dest = attach_dir / f"video_{idx}.mp4"
            size = download_media(cfg, media, dest, transport=self.transport)
            out.setdefault("attachments", []).append(str(dest))
            self.log(f"saved video {mid} ({size} bytes)")
        elif itype == 4:  # file
            file_item = item.get("file_item") or {}
            media = file_item.get("media") or {}
            name = _safe_filename(file_item.get("file_name"), f"file_{idx}.bin")
            dest = attach_dir / name
            size = download_media(cfg, media, dest, transport=self.transport)
            out.setdefault("attachments", []).append(str(dest))
            self.log(f"saved file {mid} ({size} bytes)")
        elif itype == 3:  # voice: server transcription when available
            voice_item = item.get("voice_item") or {}
            text = voice_item.get("text") or ""
            out["voice_text"] = text
            (attach_dir / "voice.txt").write_text(text, encoding="utf-8")
            if text:
                self.log(f"voice {mid} transcribed ({len(text)} chars)")
            else:
                media = voice_item.get("media") or {}
                dest = attach_dir / "voice.silk"
                try:
                    size = download_media(cfg, media, dest, transport=self.transport)
                    out.setdefault("attachments", []).append(str(dest))
                    self.log(f"saved voice {mid} without transcription ({size} bytes)")
                except Exception as exc:  # noqa: BLE001
                    self.log(f"voice {mid}: no transcription, download failed: {exc}")

    # -- typing indicator --------------------------------------------------
    def get_typing_ticket(self) -> str | None:
        cfg = self.config
        cached = load_json(cfg.ticket_file, {})
        if cached.get("ticket") and (
            time.time() - cached.get("fetched_at", 0) < cfg.typing_ticket_ttl
        ):
            return cached["ticket"]
        try:
            ticket = self.client.get_config().get("typing_ticket")
            if ticket:
                save_json(
                    cfg.ticket_file, {"ticket": ticket, "fetched_at": time.time()}
                )
                return ticket
        except Exception as exc:  # noqa: BLE001 - typing is cosmetic
            self.log(f"getconfig failed, sending without typing indicator: {exc}")
        return None

    # -- outbound ----------------------------------------------------------
    def build_item(self, reply: dict, to_user_id: str) -> dict:
        """Turn one outbox reply entry into a sendmessage item_list entry."""
        rtype = reply.get("type")
        if rtype == 1:
            return {"type": 1, "text_item": {"text": reply.get("text", "")}}
        # reply type -> CDN media_type
        media_type = {2: 1, 5: 2, 4: 3, 3: 4}[rtype]
        path = (
            reply.get("image_path")
            or reply.get("video_path")
            or reply.get("file_path")
            or reply.get("voice_path")
        )
        media, cipher_size = upload_media(
            self.config,
            self.client,
            path,
            media_type,
            to_user_id,
            transport=self.transport,
            log=self.log,
        )
        if rtype == 2:
            return {"type": 2, "image_item": {"media": media, "mid_size": cipher_size}}
        if rtype == 5:
            return {"type": 5, "video_item": {"media": media, "video_size": cipher_size}}
        if rtype == 4:
            data = Path(path).read_bytes()
            return {
                "type": 4,
                "file_item": {
                    "media": media,
                    "file_name": reply.get("file_name") or os.path.basename(path),
                    "md5": hashlib.md5(data).hexdigest(),
                    "len": str(len(data)),
                },
            }
        return {
            "type": 3,
            "voice_item": {"media": media, "playtime": reply.get("playtime_ms", 0)},
        }

    def send_outbox(self) -> None:
        """Send every unsent reply in outbox/, enforcing the reply cap."""
        cfg = self.config
        counts = load_json(cfg.counts_file, {})
        if not cfg.outbox_dir.exists():
            return
        for name in sorted(os.listdir(cfg.outbox_dir)):
            if not name.endswith(".json") or name.startswith("."):
                continue
            self._send_one(cfg.outbox_dir / name, name[:-5], counts)

    def _send_one(self, path: Path, mid: str, counts: dict) -> None:
        cfg = self.config
        box = load_json(path, None)
        if not box or box.get("sent") or box.get("capped"):
            return
        cap = cfg.max_replies_per_message
        sent = int(box.get("sent_count") or 0)
        total = counts.get(mid, sent)
        replies = box.get("replies") or []
        if total >= cap:
            box["capped"] = True
            box["cap_reason"] = f"already sent {total} replies for this message (limit {cap})"
            box["sent"] = True
            save_json(path, box)
            self.log(f"outbox {mid}: capped at {cap} replies, not sending more")
            return

        ticket = self.get_typing_ticket()
        if ticket:
            try:
                self.client.send_typing(ticket, 1)
            except Exception as exc:  # noqa: BLE001
                self.log(f"sendtyping(1) failed (ignored): {exc}")
        try:
            failed = False
            while sent < len(replies) and total < cap:
                item = self.build_item(replies[sent], box.get("to_user_id"))
                msg = {
                    "to_user_id": box.get("to_user_id"),
                    # client_id is the server-side dedup key and MUST be
                    # unique per message; a constant id makes the server
                    # silently drop later replies as duplicates.
                    "client_id": f"wx-file-bridge-{mid}-{sent}",
                    "message_type": 2,
                    "message_state": 2,
                    "context_token": box.get("context_token"),
                    "item_list": [item],
                }
                result = self.client.send_message(msg)
                if isinstance(result, dict) and result.get("ret") == -2:
                    box["capped"] = True
                    box["cap_reason"] = "server returned ret=-2 (reply cap refused)"
                    self.log(f"outbox {mid}: server refused with ret=-2, capping")
                    break
                if isinstance(result, dict) and (
                    (result.get("ret") is not None and result.get("ret") != 0)
                    or (result.get("errcode") is not None and result.get("errcode") != 0)
                ):
                    # Rejected: do not count as sent. Leave the box
                    # unsent for retry and record the response so a
                    # silent loss can never happen.
                    failures = int(box.get("send_failures") or 0) + 1
                    box["send_failures"] = failures
                    box["last_send_error"] = result
                    if failures >= 3:
                        box["sent"] = True
                        box["failed"] = True
                        box["fail_reason"] = f"send rejected {failures} times: {result}"
                        self.log(f"outbox {mid}: giving up after {failures} failures")
                    save_json(path, box)
                    self.log(f"outbox {mid}: send failed ({failures}): {result}")
                    failed = True
                    break
                sent += 1
                total += 1
                counts[mid] = total
                save_json(cfg.counts_file, counts)
                box["sent_count"] = sent
                save_json(path, box)
                self.log(f"sent reply {sent}/{len(replies)} for {mid}")
            if total >= cap and sent < len(replies):
                box["capped"] = True
                box["cap_reason"] = (
                    f"reached {cap} replies for this message; "
                    "waiting for a new user message"
                )
                self.log(f"outbox {mid}: reply limit reached, {len(replies) - sent} unsent")
            if box.get("capped"):
                box["sent"] = True
                save_json(path, box)
            elif not failed and sent >= len(replies):
                box["sent"] = True
                save_json(path, box)
        finally:
            if ticket:
                try:
                    self.client.send_typing(ticket, 2)
                except Exception:  # noqa: BLE001
                    pass

    # -- loops -------------------------------------------------------------
    def sender_loop(self) -> None:
        while not self.stop_event.is_set():
            try:
                self.send_outbox()
            except SessionDead:
                raise
            except Exception as exc:  # noqa: BLE001 - keep the loop alive
                self.log(f"sender loop error: {exc}")
            self.stop_event.wait(self.config.sender_interval)

    def receiver_loop(self) -> None:
        cfg = self.config
        cursor = load_json(cfg.cursor_file, {})
        buf = cursor.get("get_updates_buf", "")
        failures = 0
        seen = set(load_json(cfg.seen_file, []))
        while not self.stop_event.is_set():
            try:
                data = self.client.get_updates(buf)
            except SessionDead:
                raise
            except Exception as exc:  # noqa: BLE001 - retry with backoff
                failures += 1
                delay = (
                    cfg.retry_delay_fast if failures <= 2 else cfg.retry_delay_slow
                )
                self.log(
                    f"getupdates failed ({type(exc).__name__}: {exc}), "
                    f"retry in {delay}s"
                )
                self.stop_event.wait(delay)
                continue
            failures = 0
            # Process messages BEFORE advancing the saved cursor. If the
            # process dies mid-batch, the cursor still points at the
            # unprocessed messages and they are re-delivered on restart
            # (message_id dedupe makes re-delivery harmless).
            for msg in data.get("msgs") or []:
                try:
                    self.save_inbound(msg, seen)
                except Exception as exc:  # noqa: BLE001
                    self.log(f"inbound {msg.get('message_id')} failed: {exc}")
            new_buf = data.get("get_updates_buf")
            if new_buf is not None:
                buf = new_buf
            save_json(
                cfg.cursor_file,
                {"get_updates_buf": buf, "sync_buf": data.get("sync_buf")},
            )
