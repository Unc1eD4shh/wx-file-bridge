# wx-file-bridge

**Unofficial project. Not affiliated with, endorsed by, or sponsored by
Tencent or WeChat.**

Model-agnostic, file-based WeChat iLink Bot bridge — connect any AI
agent or script via local JSON `inbox/`/`outbox/`.

Most WeChat bot bridges are SDKs (write code against callbacks) or
gateways bound to one agent framework. This one is neither: it is a
filesystem spool. The bridge writes each inbound message to
`inbox/<message_id>.json`; your agent — any language, any framework, a
cron job, a shell script — reads it, and drops replies into
`outbox/<message_id>.json`. If it can read and write JSON files, it can
talk to WeChat through this bridge.

## Protocol boundaries (by design)

The iLink Bot protocol this builds on is Tencent's official channel
for personal AI assistants (the same one behind ClawBot), published as
the MIT-licensed `@tencent-weixin/openclaw-weixin` package; this
project reimplements that wire format (see [NOTICE](NOTICE)). Its
limits are structural, and this bridge does not work around them:

- **Personal 1:1 only.** Each WeChat account can create one bot,
  bound exclusively to the account that scans the QR code.
- **Passive replies only.** The bot can only reply to messages the
  bound account sends it, carrying the `context_token` from the
  inbound message. It cannot start a conversation, message other
  people, or join group chats.
- **Reply cap.** At most 10 replies per inbound message; the service
  refuses the 11th (`ret=-2`). The bridge enforces the same cap
  locally and marks capped boxes instead of retrying forever.
- No anti-risk-control logic, no impersonation of official clients:
  the bridge identifies itself as `wx-file-bridge` (configurable
  via `ILINK_BOT_AGENT`, use your own name).

Use it for a personal assistant on your own account. Mass messaging,
marketing, multi-tenant hosting, and group automation are out of
scope and against the spirit (and likely the terms) of the channel.

## Install

Not on PyPI yet — install from a clone:

```bash
git clone https://github.com/Unc1eD4shh/wx-file-bridge.git
cd wx-file-bridge
pip install -e .          # core
pip install -e ".[qr]"    # + in-terminal QR rendering
```

Requires Python 3.10+. The only runtime dependency is `pycryptodome`
(media is AES-128-ECB encrypted on the WeChat CDN).

## Quick start

```bash
# 1. Bind your WeChat account (scan the QR code with WeChat)
wx-file-bridge login

# 2. Run the bridge
wx-file-bridge run

# 3. Check state any time
wx-file-bridge status
```

Runtime files live under `./ilink-data/` by default (override with
`--data-dir` or `ILINK_DATA_DIR`; see
[config.example.env](config.example.env) for every knob):

```
ilink-data/
  state/        session.json (bot token, mode 600), cursors, counters
  inbox/        inbound messages, one JSON file each
  outbox/       reply files your agent writes
  attachments/  decrypted media, grouped by message_id
  logs/         bridge.log
```

**Never commit the data directory.** It contains your bot token and
your message history. The shipped `.gitignore` already excludes it;
keep it that way in your own repos.

## The file protocol

### Inbound: `inbox/<message_id>.json`

Written atomically by the bridge when the bound account sends a
message. It is the raw iLink message plus bridge-added fields:

```json
{
  "message_id": "1234567890",
  "message_type": 1,
  "from_user_id": "<bound user>@im.wechat",
  "to_user_id": "<bot>@im.bot",
  "context_token": "<opaque token; copy into your reply>",
  "item_list": [
    {"type": 1, "text_item": {"text": "hello"}}
  ],
  "processed": false,
  "attachments": ["ilink-data/attachments/1234567890/image_0.jpg"],
  "voice_text": "transcription, when the message was voice"
}
```

Item types: `1` text, `2` image, `3` voice, `4` file, `5` video.
Media is downloaded and decrypted into `attachments/<message_id>/`
before the inbox file appears; `attachments` lists the local paths.
Voice messages carry the server transcription in `voice_text` when
available.

`state/pending.json` holds the list of message ids not yet marked
processed. Your agent's bookkeeping convention:

1. Read `state/pending.json` (or watch `inbox/` for new files).
2. Handle the message, write the reply file (below).
3. Mark it done: set `"processed": true` in the inbox file **and**
   remove the id from `pending.json` — or move the inbox file into
   `inbox/done/`. Either works; the bridge only writes inbox files,
   it never rewrites them, and dedupes by `message_id` so a message
   is never delivered twice.

