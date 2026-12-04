import base64
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from moodle_mcp import core, paths, settings
from moodle_mcp.crypto import (
    TokenDecryptionError,
    TokenEncryptionError,
    open_token_store,
    seal_token_store,
)
from moodle_mcp.state import State


class AppPathsTests(unittest.TestCase):
    def test_creates_cache_and_config_and_migrates_local_data(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            cache_dir = root / "Cache"
            config_dir = root / "Config"
            old_index = root / "old-index.sqlite3"
            old_tesseract = root / "old-tesseract.exe"
            old_index.write_bytes(b"sqlite-index")
            Path(str(old_index) + "-wal").write_bytes(b"wal")
            old_tesseract.write_bytes(b"tesseract")

            with (
                patch.object(paths, "CACHE_DIR", cache_dir),
                patch.object(paths, "CONFIG_DIR", config_dir),
                patch.object(paths, "INDEX_DB", cache_dir / "index.sqlite3"),
                patch.object(paths, "LEGACY_INDEX_DB", old_index),
                patch.object(paths, "TESSERACT_BIN", cache_dir / "bin" / "tesseract.exe"),
                patch.object(paths, "LEGACY_TESSERACT_BIN", old_tesseract),
            ):
                paths.ensure_app_dirs()

            self.assertTrue(cache_dir.is_dir())
            self.assertTrue(config_dir.is_dir())
            self.assertEqual((cache_dir / "index.sqlite3").read_bytes(), b"sqlite-index")
            self.assertEqual(
                Path(str(cache_dir / "index.sqlite3") + "-wal").read_bytes(), b"wal")
            self.assertEqual(
                (cache_dir / "bin" / "tesseract.exe").read_bytes(), b"tesseract")
            self.assertFalse(old_index.exists())
            self.assertTrue(old_tesseract.exists())


class AppSettingsTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.config_dir = Path(self.temporary.name) / "Config"
        self.settings_file = self.config_dir / "settings.json"
        self.ensure_dirs = patch(
            "moodle_mcp.settings.ensure_app_dirs",
            side_effect=lambda: self.config_dir.mkdir(parents=True, exist_ok=True),
        )
        self.ensure_dirs.start()
        self.addCleanup(self.ensure_dirs.stop)
        self.addCleanup(self.temporary.cleanup)

    def test_defaults_are_created_and_settings_persist(self):
        with (
            patch.object(settings, "CONFIG_DIR", self.config_dir),
            patch.object(settings, "SETTINGS_FILE", self.settings_file),
        ):
            self.assertEqual(settings.load_settings(), {
                "auto_start_server": True,
                "network_enabled": False,
                "port": 8765,
                "auto_update_check": True,
            })
            settings.save_settings(
                auto_start_server=False, network_enabled=True, port=8775,
                auto_update_check=False)
            self.assertEqual(settings.load_settings(), {
                "auto_start_server": False,
                "network_enabled": True,
                "port": 8775,
                "auto_update_check": False,
            })

    def test_invalid_port_is_rejected(self):
        with self.assertRaises(ValueError):
            settings.save_settings(
                auto_start_server=True, network_enabled=False, port=8766.5)


class TokenStorageTests(unittest.TestCase):
    def test_aes_token_store_round_trip_uses_os_keyring_key(self):
        keyring_values = {}

        class FakeKeyring:
            @staticmethod
            def get_password(service, username):
                return keyring_values.get((service, username))

            @staticmethod
            def set_password(service, username, value):
                keyring_values[(service, username)] = value

        with patch("moodle_mcp.crypto._secure_keyring", return_value=FakeKeyring):
            stored = seal_token_store("secret-token", "https://moodle.example")
            self.assertEqual(stored["v"], 3)
            self.assertEqual(stored["scheme"], "aes-256-gcm-os-keyring")
            self.assertNotIn("secret-token", json.dumps(stored))
            self.assertEqual(
                open_token_store(stored),
                ("secret-token", "https://moodle.example"),
            )

            plaintext_injected = dict(stored, wstoken="injected-token")
            self.assertEqual(
                open_token_store(plaintext_injected),
                ("secret-token", "https://moodle.example"),
            )

            tampered_base = dict(stored)
            tampered_base["base_url"] = "https://attacker.example"
            with self.assertRaises(TokenDecryptionError):
                open_token_store(tampered_base)

            tampered = dict(stored)
            tampered["ct"] = base64.b64encode(b"tampered").decode("ascii")
            with self.assertRaises(TokenDecryptionError):
                open_token_store(tampered)

            with self.assertRaises(TokenDecryptionError):
                open_token_store({
                    "v": 3,
                    "base_url": "https://moodle.example",
                    "wstoken": "injected-token",
                })

    def test_encryption_fails_without_secure_keyring(self):
        with patch(
            "moodle_mcp.crypto._secure_keyring",
            side_effect=TokenEncryptionError("secure store unavailable"),
        ):
            with self.assertRaises(TokenEncryptionError):
                seal_token_store("secret-token", "https://moodle.example")

    def test_legacy_token_is_not_used_if_secure_migration_fails(self):
        with tempfile.TemporaryDirectory() as temporary:
            legacy_store = Path(temporary) / "legacy-token.json"
            token_store = Path(temporary) / "Config" / "wstoken.json"
            legacy_store.parent.mkdir(parents=True, exist_ok=True)
            legacy_store.write_text(json.dumps({
                "base_url": "https://moodle.example",
                "wstoken": "legacy-token",
            }), encoding="utf-8")
            previous_base_url = State.base_url
            self.addCleanup(setattr, State, "base_url", previous_base_url)
            State.base_url = "https://moodle.example"

            with (
                patch.object(core, "TOKEN_STORE", token_store),
                patch.object(core, "LEGACY_TOKEN_STORE", legacy_store),
                patch("moodle_mcp.core.ensure_app_dirs"),
                patch(
                    "moodle_mcp.core._save_wstoken",
                    side_effect=TokenEncryptionError("secure store unavailable"),
                ),
            ):
                self.assertEqual(core._load_saved_wstoken(), "")

            self.assertTrue(legacy_store.exists())

    def test_legacy_token_is_migrated_and_removed_after_secure_save(self):
        with tempfile.TemporaryDirectory() as temporary:
            legacy_store = Path(temporary) / "legacy-token.json"
            token_store = Path(temporary) / "Config" / "wstoken.json"
            legacy_store.write_text(json.dumps({
                "base_url": "https://moodle.example",
                "wstoken": "legacy-token",
            }), encoding="utf-8")
            previous_base_url = State.base_url
            self.addCleanup(setattr, State, "base_url", previous_base_url)
            State.base_url = "https://moodle.example"

            with (
                patch.object(core, "TOKEN_STORE", token_store),
                patch.object(core, "LEGACY_TOKEN_STORE", legacy_store),
                patch("moodle_mcp.core.ensure_app_dirs"),
                patch("moodle_mcp.core._save_wstoken") as save_token,
            ):
                self.assertEqual(core._load_saved_wstoken(), "legacy-token")

            save_token.assert_called_once_with("legacy-token")
            self.assertFalse(legacy_store.exists())
            self.assertEqual(State.base_url, "https://moodle.example")

    def test_legacy_token_for_different_site_is_not_loaded(self):
        with tempfile.TemporaryDirectory() as temporary:
            legacy_store = Path(temporary) / "legacy-token.json"
            legacy_store.write_text(json.dumps({
                "base_url": "https://attacker.example",
                "wstoken": "legacy-token",
            }), encoding="utf-8")
            token_store = Path(temporary) / "Config" / "wstoken.json"

            with (
                patch.object(core, "TOKEN_STORE", token_store),
                patch.object(core, "LEGACY_TOKEN_STORE", legacy_store),
                patch("moodle_mcp.core.ensure_app_dirs"),
                patch("moodle_mcp.core._save_wstoken") as save_token,
            ):
                self.assertEqual(core._load_saved_wstoken(), "")

            save_token.assert_not_called()
            self.assertTrue(legacy_store.exists())


if __name__ == "__main__":
    unittest.main()
