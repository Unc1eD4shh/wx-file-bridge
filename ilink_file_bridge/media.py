"""Media upload/download for the iLink CDN.

Media travels AES-128-ECB encrypted (PKCS7 padding) through the WeChat
CDN. Upload: ask the API for an upload URL, POST the ciphertext, read
the ``x-encrypted-param`` response header. Download: fetch ciphertext
and decrypt with the key carried in the message.
"""

from __future__ import annotations

import base64
import hashlib
import secrets
import time
import urllib.parse
from collections.abc import Callable
from pathlib import Path

from Crypto.Cipher import AES

from .client import ILinkClient, ILinkError, Transport, _urllib_transport
from .config import Config

# -- AES-128-ECB with PKCS7 -------------------------------------------------

def pkcs7_pad(data: bytes) -> bytes:
    pad = 16 - (len(data) % 16)
    return data + bytes([pad]) * pad


def pkcs7_unpad(data: bytes) -> bytes:
    if not data:
        raise ValueError("empty plaintext")
    pad = data[-1]
    if pad < 1 or pad > 16 or data[-pad:] != bytes([pad]) * pad:
        raise ValueError("bad PKCS7 padding")
    return data[:-pad]


def aes_encrypt(key: bytes, data: bytes) -> bytes:
    return AES.new(key, AES.MODE_ECB).encrypt(pkcs7_pad(data))


def aes_decrypt(key: bytes, data: bytes) -> bytes:
    return pkcs7_unpad(AES.new(key, AES.MODE_ECB).decrypt(data))


def decode_aes_key(aes_key_b64: str) -> bytes:
    """``aes_key`` is base64 of either 16 raw bytes or a 32-char hex string."""
    raw = base64.b64decode(aes_key_b64)
    if len(raw) == 16:
        return raw
    if len(raw) == 32:
        return bytes.fromhex(raw.decode("ascii"))
    raise ValueError(f"unexpected aes key length {len(raw)}")


def parse_media_key(media: dict) -> bytes:
    aes_key = media.get("aes_key") or media.get("aeskey")
    if not aes_key:
        raise ILinkError("media has no aes key, cannot decrypt")
    if len(aes_key) == 32 and all(
        char in "0123456789abcdefABCDEF" for char in aes_key
    ):
        return bytes.fromhex(aes_key)  # plain hex string
    return decode_aes_key(aes_key)


def guess_ext(data: bytes) -> str:
    if data[:3] == b"\xff\xd8\xff":
        return ".jpg"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return ".png"
    if data[4:8] == b"ftyp":
        return ".mp4"
    if data[:4] == b"GIF8":
        return ".gif"
    return ".bin"


# -- upload / download --------------------------------------------------------

def upload_media(
    config: Config,
    client: ILinkClient,
    local_path: str | Path,
    media_type: int,
    to_user_id: str,
    transport: Transport | None = None,
    log: Callable[[str], None] = lambda _msg: None,
    sleep: Callable[[float], None] = time.sleep,
) -> tuple[dict, int]:
    """Encrypt + upload a local file. Returns (CDNMedia dict, cipher size).

    media_type: 1=image, 2=video, 3=file, 4=voice (CDN numbering).
    """
    transport = transport or _urllib_transport
    plain = Path(local_path).read_bytes()
    key = secrets.token_bytes(16)
    cipher = aes_encrypt(key, plain)
    filekey = secrets.token_hex(16)
    info = client.get_upload_url(
        {
            "filekey": filekey,
            "media_type": media_type,
            "to_user_id": to_user_id,
            "rawsize": len(plain),
            "rawfilemd5": hashlib.md5(plain).hexdigest(),
            "filesize": len(cipher),
            "no_need_thumb": True,
            "aeskey": key.hex(),
        }
    )
    upload_url = info.get("upload_full_url")
    if not upload_url:
        param = info.get("upload_param")
        upload_url = (
            f"{config.cdn_base}/upload?encrypted_query_param="
            f"{urllib.parse.quote(param)}&filekey={filekey}"
        )
    headers = {"Content-Type": "application/octet-stream"}
    last_error: Exception | None = None
    for attempt in range(3):
        status, resp_headers, _raw = transport(
            "POST", upload_url, cipher, headers, 30
        )
        if status < 400:
            enc_param = resp_headers.get("x-encrypted-param") or resp_headers.get(
                "X-Encrypted-Param"
            )
            if not enc_param:
                raise ILinkError("CDN upload: no x-encrypted-param in response")
            return (
                {
                    "encrypt_query_param": enc_param,
                    "aes_key": base64.b64encode(key).decode(),
                    "encrypt_type": 1,
                },
                len(cipher),
            )
        err = resp_headers.get("x-error-message", f"HTTP {status}")
        if 400 <= status < 500:
            raise ILinkError(f"CDN upload failed: {err}")
        last_error = ILinkError(f"CDN upload failed: {err}")
        log(f"CDN upload attempt {attempt + 1} failed ({err}), retrying")
        sleep(2)
    raise ILinkError("CDN upload failed after 3 attempts") from last_error


def download_media(
    config: Config,
    media: dict,
    dest_path: str | Path,
    transport: Transport | None = None,
) -> int:
    """Download ciphertext from the CDN and AES-decrypt it to dest_path."""
    transport = transport or _urllib_transport
    url = media.get("full_url")
    if not url:
        param = media.get("encrypt_query_param")
        url = (
            f"{config.cdn_base}/download?encrypted_query_param="
            f"{urllib.parse.quote(param)}"
        )
    status, _headers, cipher = transport("GET", url, None, {}, 60)
    if status >= 400:
        raise ILinkError(f"CDN download failed: HTTP {status}")
    plain = aes_decrypt(parse_media_key(media), cipher)
    Path(dest_path).write_bytes(plain)
    return len(plain)
