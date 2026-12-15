"""Offline tests: every network call goes through a fake transport."""

import base64
import json

import pytest

from ilink_file_bridge.client import (
    ILinkClient,
    ILinkError,
    SessionDead,
    fetch_qrcode,
    wait_for_login,
)
from ilink_file_bridge.config import Config
from ilink_file_bridge.media import (
    aes_decrypt,
    aes_encrypt,
    decode_aes_key,
    download_media,
    upload_media,
)
from ilink_file_bridge.spool import Bridge, load_json, save_json, text_of

SESSION = {
    "bot_token": "test-token",
    "ilink_bot_id": "bot@im.bot",
    "ilink_user_id": "user@im.wechat",
    "baseurl": "https://example.invalid",
}


class FakeTransport:
    """Records requests and answers from a scripted route table."""

    def __init__(self):
        self.requests = []
        self.routes = {}

    def add(self, path_suffix, response, status=200, headers=None):
        self.routes[path_suffix] = (status, headers or {}, response)
        return self

    def __call__(self, method, url, body, headers, timeout):
        self.requests.append(
            {"method": method, "url": url, "body": body, "headers": headers}
        )
        for suffix, (status, resp_headers, response) in self.routes.items():
            if url.endswith(suffix) or suffix in url:
                if isinstance(response, (dict, list)):
                    raw = json.dumps(response).encode()
                elif isinstance(response, bytes):
                    raw = response
                else:
                    raw = str(response).encode()
                return status, resp_headers, raw
        return 404, {}, b"not found"

    def bodies_for(self, path_suffix):
        out = []
        for req in self.requests:
            if path_suffix in req["url"] and req["body"]:
                out.append(json.loads(req["body"].decode()))
        return out


@pytest.fixture()
def config(tmp_path):
    cfg = Config(data_dir=tmp_path / "data")
    cfg.ensure_dirs()
    return cfg


@pytest.fixture()
def transport():
    return FakeTransport()


@pytest.fixture()
def bridge(config, transport):
    client = ILinkClient(config, SESSION, transport=transport)
    return Bridge(config, client, transport=transport)


def inbound(mid="1001", text="hello", **overrides):
    msg = {
        "message_id": mid,
        "message_type": 1,
        "from_user_id": "user@im.wechat",
        "to_user_id": "bot@im.bot",
        "context_token": "ctx-abc",
        "item_list": [{"type": 1, "text_item": {"text": text}}],
    }
    msg.update(overrides)
    return msg


# -- crypto -------------------------------------------------------------------

def test_aes_roundtrip():
    key = bytes(range(16))
    for plain in (b"", b"a", b"0123456789abcdef", b"x" * 100):
        assert aes_decrypt(key, aes_encrypt(key, plain)) == plain


def test_decode_aes_key_raw_and_hex():
    key = bytes(range(16))
    assert decode_aes_key(base64.b64encode(key).decode()) == key
    hex_b64 = base64.b64encode(key.hex().encode()).decode()
    assert decode_aes_key(hex_b64) == key
    with pytest.raises(ValueError):
        decode_aes_key(base64.b64encode(b"short").decode())


# -- atomic json ----------------------------------------------------------------

def test_save_json_atomic_no_tmp_left(tmp_path):
    path = tmp_path / "sub" / "x.json"
    save_json(path, {"a": 1})
    assert load_json(path, None) == {"a": 1}
    assert list(path.parent.glob("*.tmp")) == []


# -- client ---------------------------------------------------------------------

def test_get_updates_sends_cursor_and_user_agent(config, transport):
    transport.add(
        "/ilink/bot/getupdates", {"msgs": [], "get_updates_buf": "buf2"}
    )
    client = ILinkClient(config, SESSION, transport=transport)
    data = client.get_updates("buf1")
    assert data["get_updates_buf"] == "buf2"
    body = transport.bodies_for("getupdates")[0]
    assert body["get_updates_buf"] == "buf1"
    assert "bot_agent" not in body["base_info"]
    headers = transport.requests[0]["headers"]
    assert headers["Authorization"] == "Bearer test-token"


def test_session_dead_errcode(config, transport):
    transport.add("/ilink/bot/getupdates", {"errcode": -14})
    client = ILinkClient(config, SESSION, transport=transport)
    with pytest.raises(SessionDead):
        client.get_updates("")


