from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from piweb_launcher.settings import (
    LauncherSettings,
    SettingsStore,
    valid_host,
    valid_port,
)


class SettingsTests(unittest.TestCase):
    def test_host_validation(self) -> None:
        for host in ("localhost", "127.0.0.1", "::1", "pi-web.local"):
            self.assertTrue(valid_host(host), host)
        for host in ("", "http://localhost", "-bad.local", "[::1]"):
            self.assertFalse(valid_host(host), host)

    def test_port_validation(self) -> None:
        self.assertTrue(valid_port(1))
        self.assertTrue(valid_port("30141"))
        self.assertTrue(valid_port(65535))
        self.assertFalse(valid_port(0))
        self.assertFalse(valid_port(65536))
        self.assertFalse(valid_port("bad"))
        for value in (True, False, 8080.5, float("inf"), None):
            with self.subTest(value=value):
                self.assertFalse(valid_port(value))

    def test_invalid_numeric_port_preserves_other_preferences(self) -> None:
        with TemporaryDirectory() as folder:
            path = Path(folder) / "settings.json"
            for value in ("true", "8080.5", "1e999"):
                with self.subTest(value=value):
                    path.write_text(
                        '{"port":' + value + ',"auto_update":false}',
                        encoding="utf-8",
                    )
                    loaded = SettingsStore(path).load()
                    self.assertEqual(loaded.port, 30141)
                    self.assertFalse(loaded.auto_update)

    def test_round_trip_and_invalid_fallback(self) -> None:
        with TemporaryDirectory() as folder:
            path = Path(folder) / "settings.json"
            store = SettingsStore(path)
            expected = LauncherSettings("127.0.0.1", 8080, True, False)
            store.save(expected)
            self.assertEqual(store.load(), expected)
            path.write_text("{broken", encoding="utf-8")
            self.assertEqual(store.load(), LauncherSettings())

    def test_old_settings_default_to_auto_update_enabled(self) -> None:
        with TemporaryDirectory() as folder:
            path = Path(folder) / "settings.json"
            path.write_text(
                '{"host":"pi.local","port":8080,"use_custom_target":true}',
                encoding="utf-8",
            )

            self.assertEqual(
                SettingsStore(path).load(),
                LauncherSettings("pi.local", 8080, True, True),
            )

    def test_invalid_auto_update_value_uses_safe_default(self) -> None:
        with TemporaryDirectory() as folder:
            path = Path(folder) / "settings.json"
            path.write_text(
                '{"host":"localhost","port":30141,"auto_update":"false"}',
                encoding="utf-8",
            )

            self.assertTrue(SettingsStore(path).load().auto_update)

    def test_invalid_target_fields_do_not_reset_auto_update_preference(self) -> None:
        with TemporaryDirectory() as folder:
            path = Path(folder) / "settings.json"
            path.write_text(
                '{"host":"http://bad","port":"bad",'
                '"use_custom_target":"false","auto_update":false}',
                encoding="utf-8",
            )

            loaded = SettingsStore(path).load()

            self.assertEqual(loaded.host, "localhost")
            self.assertEqual(loaded.port, 30141)
            self.assertFalse(loaded.use_custom_target)
            self.assertFalse(loaded.auto_update)


if __name__ == "__main__":
    unittest.main()
