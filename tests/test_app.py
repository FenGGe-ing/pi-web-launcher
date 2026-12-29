from __future__ import annotations

import tempfile
import threading
import time
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock, patch

from piweb_launcher.app import PiWebApplication
from piweb_launcher.models import (
    PIWEB_PACKAGE,
    PI_AGENT_PACKAGE,
    LauncherState,
    PackageState,
    RegistryCacheEntry,
    RegistryResult,
    RuntimeInfo,
)
from piweb_launcher.packages import decide_updates
from piweb_launcher.settings import LauncherSettings


class _StateStore:
    def __init__(self, state: LauncherState | None = None) -> None:
        self.state = state or LauncherState()

    def load(self) -> LauncherState:
        return self.state

    def save(self, state: LauncherState) -> None:
        self.state = state

    def update_registry(
        self,
        state: LauncherState,
        results: Any,
        *,
        checked_at: str | None = None,
    ) -> LauncherState:
        for name, result in results.items():
            if result.available:
                self.state.registry[name] = RegistryCacheEntry(
                    result.version,
                    result.etag,
                    checked_at,
                )
        self.state = state
        return state


class _SettingsStore:
    def __init__(self, settings: LauncherSettings | None = None) -> None:
        self.settings = settings or LauncherSettings()

    def load(self) -> LauncherSettings:
        return self.settings

    def save(self, settings: LauncherSettings) -> None:
        self.settings = settings


class _Window:
    def __init__(self, **kwargs: Any) -> None:
        self.handlers = kwargs["handlers"]
        self.statuses: list[tuple[Any, ...]] = []
        self.running = False

    def set_status(self, *args: Any) -> None:
        self.statuses.append(args)

    def set_busy(self, *args: Any, **kwargs: Any) -> None:
        pass

    def set_service_state(self, running: bool, **kwargs: Any) -> None:
        self.running = running

    def set_active_target(self, *args: Any, **kwargs: Any) -> None:
        pass

    def append_backend_output(self, line: str) -> None:
        pass

    def close(self) -> None:
        pass

    def run(self) -> int:
        return 0


class _RuntimeManager:
    def __init__(self, root: Path, **kwargs: Any) -> None:
        del kwargs
        self.root = root
        self.info = RuntimeInfo(
            node_exe=root / "node.exe",
            npm_cmd=root / "npm.cmd",
            npx_cmd=root / "npx.cmd",
            npm_prefix=root / "npm",
            node_version="24.1.0",
            git_exe=root / "git.exe",
            bash_exe=root / "bash.exe",
            git_version="2.50.0",
        )

    def ensure_runtime(self, status: Any = None) -> RuntimeInfo:
        del status
        return self.info

    def environment_for(self, runtime: RuntimeInfo) -> dict[str, str]:
        del runtime
        return {}


class _PackageManager:
    def __init__(
        self,
        prefix: Path,
        *,
        local_complete: bool,
        offline: bool,
        local_version: str = "1.0.0",
        latest_version: str = "1.0.0",
        registry_delay: float = 0.0,
    ) -> None:
        self.specs = (PIWEB_PACKAGE, PI_AGENT_PACKAGE)
        self.npm_prefix = prefix
        self.install_calls = 0
        self.check_calls = 0
        self.registry_delay = registry_delay
        self.last_cache: dict[str, RegistryCacheEntry] | None = None
        self.local = {
            PIWEB_PACKAGE.name: PackageState(
                PIWEB_PACKAGE.name,
                local_complete,
                version=local_version if local_complete else None,
                entry_path=prefix / "pi-web.js" if local_complete else None,
            ),
            PI_AGENT_PACKAGE.name: PackageState(
                PI_AGENT_PACKAGE.name,
                local_complete,
                version=local_version if local_complete else None,
                entry_path=prefix / "pi.js" if local_complete else None,
            ),
        }
        self.latest = {
            name: RegistryResult(
                name,
                version=None if offline else latest_version,
                error="offline" if offline else None,
            )
            for name in self.local
        }

    def inspect_all(self) -> dict[str, PackageState]:
        return dict(self.local)

    def check_latest(self, cache: Any, *, timeout: float) -> Any:
        del timeout
        self.check_calls += 1
        self.last_cache = dict(cache)
        if self.registry_delay:
            time.sleep(self.registry_delay)
        return dict(self.latest)

    def plan(self, local: Any, latest: Any) -> Any:
        return decide_updates(local, latest)

    def install_exact(self, decision: Any) -> Any:
        self.install_calls += 1
        entry = self.npm_prefix / (
            "pi-web.js" if decision.package_name == PIWEB_PACKAGE.name else "pi.js"
        )
        state = PackageState(
            decision.package_name,
            True,
            version=decision.latest_version,
            entry_path=entry,
        )
        self.local[decision.package_name] = state
        return SimpleNamespace(
            success=True,
            fallback_available=False,
            state=state,
            output="",
            error=None,
        )