def test_qr_login_flow(config, transport):
    transport.add(
        "/ilink/bot/get_bot_qrcode",
        {"qrcode": "qr-key", "qrcode_img_content": "https://example.invalid/qr"},
    )
    qr = fetch_qrcode(config, transport=transport)
    assert qr["qrcode"] == "qr-key"

    calls = {"n": 0}

    def flaky(method, url, body, headers, timeout):
        calls["n"] += 1
        if calls["n"] == 1:
            return 200, {}, json.dumps({"status": "scaned"}).encode()
        return 200, {}, json.dumps(
            {
                "bot_token": "tok",
                "ilink_bot_id": "b@im.bot",
                "ilink_user_id": "u@im.wechat",
                "baseurl": "https://example.invalid",
            }
        ).encode()

    session = wait_for_login(
        config, "qr-key", transport=flaky, sleep=lambda _s: None
    )
    assert session["bot_token"] == "tok"
    assert session["ilink_user_id"] == "u@im.wechat"


def test_qr_login_expired(config):
    def expired(method, url, body, headers, timeout):
        return 200, {}, json.dumps({"status": "expired"}).encode()

    with pytest.raises(ILinkError, match="expired"):
        wait_for_login(config, "qr", transport=expired, sleep=lambda _s: None)


# -- inbound spool ----------------------------------------------------------------

def test_save_inbound_and_dedupe(bridge, config):
    seen = set()
    assert bridge.save_inbound(inbound(), seen) is True
    assert bridge.save_inbound(inbound(), seen) is False  # duplicate id
    saved = load_json(config.inbox_dir / "1001.json", None)
    assert saved["processed"] is False
    assert text_of(saved) == "hello"
    assert load_json(config.pending_file, []) == ["1001"]


def test_save_inbound_skips_group_and_strangers(bridge):
    seen = set()
    assert bridge.save_inbound(inbound(mid="1", group_id="g1"), seen) is False
    assert (
        bridge.save_inbound(inbound(mid="2", from_user_id="other@im.wechat"), seen)
        is False
    )
    assert bridge.save_inbound(inbound(mid="3", message_type=2), seen) is False


def test_save_inbound_downloads_and_decrypts_image(bridge, config, transport):
    key = bytes(range(16))
    cipher = aes_encrypt(key, b"\xff\xd8\xff" + b"jpegdata")
    transport.add("/download", cipher)
    msg = inbound(
        mid="2002",
        item_list=[
            {
                "type": 2,
                "image_item": {
                    "media": {
                        "encrypt_query_param": "p",
                        "aes_key": base64.b64encode(key).decode(),
                    }
                },
            }
        ],
    )
    assert bridge.save_inbound(msg, set()) is True
    saved = load_json(config.inbox_dir / "2002.json", None)
    attachments = saved["attachments"]
    assert len(attachments) == 1
    assert attachments[0].endswith(".jpg")
    with open(attachments[0], "rb") as handle:
        assert handle.read() == b"\xff\xd8\xff" + b"jpegdata"


def test_voice_transcription_saved(bridge, config):
    msg = inbound(
        mid="3003",
        item_list=[{"type": 3, "voice_item": {"text": "transcribed words"}}],
    )
    assert bridge.save_inbound(msg, set()) is True
    saved = load_json(config.inbox_dir / "3003.json", None)
    assert saved["voice_text"] == "transcribed words"


# -- outbound spool -----------------------------------------------------------------

def write_outbox(config, mid, replies, **extra):
    box = {
        "to_user_id": "user@im.wechat",
        "context_token": "ctx-abc",
        "replies": replies,
        "sent_count": 0,
        "sent": False,
    }
    box.update(extra)
    save_json(config.outbox_dir / f"{mid}.json", box)
    return config.outbox_dir / f"{mid}.json"


def test_send_text_reply(bridge, config, transport):
    transport.add("/ilink/bot/getconfig", {"typing_ticket": "ticket-1"})
    transport.add("/ilink/bot/sendtyping", {"ret": 0})
    transport.add("/ilink/bot/sendmessage", {})
    path = write_outbox(config, "1001", [{"type": 1, "text": "hi back"}])
    bridge.send_outbox()
    box = load_json(path, None)
    assert box["sent"] is True
    assert box["sent_count"] == 1
    sent = transport.bodies_for("sendmessage")[0]["msg"]
    assert sent["context_token"] == "ctx-abc"
    assert sent["client_id"] == "wx-file-bridge-1001-0"
    assert sent["item_list"][0]["text_item"]["text"] == "hi back"


