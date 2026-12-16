"""Configuration and native credential tests; never access real user secrets."""

import json
import os
from pathlib import Path
import stat
import tempfile
import unittest
from unittest.mock import Mock, patch

from scraper import provider_config as config


class ProviderConfigTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.directory = Path(self.temp.name)

    def test_defaults_do_not_load_keyring_or_create_files(self):
        with patch.object(config.importlib, "import_module") as load:
            settings = config.load_settings(self.directory)
        self.assertEqual(settings, {"enabled": False, "limits": config.Limits().to_dict()})
        load.assert_not_called()
        self.assertFalse(config.config_path(self.directory).exists())

    def test_settings_round_trip_and_private_permissions(self):
        limits = config.Limits(max_results=7, max_charge_usd=0.25, posted_within="1d")
        config.save_settings(True, limits, self.directory)
        path = config.config_path(self.directory)
        self.assertEqual(config.load_settings(self.directory), {"enabled": True, "limits": limits.to_dict()})
        if os.name != "nt":
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        self.assertEqual(list(self.directory.iterdir()), [path])
        config.save_settings(False, limits.to_dict(), self.directory)
        self.assertFalse(config.load_settings(self.directory)["enabled"])

    def test_replace_failure_preserves_previous_settings_and_removes_temporary(self):
        config.save_settings(False, config.Limits(), self.directory)
        before = config.config_path(self.directory).read_bytes()
        with patch.object(config.os, "replace", side_effect=OSError("fixture sensitive detail")):
            with self.assertRaises(config.ConfigError) as caught:
                config.save_settings(True, config.Limits(), self.directory)
        self.assertNotIn("fixture sensitive detail", str(caught.exception))
        self.assertEqual(config.config_path(self.directory).read_bytes(), before)
        self.assertEqual(len(list(self.directory.iterdir())), 1)

    def test_invalid_limits_are_rejected(self):
        invalid = [dict(max_results=0), dict(max_results=1001), dict(max_results=True),
                   dict(max_results=1.5), dict(max_charge_usd=0), dict(max_charge_usd=-1),
                   dict(max_charge_usd=float("nan")), dict(max_charge_usd=float("inf")),
                   dict(max_charge_usd=10 ** 1000),
                   dict(max_charge_usd=True), dict(timeout_seconds=0),
                   dict(timeout_seconds=3601), dict(timeout_seconds=2.5),
                   dict(posted_within="all")]
        for values in invalid:
            with self.subTest(values=values), self.assertRaises(config.ConfigError):
                config.Limits(**values)

    def test_config_schema_errors_do_not_echo_file_contents(self):
        for data in ("bad secret data", "[]", '{"enabled": "yes"}',
                     json.dumps({"enabled": True, "limits": {}, "token": "secret"}),
                     json.dumps({"enabled": True, "limits": {"unsupported": "secret"}})):
            config.config_path(self.directory).write_text(data)
            with self.subTest(data=data), self.assertRaises(config.ConfigError) as caught:
                config.load_settings(self.directory)
            self.assertNotIn("secret", str(caught.exception))

    def test_platform_config_paths(self):
        with patch.object(config.Path, "home", return_value=Path("/home/test")):
            with patch.object(config.sys, "platform", "darwin"):
                self.assertEqual(config.config_path(), Path("/home/test/Library/Application Support/ai-career-coach/apify.json"))
            with patch.object(config.sys, "platform", "linux"), patch.dict(os.environ, {"XDG_CONFIG_HOME": "/custom"}):
                self.assertEqual(config.config_path(), Path("/custom/ai-career-coach/apify.json"))
            with patch.object(config.sys, "platform", "linux"), patch.dict(os.environ, {"XDG_CONFIG_HOME": "relative"}):
                self.assertEqual(config.config_path(), Path("/home/test/.config/ai-career-coach/apify.json"))
            with patch.object(config.sys, "platform", "win32"), patch.dict(os.environ, {"APPDATA": "/roaming"}):
                self.assertEqual(config.config_path(), Path("/roaming/ai-career-coach/apify.json"))

    def test_environment_token_overrides_native_backend_without_import(self):
        with patch.dict(os.environ, {"APIFY_TOKEN": "test-override"}), patch.object(config.importlib, "import_module") as load:
            self.assertEqual(config.get_token(), "test-override")
            load.assert_not_called()

    def test_empty_environment_override_does_not_use_stored_secret(self):
        with patch.dict(os.environ, {"APIFY_TOKEN": ""}), patch.object(config, "_native_backend") as backend:
            with self.assertRaises(config.ConfigError):
                config.get_token()
            backend.assert_not_called()

    def test_missing_keyring_gives_environment_alternative(self):
        with patch.dict(os.environ, {}, clear=True), patch.object(config.importlib, "import_module", side_effect=ImportError("private detail")):
            with self.assertRaisesRegex(config.ConfigError, "APIFY_TOKEN") as caught:
                config.get_token()
            self.assertNotIn("private detail", str(caught.exception))

    def test_only_explicit_native_backends_are_used(self):
        for module, name, allowed in (
                ("keyring.backends.macOS", "Keyring", True),
                ("keyring.backends.Windows", "WinVaultKeyring", True),
                ("keyring.backends.SecretService", "Keyring", True),
                ("keyrings.alt.file", "PlaintextKeyring", False),
                ("keyring.backends.chainer", "ChainerBackend", False),
                ("keyring.backends.null", "Keyring", False)):
            backend = type(name, (), {"__module__": module})()
            keyring = Mock(get_keyring=Mock(return_value=backend))
            with self.subTest(module=module), patch.object(config.importlib, "import_module", return_value=keyring):
                if allowed:
                    self.assertIs(config._native_backend(), backend)
                else:
                    with self.assertRaises(config.ConfigError):
                        config._native_backend()

    def test_native_secret_lifecycle_never_writes_settings(self):
        backend = Mock()
        backend.get_password.return_value = "test-native"
        with patch.dict(os.environ, {}, clear=True), patch.object(config, "_native_backend", return_value=backend):
            config.set_token("test-native")
            self.assertEqual(config.get_token(), "test-native")
            config.delete_token()
        backend.set_password.assert_called_once_with("ai-career-coach.apify", "api-token", "test-native")
        backend.delete_password.assert_called_once_with("ai-career-coach.apify", "api-token")
        self.assertEqual(list(self.directory.iterdir()), [])

    def test_absent_native_token_returns_none_and_delete_is_idempotent(self):
        backend = Mock(get_password=Mock(return_value=None))
        with patch.dict(os.environ, {}, clear=True), patch.object(config, "_native_backend", return_value=backend):
            self.assertIsNone(config.get_token())
            config.delete_token()
        backend.delete_password.assert_not_called()

    def test_native_errors_do_not_expose_secrets(self):
        backend = Mock()
        backend.get_password.side_effect = RuntimeError("test-secret")
        backend.set_password.side_effect = RuntimeError("test-secret")
        with patch.dict(os.environ, {}, clear=True), patch.object(config, "_native_backend", return_value=backend):
            for action in (config.get_token, config.delete_token, lambda: config.set_token("test-secret")):
                with self.subTest(action=action), self.assertRaises(config.ConfigError) as caught:
                    action()
                self.assertNotIn("test-secret", str(caught.exception))


if __name__ == "__main__":
    unittest.main()