class _Backend:
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        del args, kwargs
        self.started = False
        self.last_error = None

    def start(self, *args: Any, **kwargs: Any) -> bool:
        del args, kwargs
        self.started = True
        return True

    def close(self) -> None:
        pass

    def stop(self) -> None:
        self.started = False

    def is_running(self) -> bool:
        return self.started

    def is_ready(self) -> bool:
        return self.started

    def open_web(self) -> bool:
        return True

    def open_log(self) -> None:
        pass


class _Mutex:
    def __init__(self) -> None:
        self.release_calls = 0
        self.released = threading.Event()

    def acquire(self) -> bool:
        return True

    def release(self) -> None:
        self.release_calls += 1
        self.released.set()


class ApplicationTests(unittest.TestCase):
    def setUp(self) -> None:
        # The in-memory backend has no system listener. Keep the package
        # fixtures independent of any real service on the default port.
        self.enterContext(patch("piweb_launcher.app._port_problem", return_value=""))

    def _application(
        self,
        root: Path,
        *,
        local_complete: bool = True,
        offline: bool = False,
        local_version: str = "1.0.0",
        latest_version: str = "1.0.0",
        registry_delay: float = 0.0,
        settings: LauncherSettings | None = None,
        state: LauncherState | None = None,
        state_store: _StateStore | None = None,
        now: datetime | None = None,
        registry_fast_wait: float = 0.02,
        monotonic: Any = time.monotonic,
        mutex: _Mutex | None = None,
        shutdown_join: float = 0.02,
    ) -> tuple[PiWebApplication, _PackageManager]:
        manager = _PackageManager(
            root / "npm",
            local_complete=local_complete,
            offline=offline,
            local_version=local_version,
            latest_version=latest_version,
            registry_delay=registry_delay,
        )

        def runtime_factory(**kwargs: Any) -> _RuntimeManager:
            return _RuntimeManager(root, **kwargs)

        def package_factory(*args: Any, **kwargs: Any) -> _PackageManager:
            del args, kwargs
            return manager

        app = PiWebApplication(
            environ={
                "LOCALAPPDATA": str(root / "Local"),
                "APPDATA": str(root / "Roaming"),
            },
            data_root=root / "data",
            state_store=state_store or _StateStore(state),  # type: ignore[arg-type]
            settings_store=_SettingsStore(settings),  # type: ignore[arg-type]
            runtime_factory=runtime_factory,  # type: ignore[arg-type]
            package_factory=package_factory,  # type: ignore[arg-type]
            backend_factory=_Backend,  # type: ignore[arg-type]
            window_factory=_Window,  # type: ignore[arg-type]
            registry_fast_wait=registry_fast_wait,
            registry_timeout=0.2,
            now=(lambda: now) if now is not None else None,
            monotonic=monotonic,
            mutex=mutex,  # type: ignore[arg-type]
            shutdown_join=shutdown_join,
        )
        return app, manager

    def test_latest_packages_start_without_install(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            app, manager = self._application(Path(directory))
            app._bootstrap()
            self.assertEqual(manager.install_calls, 0)
            self.assertEqual(manager.check_calls, 1)
            self.assertTrue(app.backend.started)  # type: ignore[attr-defined]

    def test_offline_complete_packages_still_start(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            app, manager = self._application(Path(directory), offline=True)
            app._bootstrap()
            self.assertEqual(manager.install_calls, 0)
            self.assertTrue(app.backend.started)  # type: ignore[attr-defined]
            self.assertTrue(
                any("无法联网" in str(status) for status in app.window.statuses)  # type: ignore[attr-defined]
            )

    def test_offline_missing_packages_block_start(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            app, _ = self._application(
                Path(directory),
                local_complete=False,
                offline=True,
            )
            with self.assertRaises(RuntimeError):
                app._bootstrap()
            self.assertFalse(app.backend.started)  # type: ignore[attr-defined]

    def test_auto_update_off_skips_registry_for_complete_local_copy(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            app, manager = self._application(
                Path(directory),
                settings=LauncherSettings(auto_update=False),
                latest_version="2.0.0",
            )
            app._bootstrap()
            self.assertEqual(manager.check_calls, 0)
            self.assertEqual(manager.install_calls, 0)
            self.assertTrue(app.backend.started)  # type: ignore[attr-defined]

    def test_auto_update_off_still_repairs_missing_packages(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            app, manager = self._application(
                Path(directory),
                settings=LauncherSettings(auto_update=False),
                local_complete=False,
                latest_version="2.0.0",
            )
            app._bootstrap()
            self.assertEqual(manager.check_calls, 1)
            self.assertEqual(manager.install_calls, 2)
            self.assertTrue(app.backend.started)  # type: ignore[attr-defined]

    def test_auto_update_off_repairs_only_the_missing_package(self) -> None:
        for missing, installed in (
            (PIWEB_PACKAGE.name, PI_AGENT_PACKAGE.name),
            (PI_AGENT_PACKAGE.name, PIWEB_PACKAGE.name),
        ):
            for offline in (False, True):
                with (
                    self.subTest(missing=missing, offline=offline),
                    tempfile.TemporaryDirectory() as directory,
                ):
                    app, manager = self._application(
                        Path(directory),
                        settings=LauncherSettings(auto_update=False),
                        latest_version="3.0.0",
                        offline=offline,
                    )
                    manager.local[missing] = PackageState(missing, False)
                    app.state.registry = {
                        name: RegistryCacheEntry("2.0.0") for name in manager.local
                    }
                    app._bootstrap()

                    self.assertEqual(manager.install_calls, 1)
                    self.assertEqual(
                        app.state.packages[missing], "2.0.0" if offline else "3.0.0"
                    )
                    self.assertEqual(app.state.packages[installed], "1.0.0")
                    self.assertTrue(app.backend.started)

    def test_fresh_matching_cache_is_zero_registry_fast_path(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            now = datetime(2026, 8, 1, 8, 0, tzinfo=UTC)
            state = LauncherState(
                registry={
                    name: RegistryCacheEntry(
                        "1.0.0",
                        checked_at=(now - timedelta(hours=1)).isoformat(),
                    )
                    for name in (PIWEB_PACKAGE.name, PI_AGENT_PACKAGE.name)
                }
            )
            app, manager = self._application(
                Path(directory),
                state=state,
                now=now,
                latest_version="2.0.0",
            )
            app._bootstrap()
            self.assertEqual(manager.check_calls, 0)
            self.assertEqual(manager.install_calls, 0)

    def test_cached_newer_version_updates_before_start(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            now = datetime(2026, 8, 1, 8, 0, tzinfo=UTC)
            state = LauncherState(
                registry={
                    name: RegistryCacheEntry(
                        "2.0.0",
                        checked_at=(now - timedelta(hours=1)).isoformat(),
                    )
                    for name in (PIWEB_PACKAGE.name, PI_AGENT_PACKAGE.name)
                }
            )
            app, manager = self._application(
                Path(directory),
                state=state,
                now=now,
                local_version="1.0.0",
                latest_version="2.0.0",
            )
            app._bootstrap()
            self.assertEqual(manager.check_calls, 0)
            self.assertEqual(manager.install_calls, 2)

    def _expired_cache_application(
        self, root: Path
    ) -> tuple[PiWebApplication, _PackageManager]:
        now = datetime(2026, 8, 1, 8, 0, tzinfo=UTC)
        app, manager = self._application(root, now=now, latest_version="3.0.0")
        app.state.registry = {
            name: RegistryCacheEntry(
                "2.0.0", checked_at=(now - timedelta(days=10)).isoformat()
            )
            for name in manager.local
        }
        return app, manager

    def test_completed_probe_supersedes_expired_update_before_install(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            app, manager = self._expired_cache_application(Path(directory))
            completed = threading.Event()
            completed.set()
            app._start_registry_probe = Mock(
                return_value=(completed, {"results": manager.latest}, time.monotonic())
            )
            app._bootstrap()

            self.assertEqual(manager.install_calls, 2)
            self.assertEqual(set(app.state.packages.values()), {"3.0.0"})
            self.assertTrue(app.backend.started)

    def test_expired_update_neither_delays_nor_replaces_working_copy(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            app, manager = self._expired_cache_application(Path(directory))
            pending = Mock()
            pending.wait.return_value = False
            app._start_registry_probe = Mock(
                return_value=(pending, {}, time.monotonic())
            )
            app._schedule_late_registry_result = Mock()
            app._bootstrap()

            self.assertEqual(manager.install_calls, 0)
            pending.wait.assert_called_once_with(0.0)
            app._schedule_late_registry_result.assert_called_once()
            self.assertTrue(app.backend.started)

    def test_expired_cache_only_repairs_missing_packages_when_offline(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            app, manager = self._expired_cache_application(Path(directory))
            manager.local[PI_AGENT_PACKAGE.name] = PackageState(
                PI_AGENT_PACKAGE.name, False
            )
            manager.latest = {
                name: RegistryResult(name, error="offline") for name in manager.local
            }
            app._bootstrap()

            self.assertEqual(manager.install_calls, 1)
            self.assertEqual(app.state.packages[PI_AGENT_PACKAGE.name], "2.0.0")
            self.assertEqual(app.state.packages[PIWEB_PACKAGE.name], "1.0.0")
            self.assertTrue(app.backend.started)

    def test_completed_probe_does_not_downgrade_a_newer_local_version(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            app, manager = self._expired_cache_application(Path(directory))
            completed = threading.Event()
            completed.set()
            results = {name: RegistryResult(name, "0.9.0") for name in manager.local}
            app._start_registry_probe = Mock(
                return_value=(completed, {"results": results}, time.monotonic())
            )
            app._bootstrap()

            self.assertEqual(manager.install_calls, 0)
            self.assertEqual(set(app.state.packages.values()), {"1.0.0"})
            self.assertTrue(app.backend.started)

    def test_invalid_fresh_cache_does_not_skip_network_for_complete_local(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as directory:
            now = datetime(2026, 8, 1, 8, 0, tzinfo=UTC)
            state = LauncherState(
                registry={
                    name: RegistryCacheEntry(
                        "not-a-semver",
                        etag='"invalid-cache"',
                        checked_at=(now - timedelta(hours=1)).isoformat(),
                    )
                    for name in (PIWEB_PACKAGE.name, PI_AGENT_PACKAGE.name)
                }
            )
            app, manager = self._application(
                Path(directory),
                state=state,
                now=now,
            )

            app._bootstrap()

            self.assertEqual(manager.check_calls, 1)
            self.assertEqual(manager.last_cache, {})
            self.assertEqual(manager.install_calls, 0)

    def test_invalid_fresh_cache_does_not_block_missing_package_repair(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as directory:
            now = datetime(2026, 8, 1, 8, 0, tzinfo=UTC)
            state = LauncherState(
                registry={
                    name: RegistryCacheEntry(
                        "invalid",
                        etag='"must-not-be-sent"',
                        checked_at=(now - timedelta(hours=1)).isoformat(),
                    )
                    for name in (PIWEB_PACKAGE.name, PI_AGENT_PACKAGE.name)
                }
            )
            app, manager = self._application(
                Path(directory),
                state=state,
                now=now,
                local_complete=False,
                latest_version="2.0.0",
            )

            app._bootstrap()

            self.assertEqual(manager.check_calls, 1)
            self.assertEqual(manager.last_cache, {})
            self.assertEqual(manager.install_calls, 2)

    def test_fast_registry_result_updates_on_current_start(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            app, manager = self._application(
                Path(directory),
                local_version="1.0.0",
                latest_version="2.0.0",
            )
            app._bootstrap()
            self.assertEqual(manager.install_calls, 2)

    def test_shutdown_during_backend_start_does_not_open_browser(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            app, _ = self._application(Path(directory))
            app.backend.open_web = Mock()

            def start(*args: Any, **kwargs: Any) -> bool:
                app._cancel.set()
                app.backend.started = True
                return True

            app.backend.start = start
            app._bootstrap()
            self.assertFalse(app.backend.started)
            app.backend.open_web.assert_not_called()

    def test_slow_registry_result_is_cached_for_next_start(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            shared_store = _StateStore()
            first, manager = self._application(
                root,
                state_store=shared_store,
                local_version="1.0.0",
                latest_version="2.0.0",
                registry_delay=0.08,
                registry_fast_wait=0.005,
            )
            first._bootstrap()
            self.assertEqual(manager.install_calls, 0)
            self.assertTrue(first.backend.started)  # type: ignore[attr-defined]
            deadline = time.monotonic() + 1.0
            while (
                shared_store.state.registry.get(PIWEB_PACKAGE.name) is None
                and time.monotonic() < deadline
            ):
                time.sleep(0.005)
            self.assertEqual(
                shared_store.state.registry[PIWEB_PACKAGE.name].version,
                "2.0.0",
            )

            second, second_manager = self._application(
                root,
                state_store=shared_store,
                local_version="1.0.0",
                latest_version="2.0.0",
            )
            second._bootstrap()
            self.assertEqual(second_manager.install_calls, 2)

    def test_auto_update_toggle_persists_without_restarting_backend(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            app, _ = self._application(Path(directory))
            app.backend.started = True  # type: ignore[attr-defined]
            app._on_auto_update_changed(False)
            self.assertFalse(app.settings.auto_update)
            self.assertTrue(app.backend.started)  # type: ignore[attr-defined]

    def test_target_change_persists_and_preserves_auto_update(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            app, _ = self._application(
                Path(directory),
                settings=LauncherSettings(auto_update=False),
            )
            app.backend.started = True  # type: ignore[attr-defined]

            app._on_target_changed("127.0.0.1", 41000, True)

            self.assertEqual(app.settings.host, "127.0.0.1")
            self.assertEqual(app.settings.port, 41000)
            self.assertTrue(app.settings.use_custom_target)
            self.assertFalse(app.settings.auto_update)
            self.assertTrue(app.backend.started)  # type: ignore[attr-defined]

    def test_fast_registry_budget_is_measured_from_probe_start(self) -> None:
        class _CompletedProbe:
            def __init__(self) -> None:
                self.timeout: float | None = None

            def wait(self, timeout: float | None = None) -> bool:
                self.timeout = timeout
                return True

        with tempfile.TemporaryDirectory() as directory:
            app, manager = self._application(
                Path(directory),
                registry_fast_wait=0.8,
                monotonic=lambda: 10.6,
            )
            completed = _CompletedProbe()

            app._select_registry_results(
                manager=manager,  # type: ignore[arg-type]
                local_states=manager.inspect_all(),
                auto_update=True,
                cache_fresh=False,
                registry_probe=(  # type: ignore[arg-type]
                    completed,
                    {"results": dict(manager.latest)},
                    10.0,
                ),
            )

            self.assertAlmostEqual(completed.timeout or 0.0, 0.2, places=6)

    def test_late_registry_result_does_not_write_after_shutdown(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            state_store = _StateStore()
            app, manager = self._application(
                Path(directory),
                state_store=state_store,
            )
            completed = threading.Event()
            worker = app._schedule_late_registry_result(
                manager,  # type: ignore[arg-type]
                manager.inspect_all(),
                (
                    completed,
                    {"results": dict(manager.latest)},
                    time.monotonic(),
                ),
            )

            app._cancel.set()
            completed.set()
            worker.join(1.0)

            self.assertFalse(worker.is_alive())
            self.assertEqual(state_store.state.registry, {})

    def test_shutdown_releases_mutex_after_late_bootstrap_exit(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            mutex = _Mutex()
            app, _ = self._application(
                Path(directory),
                mutex=mutex,
                shutdown_join=0.005,
            )
            release_worker = threading.Event()
            worker = threading.Thread(target=release_worker.wait)
            worker.start()
            app._bootstrap_thread = worker
            app._mutex_owned = True

            app.shutdown()

            self.assertTrue(app._cancel.is_set())
            self.assertEqual(mutex.release_calls, 0)
            self.assertTrue(app._mutex_owned)

            # Even after the bootstrap exits, release must serialize with a
            # state writer before the next launcher can acquire the mutex.
            app._state_lock.acquire()
            try:
                release_worker.set()
                worker.join(1.0)
                self.assertFalse(worker.is_alive())
                self.assertFalse(mutex.released.wait(0.02))
                self.assertEqual(mutex.release_calls, 0)
            finally:
                app._state_lock.release()

            self.assertTrue(mutex.released.wait(1.0))
            self.assertEqual(mutex.release_calls, 1)
            self.assertFalse(app._mutex_owned)
            waiter = app._mutex_release_waiter
            self.assertIsNotNone(waiter)
            assert waiter is not None
            waiter.join(1.0)
            self.assertFalse(waiter.is_alive())


if __name__ == "__main__":
    unittest.main()
