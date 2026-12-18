"""AES cryptography helpers for iLink (AES-128-ECB) and WeCom (AES-256-CBC)."""

from __future__ import annotations

import base64
import re

from cryptography.hazmat.primitives import padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

_HEX_32_RE = re.compile(r"^[0-9a-fA-F]{32}$")
_HEX_64_RE = re.compile(r"^[0-9a-fA-F]{64}$")


def aes_ecb_padded_size(plaintext_size: int) -> int:
    """Compute AES-128-ECB ciphertext size with PKCS#7 padding (16-byte blocks)."""
    if plaintext_size < 0:
        raise ValueError(f"plaintext_size must be non-negative, got {plaintext_size}")
    return ((plaintext_size // 16) + 1) * 16


def aes_ecb_encrypt(plaintext: bytes, key: bytes) -> bytes:
    """Encrypt bytes using AES-128-ECB with PKCS#7 padding."""
    if len(key) != 16:
        raise ValueError(f"AES-128 key must be 16 bytes, got {len(key)}")
    padder = padding.PKCS7(128).padder()
    padded = padder.update(plaintext) + padder.finalize()
    cipher = Cipher(algorithms.AES(key), modes.ECB())
    encryptor = cipher.encryptor()
    return encryptor.update(padded) + encryptor.finalize()


def aes_ecb_decrypt(ciphertext: bytes, key: bytes) -> bytes:
    """Decrypt AES-128-ECB PKCS#7 padded ciphertext."""
    if len(key) != 16:
        raise ValueError(f"AES-128 key must be 16 bytes, got {len(key)}")
    cipher = Cipher(algorithms.AES(key), modes.ECB())
    decryptor = cipher.decryptor()
    padded = decryptor.update(ciphertext) + decryptor.finalize()
    unpadder = padding.PKCS7(128).unpadder()
    return unpadder.update(padded) + unpadder.finalize()


def parse_cdn_aes_key(aes_key_b64: str) -> bytes:
    """Parse CDNMedia.aes_key into a raw 16-byte AES key.

    Supports both wild encodings seen in Tencent iLink:
      1. base64(raw 16 bytes) -> 16 decoded bytes
      2. base64(32-char ASCII hex string) -> 32 ASCII hex bytes -> 16 raw bytes
    """
    if not aes_key_b64 or not isinstance(aes_key_b64, str):
        raise ValueError("aes_key must be a non-empty base64 string")
    decoded = base64.b64decode(aes_key_b64.strip())
    if len(decoded) == 16:
        return decoded
    if len(decoded) == 32:
        ascii_hex = decoded.decode("ascii", errors="strict")
        if _HEX_32_RE.match(ascii_hex):
            return bytes.fromhex(ascii_hex)
    raise ValueError(
        f"aes_key must decode to 16 raw bytes or 32-char hex string, got {len(decoded)} bytes"
    )


def parse_wecom_aes_key(aeskey: str) -> bytes:
    """Parse a WeCom long-connection media ``aeskey`` into a raw 32-byte AES-256 key.

    The official docs describe AES-256-CBC with IV = first 16 bytes of the key, but
    do not pin down the text encoding of ``aeskey``. We accept:
      1. 64-char hex string -> 32 raw bytes
      2. base64(raw 32 bytes) (standard or URL-safe, padding optional)
    """
    raw = (aeskey or "").strip()
    if not raw:
        raise ValueError("aeskey must be a non-empty string")
    if _HEX_64_RE.match(raw):
        return bytes.fromhex(raw)

    padded = raw + "=" * (-len(raw) % 4)
    for decoder in (base64.b64decode, base64.urlsafe_b64decode):
        try:
            decoded = decoder(padded)
        except Exception:
            continue
        if len(decoded) == 32:
            return decoded
    raise ValueError("aeskey must be 64-char hex or base64 encoding of 32 raw bytes")


def aes_256_cbc_decrypt(ciphertext: bytes, key: bytes) -> bytes:
    """Decrypt WeCom media using AES-256-CBC, IV=key[:16], PKCS#7 padding."""
    if len(key) != 32:
        raise ValueError(f"AES-256 key must be 32 bytes, got {len(key)}")
    if len(ciphertext) % 16 != 0:
        raise ValueError(f"AES-CBC ciphertext length must be a multiple of 16, got {len(ciphertext)}")

    cipher = Cipher(algorithms.AES(key), modes.CBC(key[:16]))
    decryptor = cipher.decryptor()
    padded = decryptor.update(ciphertext) + decryptor.finalize()
    if not padded:
        return b""

    pad_len = padded[-1]
    # Official docs pad to a 32-byte boundary (PKCS#7 with 256-bit block); accept
    # any valid PKCS#7 pad length up to 32 as well as standard 16-byte padding.
    if pad_len < 1 or pad_len > 32 or pad_len > len(padded):
        raise ValueError("invalid PKCS#7 padding")
    if padded[-pad_len:] != bytes([pad_len]) * pad_len:
        raise ValueError("invalid PKCS#7 padding")
    return padded[:-pad_len]
