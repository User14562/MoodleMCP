"""Encrypt the locally stored web-service token (wstoken).

New token files use AES-256-GCM with a random key kept in the operating
system's credential store. Older MAC-derived and plaintext token files remain
readable for migration, but are rewritten in the new format on save.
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
_KEYRING_SERVICE = "MoodleMCP"
_KEYRING_USERNAME = "wstoken-aes-key-v3"
_TOKEN_AAD = b"moodle-mcp/wstoken/v3"


def _token_store_aad(base_url: str) -> bytes:
    return _TOKEN_AAD + b"\0" + base_url.rstrip("/").encode("utf-8")


class TokenDecryptionError(RuntimeError):
    """The stored token cannot be decrypted or its payload is invalid."""


class TokenEncryptionError(RuntimeError):
    """A secure OS credential store is unavailable or failed."""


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


def _secure_keyring():
    try:
        import keyring
    except ImportError as exc:
        raise TokenEncryptionError(
            "The 'keyring' package is required for secure token storage.") from exc

    try:
        backend = keyring.get_keyring()
    except Exception as exc:
        raise TokenEncryptionError(
            "Could not access the operating system credential store.") from exc
    module = type(backend).__module__
    supported = (
        (sys.platform == "win32" and module.startswith("keyring.backends.Windows"))
        or (sys.platform == "darwin" and module.startswith("keyring.backends.macOS"))
        or (sys.platform.startswith("linux") and module.startswith((
            "keyring.backends.SecretService", "keyring.backends.kwallet")))
    )
    if not supported:
        raise TokenEncryptionError(
            "No supported OS credential store is available. Configure Windows "
            "Credential Manager, macOS Keychain, or Linux Secret Service/KWallet; "
            "the Moodle token will not be saved with a weaker fallback.")
    return keyring


def _os_encryption_key(create: bool) -> bytes:
    keyring = _secure_keyring()
    try:
        stored_key = keyring.get_password(_KEYRING_SERVICE, _KEYRING_USERNAME)
    except Exception as exc:
        raise TokenEncryptionError(
            "Could not read the Moodle token key from the OS credential store.") from exc
    if stored_key:
        try:
            key = bytes.fromhex(stored_key)
        except (TypeError, ValueError) as exc:
            raise TokenDecryptionError(
                "The encryption key in the OS credential store is invalid.") from exc
        if len(key) != 32:
            raise TokenDecryptionError(
                "The encryption key in the OS credential store has an invalid length.")
        return key
    if not create:
        raise TokenDecryptionError(
            "The encryption key for the saved Moodle token is missing from the "
            "OS credential store.")

    key = os.urandom(32)
    try:
        keyring.set_password(
            _KEYRING_SERVICE, _KEYRING_USERNAME, key.hex())
    except Exception as exc:
        raise TokenEncryptionError(
            "Could not store the Moodle token key in the OS credential store.") from exc
    return key


def clear_token_encryption_key() -> None:
    """Remove the OS-held encryption key when the saved token is forgotten."""
    keyring = _secure_keyring()
    try:
        if keyring.get_password(_KEYRING_SERVICE, _KEYRING_USERNAME):
            keyring.delete_password(_KEYRING_SERVICE, _KEYRING_USERNAME)
    except Exception as exc:
        raise TokenEncryptionError(
            "Could not remove the Moodle token key from the OS credential store.") from exc


def encrypt_secret(plaintext: str, aad: bytes = _TOKEN_AAD) -> dict:
    """Encrypt a secret using AES-256-GCM and a random OS-protected key."""
    if not _aes_gcm_available():
        raise TokenEncryptionError(
            "The 'cryptography' package is required for AES-256-GCM token storage.")
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    nonce = os.urandom(_NONCE_BYTES)
    ciphertext = AESGCM(_os_encryption_key(create=True)).encrypt(
        nonce, plaintext.encode("utf-8"), aad)
    return {
        "scheme": "aes-256-gcm-os-keyring",
        "nonce": _b64e(nonce),
        "ct": _b64e(ciphertext),
    }


def decrypt_secret(payload: dict, mac: str | None = None) -> str:
    """Decrypt new or legacy token data, raising on missing keys or tampering."""
    scheme = str(payload.get("scheme") or "")
    try:
        nonce = _b64d(str(payload["nonce"]))
        ct = _b64d(str(payload["ct"]))
    except (KeyError, ValueError) as exc:
        raise TokenDecryptionError("Stored token payload is malformed.") from exc
    if scheme == "aes-256-gcm-os-keyring":
        if not _aes_gcm_available():
            raise TokenDecryptionError(
                "Stored token uses AES-256-GCM but the 'cryptography' package is "
                "not installed.")
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
        try:
            base_url = payload.get("base_url")
            aad = (_token_store_aad(str(base_url).strip())
                   if isinstance(base_url, str) else _TOKEN_AAD)
            data = AESGCM(_os_encryption_key(create=False)).decrypt(
                nonce, ct, aad)
        except (TokenDecryptionError, TokenEncryptionError):
            raise
        except Exception as exc:
            raise TokenDecryptionError(
                "Stored token is corrupted or does not match the OS credential key.") from exc
        return data.decode("utf-8")

    mac = mac or device_mac()
    key = _derive_key(mac)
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
    base_url = str(base_url or "").strip().rstrip("/")
    payload = encrypt_secret(token, _token_store_aad(base_url))
    payload["v"] = 3
    payload["kdf"] = "os-keyring"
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
    if data.get("scheme") or data.get("ct"):
        if not data.get("ct"):
            raise TokenDecryptionError("Stored token payload is malformed.")
        return decrypt_secret(data), base
    if data.get("v") == 3:
        raise TokenDecryptionError("Stored token payload is malformed.")
    if isinstance(data.get("wstoken"), str) and data["wstoken"].strip():
        # Legacy plaintext store — still accepted, re-encrypted on next save.
        return data["wstoken"].strip(), base
    return "", base
