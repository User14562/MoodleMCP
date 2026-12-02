"""Device-bound encryption for the locally stored web-service token (wstoken).

The wstoken stored in ``~/.moodle_mcp_wstoken.json`` is a password equivalent,
so it is encrypted at rest with a key derived from this device's MAC address.
Copying the file to another machine makes it unreadable there (the MAC does
not match), while the same device can always decrypt it again.

Key derivation:  SHA-256("moodle-mcp/wstoken/v1|" + normalized MAC)

Cipher: AES-256-GCM when the optional ``cryptography`` package is installed
(preferred, authenticated encryption). Without it a stdlib fallback is used:
a SHA-256 counter-mode keystream for confidentiality plus an HMAC-SHA-256 tag
(encrypt-then-MAC). Both schemes are bound to the MAC via the key and the
AAD/MAC of the MAC address.

Legacy plaintext files ({"base_url": ..., "wstoken": ...}) are still read and
are re-encrypted automatically on the next save.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import os
import re
import subprocess
import sys
import uuid

_KDF_LABEL = b"moodle-mcp/wstoken/v1|"
_NONCE_BYTES = 12          # 96-bit nonce, fine for AES-GCM
_FALLBACK_NONCE_BYTES = 16


class TokenDecryptionError(RuntimeError):
    """The stored token cannot be decrypted on this device (wrong MAC, tampered)."""


def _normalize_mac(raw: str) -> str:
    return re.sub(r"[^0-9A-Fa-f]", "", raw or "").upper()


def _mac_from_getmac() -> str:
    """Windows: parse the first real MAC from `getmac /fo csv /nh`."""
    try:
        out = subprocess.run(
            ["getmac", "/fo", "csv", "/nh"],
            capture_output=True, text=True, timeout=10,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return ""
    for line in out.splitlines():
        match = re.search(r'"?([0-9A-Fa-f]{2}(?:-[0-9A-Fa-f]{2}){5})"?', line)
        if match:
            mac = _normalize_mac(match.group(1))
            if mac and mac != "000000000000":
                return mac
    return ""


def _mac_from_ip_link() -> str:
    """Linux: first non-loopback MAC from /sys/class/net or `ip -o link`."""
    try:
        for entry in sorted(os.listdir("/sys/class/net")):
            if entry == "lo":
                continue
            try:
                with open(f"/sys/class/net/{entry}/address", "r", encoding="ascii") as fh:
                    mac = _normalize_mac(fh.read().strip())
                if mac and mac != "000000000000":
                    return mac
            except OSError:
                continue
    except OSError:
        pass
    try:
        out = subprocess.run(["ip", "-o", "link"], capture_output=True, text=True,
                             timeout=10).stdout
        for line in out.splitlines():
            if "LOOPBACK" in line:
                continue
            match = re.search(r"link/ether\s+([0-9a-fA-F:]{17})", line)
            if match:
                mac = _normalize_mac(match.group(1))
                if mac and mac != "000000000000":
                    return mac
    except (OSError, subprocess.SubprocessError):
        pass
    return ""


def _mac_from_networksetup() -> str:
    """macOS: first MAC from `networksetup -listallhardwareports`."""
    try:
        out = subprocess.run(
            ["networksetup", "-listallhardwareports"],
            capture_output=True, text=True, timeout=15,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return ""
    match = re.search(r"MAC Address:\s*([0-9a-fA-F:]{17})", out)
    if match:
        return _normalize_mac(match.group(1))
    return ""


def device_mac() -> str:
    """Best-effort MAC address of this device (normalized upper hex, no separators).

    Tries the OS-specific sources first (getmac on Windows, /sys/class/net +
    `ip link` on Linux, networksetup on macOS) and falls back to uuid.getnode().
    """
    if sys.platform == "win32":
        mac = _mac_from_getmac()
    elif sys.platform == "darwin":
        mac = _mac_from_networksetup()
    else:
        mac = _mac_from_ip_link()
    if not mac:
        mac = _normalize_mac(f"{uuid.getnode():012x}")
    return mac


def _derive_key(mac: str) -> bytes:
    return hashlib.sha256(_KDF_LABEL + mac.encode("ascii")).digest()


def _b64e(raw: bytes) -> str:
    return base64.b64encode(raw).decode("ascii")


def _b64d(text: str) -> bytes:
    return base64.b64decode(text.encode("ascii"))


def _aes_gcm_available() -> bool:
    try:
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM  # noqa: F401
        return True
    except ImportError:
        return False


def encrypt_secret(plaintext: str, mac: str | None = None) -> dict:
    """Encrypt a secret with the device-MAC-derived key.

    Returns a JSON-serializable dict with scheme/nonce/tag/ciphertext."""
    mac = mac or device_mac()
    key = _derive_key(mac)
    data = plaintext.encode("utf-8")
    if _aes_gcm_available():
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
        nonce = os.urandom(_NONCE_BYTES)
        # Bind the ciphertext to the MAC as additional authenticated data.
        ct = AESGCM(key).encrypt(nonce, data, mac.encode("ascii"))
        return {
            "scheme": "aes-256-gcm",
            "nonce": _b64e(nonce),
            "ct": _b64e(ct),   # AESGCM appends the 16-byte tag to the ciphertext
        }
    # Stdlib fallback: SHA-256 counter keystream + HMAC-SHA-256 (encrypt-then-MAC).
    nonce = os.urandom(_FALLBACK_NONCE_BYTES)
    keystream = bytearray()
    counter = 0
    while len(keystream) < len(data):
        keystream.extend(hashlib.sha256(
            key + nonce + counter.to_bytes(8, "big")).digest())
        counter += 1
    ct = bytes(b ^ k for b, k in zip(data, keystream))
    tag = hmac.new(key, nonce + ct + mac.encode("ascii"), hashlib.sha256).digest()
    return {
        "scheme": "sha256-ctr+hmac",
        "nonce": _b64e(nonce),
        "tag": _b64e(tag),
        "ct": _b64e(ct),
    }


def decrypt_secret(payload: dict, mac: str | None = None) -> str:
    """Decrypt a payload produced by :func:`encrypt_secret` on this device.

    Raises TokenDecryptionError when the MAC differs or the data was tampered with.
    """
    mac = mac or device_mac()
    key = _derive_key(mac)
    scheme = str(payload.get("scheme") or "")
    try:
        nonce = _b64d(str(payload["nonce"]))
        ct = _b64d(str(payload["ct"]))
    except (KeyError, ValueError) as exc:
        raise TokenDecryptionError("Stored token payload is malformed.") from exc
    if scheme == "aes-256-gcm":
        if not _aes_gcm_available():
            raise TokenDecryptionError(
                "Stored token uses AES-256-GCM but the 'cryptography' package is "
                "not installed on this device.")
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
        try:
            data = AESGCM(key).decrypt(nonce, ct, mac.encode("ascii"))
        except Exception as exc:
            raise TokenDecryptionError(
                "Stored token cannot be decrypted on this device (different MAC "
                "address or corrupted file).") from exc
        return data.decode("utf-8")
    if scheme == "sha256-ctr+hmac":
        try:
            tag = _b64d(str(payload["tag"]))
        except (KeyError, ValueError) as exc:
            raise TokenDecryptionError("Stored token payload is malformed.") from exc
        expected = hmac.new(key, nonce + ct + mac.encode("ascii"), hashlib.sha256).digest()
        if not hmac.compare_digest(tag, expected):
            raise TokenDecryptionError(
                "Stored token cannot be decrypted on this device (different MAC "
                "address or corrupted file).")
        keystream = bytearray()
        counter = 0
        while len(keystream) < len(ct):
            keystream.extend(hashlib.sha256(
                key + nonce + counter.to_bytes(8, "big")).digest())
            counter += 1
        return bytes(b ^ k for b, k in zip(ct, keystream)).decode("utf-8")
    raise TokenDecryptionError(f"Unknown encryption scheme '{scheme}'.")


def seal_token_store(token: str, base_url: str) -> dict:
    """Build the JSON-serializable token-store file content (encrypted token)."""
    payload = encrypt_secret(token)
    payload["v"] = 2
    payload["kdf"] = "sha256-device-mac"
    payload["mac_hint"] = device_mac()[:6] + "…"   # not secret, aids debugging
    payload["base_url"] = base_url
    return payload


def open_token_store(data) -> tuple[str, str]:
    """Read a token-store file (dict or raw string); returns (wstoken, base_url).

    Supports the encrypted v2 format and the legacy plaintext format
    ({"base_url": ..., "wstoken": ...} or a bare token string).
    Raises TokenDecryptionError when the MAC does not match."""
    if isinstance(data, str):
        return data.strip(), ""
    if not isinstance(data, dict):
        return "", ""
    base = str(data.get("base_url") or "").strip()
    if isinstance(data.get("wstoken"), str) and data["wstoken"].strip():
        # Legacy plaintext store — still accepted, re-encrypted on next save.
        return data["wstoken"].strip(), base
    if data.get("ct"):
        return decrypt_secret(data), base
    return "", base