def test_reply_cap_local(bridge, config, transport):
    transport.add("/ilink/bot/getconfig", {"typing_ticket": "t"})
    transport.add("/ilink/bot/sendtyping", {"ret": 0})
    transport.add("/ilink/bot/sendmessage", {})
    replies = [{"type": 1, "text": f"r{i}"} for i in range(12)]
    path = write_outbox(config, "1001", replies)
    bridge.send_outbox()
    box = load_json(path, None)
    assert box["sent_count"] == 10
    assert box["capped"] is True
    assert len(transport.bodies_for("sendmessage")) == 10


def test_server_ret_minus2_caps(bridge, config, transport):
    transport.add("/ilink/bot/getconfig", {"typing_ticket": "t"})
    transport.add("/ilink/bot/sendtyping", {"ret": 0})
    transport.add("/ilink/bot/sendmessage", {"ret": -2})
    path = write_outbox(config, "1001", [{"type": 1, "text": "x"}])
    bridge.send_outbox()
    box = load_json(path, None)
    assert box["capped"] is True
    assert box["sent_count"] == 0


def test_send_rejection_retries_then_gives_up(bridge, config, transport):
    transport.add("/ilink/bot/getconfig", {"typing_ticket": "t"})
    transport.add("/ilink/bot/sendtyping", {"ret": 0})
    transport.add("/ilink/bot/sendmessage", {"ret": 1, "errmsg": "nope"})
    path = write_outbox(config, "1001", [{"type": 1, "text": "x"}])
    for _ in range(3):
        bridge.send_outbox()
    box = load_json(path, None)
    assert box["sent"] is True
    assert box["failed"] is True
    assert box["send_failures"] == 3
    assert box["sent_count"] == 0


def test_already_sent_box_ignored(bridge, config, transport):
    transport.add("/ilink/bot/sendmessage", {})
    write_outbox(config, "1001", [{"type": 1, "text": "x"}], sent=True)
    bridge.send_outbox()
    assert transport.bodies_for("sendmessage") == []


# -- media upload ---------------------------------------------------------------------

def test_upload_media_roundtrip(config, transport, tmp_path):
    transport.add(
        "/ilink/bot/getuploadurl",
        {"upload_full_url": "https://example.invalid/upload"},
    )
    transport.add(
        "/upload", b"", headers={"x-encrypted-param": "enc-param"}
    )
    client = ILinkClient(config, SESSION, transport=transport)
    local = tmp_path / "pic.jpg"
    local.write_bytes(b"\xff\xd8\xffdata")
    media, cipher_size = upload_media(
        config, client, local, 1, "user@im.wechat", transport=transport
    )
    assert media["encrypt_query_param"] == "enc-param"
    assert cipher_size % 16 == 0
    # The uploaded ciphertext decrypts with the advertised key.
    upload_req = [r for r in transport.requests if r["url"].endswith("/upload")][0]
    key = decode_aes_key(media["aes_key"])
    assert aes_decrypt(key, upload_req["body"]) == b"\xff\xd8\xffdata"


def test_download_media(config, transport, tmp_path):
    key = bytes(range(16))
    transport.add("/download", aes_encrypt(key, b"file-bytes"))
    dest = tmp_path / "out.bin"
    size = download_media(
        config,
        {
            "encrypt_query_param": "p",
            "aes_key": base64.b64encode(key).decode(),
        },
        dest,
        transport=transport,
    )
    assert size == len(b"file-bytes")
    assert dest.read_bytes() == b"file-bytes"


# -- config ----------------------------------------------------------------------------

def test_config_env_overrides(monkeypatch, tmp_path):
    monkeypatch.setenv("ILINK_DATA_DIR", str(tmp_path / "elsewhere"))
    monkeypatch.setenv("ILINK_POLL_TIMEOUT", "55")
    monkeypatch.setenv("ILINK_BOT_AGENT", "my-agent")
    cfg = Config()
    assert cfg.data_dir == tmp_path / "elsewhere"
    assert cfg.poll_timeout == 55.0
    assert cfg.bot_agent == "my-agent"
    assert cfg.session_file == tmp_path / "elsewhere" / "state" / "session.json"
