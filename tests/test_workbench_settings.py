"""Real settings files in a private, temporary directory."""

import json
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from piweb_launcher.settings import LauncherSettings, SettingsStore, valid_host, valid_port


class WorkbenchSettingsTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.path = Path(directory) / "settings.json"
        self.store = SettingsStore(self.path)

    def test_load_missing_and_old_config_and_preserve_unrelated_keys(self):
        self.assertEqual(self.store.load().theme, "light")
        self.assertIsNone(self.store.last_error)
        self.path.write_text(
            '{"host":"::1","port":40960,"auto_update":false,"extra":{"sample":2}}',
            encoding="utf-8-sig",
        )
        before = self.store.load()
        self.assertEqual(before.theme, "light")
        self.store.save(replace(before, theme="dark"))
        self.assertEqual(self.store.load(), LauncherSettings("::1", 40960, False, False, "dark"))
        self.assertEqual(json.loads(self.path.read_text(encoding="utf-8"))["extra"], {"sample": 2})

    def test_windows_editing_independent_fields_preserve_each_other(self):
        other = SettingsStore(self.path)
        first, second = self.store.load(), other.load()
        self.store.save(replace(first, theme="dark"))
        other.save(replace(second, auto_update=False, host="sample.example", port=41000))
        self.store.save(replace(first, use_custom_target=True, theme="dark"))
        expected = LauncherSettings("sample.example", 41000, True, False, "dark")
        self.assertEqual(other.load(), expected)

    def test_invalid_config_is_preserved_and_requires_a_new_read(self):
        for contents in (b"[]", b"null", b"{}broken", b"\xff"):
            with self.subTest(contents=contents):
                self.path.write_bytes(contents)
                default = self.store.load()
                self.assertTrue(self.store.last_error)
                with self.assertRaises(ValueError):
                    self.store.save(default)
                self.assertEqual(self.path.read_bytes(), contents)
        self.path.write_text("{}", encoding="utf-8")
        self.assertEqual(self.store.load(), LauncherSettings())
        self.assertIsNone(self.store.last_error)
        self.store.save(LauncherSettings(theme="dark"))
        self.assertEqual(self.store.load().theme, "dark")

    def test_corruption_after_read_and_replace_failure_never_damage_source(self):
        original = self.store.load()
        self.path.write_bytes(b"{damaged")
        with self.assertRaises(ValueError):
            self.store.save(replace(original, theme="dark"))
        self.assertEqual(self.path.read_bytes(), b"{damaged")
        self.path.write_bytes(b"{}")
        with patch("piweb_launcher.settings.os.replace", side_effect=PermissionError):
            with self.assertRaises(PermissionError):
                self.store.save(replace(original, theme="dark"))
        self.assertEqual(list(self.path.parent.iterdir()), [self.path])
        self.assertEqual(self.path.read_bytes(), b"{}")

    def test_unreadable_is_distinct_from_missing(self):
        with patch.object(Path, "read_bytes", side_effect=PermissionError):
            settings = self.store.load()
        self.assertTrue(self.store.last_error)
        with self.assertRaises(ValueError):
            self.store.save(settings)
        self.assertFalse(self.path.exists())

    def test_reject_invalid_input_and_preserve_other_settings(self):
        for invalid in (None, "127.0.0.1/?x", "localhost:80", "user@host", "host\nbad"):
            self.assertFalse(valid_host(invalid))
        for invalid in ("+", "3_000", "+42", " "):
            self.assertFalse(valid_port(invalid))
        with self.assertRaises(ValueError):
            self.store.save(LauncherSettings(theme="unsupported"))
        self.path.write_bytes(b'{"auto_update":false,"theme":[]}')
        loaded = self.store.load()
        self.assertEqual(loaded.theme, "light")
        self.assertFalse(loaded.auto_update)