### Outbound: `outbox/<message_id>.json`

Your agent writes one file per inbound message it replies to, named
with the same `message_id`. **Write atomically** (temp file +
`os.replace`) so the bridge never reads a half-written file:

```json
{
  "to_user_id": "<bound user>@im.wechat",
  "context_token": "<copied from the inbox file>",
  "replies": [
    {"type": 1, "text": "hi back"},
    {"type": 2, "image_path": "/abs/path/to/pic.jpg"},
    {"type": 4, "file_path": "/abs/path/to/report.pdf", "file_name": "report.pdf"},
    {"type": 5, "video_path": "/abs/path/to/clip.mp4"},
    {"type": 3, "voice_path": "/abs/path/to/voice.silk", "playtime_ms": 3000}
  ],
  "sent_count": 0,
  "sent": false
}
```

The bridge scans `outbox/` every few seconds and sends replies in
order, updating the file in place as it goes:

- `sent_count` — how many replies have been delivered.
- `sent: true` — finished (all sent, capped, or given up).
- `capped: true` + `cap_reason` — the 10-reply cap was hit, locally
  or via server `ret=-2`; remaining replies are not sent. Wait for
  the user's next message and reply under its id instead.
- `send_failures` / `last_send_error` — a rejected send is recorded,
  never silently dropped; after 3 rejections the box is marked
  `failed: true` and left for you to inspect.

A typing indicator is shown around each send batch when the service
provides a typing ticket.

### Minimal agent example (Python, stdlib only)

```python
import json, os, time
from pathlib import Path

DATA = Path("ilink-data")

def atomic_write(path, obj):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(obj, ensure_ascii=False))
    os.replace(tmp, path)

while True:
    pending = json.loads((DATA / "state/pending.json").read_text() or "[]")
    for mid in list(pending):
        msg = json.loads((DATA / f"inbox/{mid}.json").read_text())
        text = "".join(
            item["text_item"]["text"]
            for item in msg.get("item_list", [])
            if item.get("type") == 1
        )
        atomic_write(DATA / f"outbox/{mid}.json", {
            "to_user_id": msg["from_user_id"],
            "context_token": msg["context_token"],
            "replies": [{"type": 1, "text": f"echo: {text}"}],
            "sent_count": 0,
            "sent": False,
        })
        msg["processed"] = True
        atomic_write(DATA / f"inbox/{mid}.json", msg)
        pending.remove(mid)
        atomic_write(DATA / "state/pending.json", pending)
    time.sleep(2)
```

Swap the echo for your model call and you have a WeChat assistant.

## Configuration

Environment variables or CLI flags; see
[config.example.env](config.example.env). Highlights: `ILINK_DATA_DIR`,
`ILINK_BOT_AGENT`, `ILINK_POLL_TIMEOUT`, `ILINK_RETRY_DELAY_FAST/SLOW`,
`ILINK_SENDER_INTERVAL`, `ILINK_MAX_REPLIES`.

## Session lifecycle

- `login` binds by QR scan and stores the session in
  `state/session.json` (mode 600). The token never appears in logs.
- If the service reports the binding dead (`errcode -14`), the bridge
  stops, writes `state/session_dead.flag`, and exits with code 3.
  Restarting will not help; run `login` again to rebind.
- The receive cursor is saved only after a batch is processed, so a
  crash mid-batch re-delivers rather than loses messages (dedupe by
  `message_id` makes re-delivery harmless).

## Security notes

- **Treat the data directory as secrets.** `state/session.json` holds
  a live bot token; `inbox/`/`outbox/` hold your conversations and
  `context_token`s. The bridge creates `state/` with mode 700 where
  the OS allows (Unix permission bits; on Windows, manage the
directory ACL yourself); keep the whole tree private and out of git.
- **Prompt injection is real.** Inbound messages are untrusted input
  to whatever agent reads the inbox. Do not wire a high-privilege
  local agent (shell, files, payments) directly to inbound text
  without your own guardrails and confirmation steps. The 1:1 binding
  means only your own account can message the bot — but a compromised
  or borrowed phone is still your account.
- Media file names from senders are sanitised before writing to
  `attachments/`.

## Development

```bash
pip install -e ".[dev]"
ruff check .
pytest -q        # fully offline; the transport is mocked
```

## License

MIT. Protocol wire format follows Tencent's MIT-licensed
`@tencent-weixin/openclaw-weixin`; see [NOTICE](NOTICE).
