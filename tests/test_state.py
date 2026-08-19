from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from piweb_launcher.models import LauncherState, RegistryCacheEntry, RegistryResult
from piweb_launcher.state import STATE_SCHEMA_VERSION, StateStore, default_state_path


class StateStoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self.temporary.name)

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def test_default_state_path_uses_local_app_data(self) -> None:
        self.assertEqual(
            default_state_path({"LOCALAPPDATA": str(self.tmp_path)}),
            self.tmp_path / "PiWebLauncher" / "state.json",
        )

    def test_state_round_trip_and_atomic_replace(self) -> None:
        path = self.tmp_path / "nested" / "state.json"
        store = StateStore(path)
        state = LauncherState(
            npm_prefix="C:\\Users\\测试\\AppData\\Roaming\\npm",
            runtime={"node_exe": Path("C:/Node/node.exe"), "node_managed": True},
            packages={"@agegr/pi-web": "1.2.3"},
            registry={
                "@agegr/pi-web": RegistryCacheEntry(
                    version="1.2.3",
                    etag='"abc"',
                    checked_at="2026-07-24T00:00:00Z",
                )
            },
            verified_at="2026-07-24T00:00:01Z",
        )
        store.save(state)
        loaded = store.load()

        self.assertEqual(loaded.schema_version, STATE_SCHEMA_VERSION)
        self.assertEqual(loaded.npm_prefix, state.npm_prefix)
        self.assertEqual(loaded.runtime["node_exe"], "C:\\Node\\node.exe")
        self.assertEqual(loaded.registry["@agegr/pi-web"].etag, '"abc"')
        self.assertEqual(list(path.parent.glob("*.tmp")), [])

    def test_invalid_state_is_ignored(self) -> None:
        invalid = [
            b"{not json",
            b"[]",
            json.dumps({"schema_version": 999}).encode(),
            json.dumps({"schema_version": 1, "registry": []}).encode(),
        ]
        for index, content in enumerate(invalid):
            with self.subTest(index=index):
                path = self.tmp_path / f"state-{index}.json"
                path.write_bytes(content)
                store = StateStore(path)
                loaded = store.load()
                self.assertEqual(loaded, LauncherState())
                self.assertIsNotNone(store.last_error)

    def test_oversized_state_is_ignored(self) -> None:
        path = self.tmp_path / "state.json"
        path.write_bytes(b"x" * 65)
        store = StateStore(path, max_bytes=64)
        self.assertEqual(store.load(), LauncherState())
        self.assertIn("size limit", store.last_error or "")

    def test_invalid_registry_semver_entry_is_discarded(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "state.json"
            path.write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "registry": {
                            "@agegr/pi-web": {
                                "version": "not-a-semver",
                                "etag": '"stale"',
                                "checked_at": "2026-08-01T08:00:00+00:00",
                            }
                        },
                    }
                ),
                encoding="utf-8",
            )

            loaded = StateStore(path).load()

            self.assertEqual(loaded.registry, {})

    def test_update_registry_keeps_old_etag_on_304_style_result(self) -> None:
        path = self.tmp_path / "state.json"
        store = StateStore(path)
        state = LauncherState(
            registry={
                "pkg": RegistryCacheEntry(version="1.0.0", etag='"old"')
            }
        )
        store.update_registry(
            state,
            {"pkg": RegistryResult("pkg", version="1.0.0", not_modified=True)},
            checked_at="now",
        )

        self.assertEqual(
            state.registry["pkg"],
            RegistryCacheEntry(
                version="1.0.0",
                etag='"old"',
                checked_at="now",
            ),
        )
        self.assertEqual(StateStore(path).load().registry["pkg"].etag, '"old"')

    def test_save_rejects_incompatible_schema(self) -> None:
        store = StateStore(self.tmp_path / "state.json")
        with self.assertRaises(ValueError):
            store.save(LauncherState(schema_version=2))


if __name__ == "__main__":
    unittest.main()
