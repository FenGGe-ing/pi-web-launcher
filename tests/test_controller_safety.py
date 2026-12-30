"""Controller races using in-memory services and npm, never an OS process."""

from __future__ import annotations

import socket
import tempfile
import threading
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, PropertyMock, patch

from piweb_launcher import app, backend
from piweb_launcher.backend import BackendEvent, BackendSnapshot
from piweb_launcher.models import PIWEB_PACKAGE, PackageState, RegistryResult
from piweb_launcher.settings import LauncherSettings

if __package__:
    from . import test_app as fixtures
    from .test_workbench_app import _Backend, _Workbench
else:
    import test_app as fixtures
    from test_workbench_app import _Backend, _Workbench


class ControllerSafetyTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.settings = fixtures._SettingsStore(LauncherSettings("127.0.0.1", 42110, False, False))
        self.packages = fixtures._PackageManager(
            root / "npm", local_complete=True, offline=False, latest_version="2.0.0",
        )
        self.probe = self.enterContext(patch.object(app, "_port_problem", return_value=""))
        self.enterContext(
            patch.object(backend, "is_piweb_ready", return_value=False, create=True)
        )
        # Exercise the real workbench contract when available, and keep the
        # controller suite runnable with an older native window.
        if not hasattr(app.WindowHandlers, "on_recheck"):
            self.enterContext(patch.object(app, "WindowHandlers", side_effect=lambda **kw: SimpleNamespace(
                **kw, on_recheck=None, on_check_updates=None,
            )))
        self.app = app.PiWebApplication(
            data_root=root, settings_store=self.settings, environ={"APPDATA": str(root)},
            runtime_factory=lambda **kw: fixtures._RuntimeManager(root),
            package_factory=lambda *a, **kw: self.packages,
            backend_factory=_Backend, window_factory=_Workbench, mutex=fixtures._Mutex(),
            registry_fast_wait=1.0, registry_timeout=1.0,
        )
        self.addCleanup(self.app.shutdown)
        self.service = self.app.backend
        self.actions = self.app.window.handlers
        self.model = self.app.window.model

    def test_automatic_update_skips_files_but_can_attach_to_existing_service(self):
        self.actions.on_auto_update_changed(True)
        self.probe.return_value = "端口占用"
        original = self.service._start

        def attach(*args, **kwargs):
            self.service.existing_service = True
            return original(*args, **kwargs)

        self.service.start.side_effect = attach
        self.app._bootstrap()
        self.assertTrue(self.model["shared"])
        self.assertIn("localhost:30141", self.model["update_summary"])
        self.assertEqual(self.packages.install_calls, 0)
        self.assertEqual(self.service.opens, ["http://localhost:30141"])

    def test_missing_package_requires_idle_port_and_can_be_repaired_on_retry(self):
        self.packages.latest = {
            name: RegistryResult(name, "1.0.0") for name in self.packages.local
        }
        self.packages.local[PIWEB_PACKAGE.name] = PackageState(PIWEB_PACKAGE.name, False)
        self.probe.return_value = "端口待核对"
        self.app._bootstrap_guarded()
        self.assertIn("端口待核对", self.model["error"])
        self.service.start.assert_not_called()
        self.assertEqual(self.packages.install_calls, 0)
        self.probe.return_value = ""
        self.actions.on_toggle_service("localhost", 30141, True)
        self.assertEqual(self.packages.install_calls, 1)
        self.service.start.assert_called_once()
        self.assertFalse(self.service.opens)

    def _detach_two_services(self):
        first = ("localhost", 30141)
        second = ("127.0.0.1", 42002)
        self.service.existing_service = True
        self.app._bootstrap()
        self.actions.on_toggle_service("", 0, False)
        self.actions.on_target_changed(*second, True)
        self.service.existing_service = True
        self.actions.on_toggle_service(*second, True)
        self.assertTrue(self.model["shared"])
        self.actions.on_toggle_service("", 0, False)
        return first

    def test_can_start_another_service_but_updates_wait_for_every_detached_address(self):
        first = self._detach_two_services()
        # A slow HTTP response on the first address must not look like a stop.
        self.probe.side_effect = lambda *args: "仍在监听" if args == first else ""
        self.actions.on_check_updates()
        self.assertIn("localhost:30141", self.app.window.statuses[-1][1])
        self.assertEqual(self.packages.install_calls, 0)
        self.assertEqual(self.packages.check_calls, 0)
        self.probe.side_effect = None
        self.actions.on_check_updates()
        self.assertEqual(self.packages.install_calls, 2)
        self.assertEqual(self.service.start.call_count, 2)
        self.assertFalse(self.model["active_url"])

    def test_detached_address_can_reopen_during_registry_query(self):
        first = self._detach_two_services()
        self.probe.side_effect = lambda *target: (
            "已恢复监听" if target == first and self.packages.check_calls else ""
        )
        self.actions.on_check_updates()
        self.assertEqual(self.packages.check_calls, 1)
        self.assertEqual(self.packages.install_calls, 0)
        self.assertIn("localhost:30141", self.app.window.statuses[-1][1])
        # A blocked address must still be protected on the next attempt.
        self.actions.on_check_updates()
        self.assertEqual(self.packages.check_calls, 1)
        self.assertEqual(self.packages.install_calls, 0)

    def test_all_idle_addresses_allow_updates_and_old_targets_are_released(self):
        first = self._detach_two_services()
        self.actions.on_check_updates()
        self.assertEqual(self.packages.install_calls, 2)
        self.assertFalse(self.model["active_url"])
        self.probe.reset_mock()
        self.actions.on_check_updates()
        self.assertEqual(self.packages.check_calls, 2)
        self.assertNotIn(first, [call.args for call in self.probe.call_args_list])

    def test_automatic_update_rechecks_previous_address_between_packages(self):
        first = self._detach_two_services()
        self.actions.on_auto_update_changed(True)
        self.probe.side_effect = lambda *target: (
            "已恢复监听" if target == first and self.packages.install_calls else ""
        )
        self.app._bootstrap()
        self.assertEqual(self.packages.install_calls, 1)
        self.assertIn("localhost:30141", self.model["update_summary"])

    def test_guard_is_repeated_before_the_second_install(self):
        self.actions.on_auto_update_changed(True)
        self.probe.side_effect = lambda *a: "服务刚启动" if self.packages.install_calls else ""
        self.app._bootstrap()
        self.assertEqual(self.packages.install_calls, 1)
        self.assertIn("服务刚启动", self.model["update_summary"])

    def test_one_start_and_ready_per_generation_preserving_warnings_and_output(self):
        def start(*args, **kwargs):
            self.service.on_event(BackendEvent("starting", "正在启动 PiWeb 后端"))
            self.service.on_event(BackendEvent("warning", "示例警告"))
            self.service.on_output("后端原始输出")
            self.service.on_event(BackendEvent("ready", "PiWeb 服务已就绪"))
            return self.service._start(*args, **kwargs)

        self.service.start.side_effect = start
        self.app._bootstrap()
        self.actions.on_toggle_service("", 0, False)
        self.actions.on_toggle_service("localhost", 30141, True)
        self.service.on_event(BackendEvent("failed", "退出 25"))
        lines = self.app.window.events
        for milestone in ("正在启动 PiWeb", "已就绪", "示例警告"):
            self.assertEqual(sum(milestone in line for line in lines), 2, lines)
        self.assertIn("退出 25", lines[-1])
        self.assertEqual(self.app.window.output, ["后端原始输出"] * 2)

    def test_delayed_unavailable_registry_does_not_claim_no_updates(self):
        self.actions.on_auto_update_changed(True)
        completed = threading.Event()
        holder = {"error": OSError("离线")}
        self.app._start_registry_probe = lambda *a: (completed, holder, 0)
        finish = self.app._schedule_late_registry_result
        threads = []

        def schedule(*args):
            threads.append(finish(*args))
            return threads[-1]

        self.app._schedule_late_registry_result = schedule
        try:
            self.app._bootstrap()
            self.assertIn("后台检查中", self.model["update_summary"])
            self.assertIn("本次使用本地版本", self.model["update_summary"])
        finally:
            completed.set()
            for worker in threads:
                worker.join(2)
        summary = self.model["update_summary"]
        self.assertIn("联网检查未完成", summary)
        self.assertIn("本次使用本地版本", summary)
        self.assertNotIn("无需更改", summary)
        self.assertNotIn("最新", summary)

    def test_stale_verify_after_failed_never_starts_a_disabled_custom_target(self):
        self.app._bootstrap()
        self.service.is_ready = Mock(return_value=False)
        self.actions.on_open_web()
        self.assertTrue(self.model["uncertain"])
        queued = self.actions.on_recheck
        self.service.started = False
        self.service.on_event(BackendEvent("failed", "退出 23"))
        queued()
        self.actions.on_recheck()
        self.assertIn("23", self.model["error"])
        self.assertFalse(self.model["uncertain"])
        self.assertFalse(self.model["active_url"])
        self.service.start.assert_called_once()
        self.assertEqual(self.service.target, ("localhost", 30141))
        self.assertEqual(self.packages.check_calls, 0)

    def test_failed_during_recheck_wins_over_late_healthy_snapshot(self):
        self.app._bootstrap()
        previous = self.service.snapshot()
        self.service.is_ready = Mock(return_value=False)
        self.actions.on_open_web()

        def stale_snapshot():
            self.service.started = False
            self.service.on_event(BackendEvent("failed", "退出 24"))
            return previous

        self.service.snapshot = stale_snapshot
        self.actions.on_recheck()
        self.assertIn("24", self.model["error"])
        self.assertFalse(self.model["busy"])
        self.assertFalse(self.model["active_url"])
        self.service.start.assert_called_once()

    def test_lost_url_after_submission_requires_recheck_not_a_restart(self):
        self.service.start.side_effect = None
        self.service.start.return_value = True
        with patch.object(type(self.service), "url", new_callable=PropertyMock,
                          side_effect=OSError("无法读取启动回执")):
            self.app._bootstrap_guarded()
        self.assertTrue(self.model["uncertain"])
        self.assertIn("无法读取启动回执", self.model["error"])
        self.assertFalse(self.model["can_stop_owned"])
        self.actions.on_check_updates()
        self.service.started = True
        self.actions.on_recheck()
        self.service.start.assert_called_once()
        self.assertFalse(self.model["uncertain"])
        self.assertFalse(self.service.opens)
        self.assertEqual(self.packages.check_calls, 0)

    def _unresponsive_child(self):
        self.service.process = SimpleNamespace(pid=1, poll=lambda: None)
        self.app._bootstrap()
        self.service.is_ready = Mock(return_value=False)
        self.actions.on_open_web()
        for _ in range(2):
            self.actions.on_recheck()
            self.assertTrue(self.model["uncertain"])
            self.assertTrue(self.model["can_stop_owned"])

    def test_owned_child_can_be_stopped_and_retried_without_http(self):
        self._unresponsive_child()
        self.service.stop.side_effect = RuntimeError("未能确认退出")
        self.actions.on_toggle_service("", 0, False)
        self.assertIn("未能确认退出", self.model["error"])
        self.assertTrue(self.model["can_stop_owned"])
        self.service.stop.side_effect = self.service._stop
        self.actions.on_toggle_service("", 0, False)
        self.assertFalse(self.model["uncertain"])
        self.assertFalse(self.model["can_stop_owned"])
        self.assertEqual(self.service.stop.call_count, 2)
        self.service.start.assert_called_once()

    def test_explicit_open_rechecks_owned_child_once_and_ignores_next_target(self):
        self._unresponsive_child()
        self.actions.on_target_changed("127.0.0.1", 42002, True)
        self.service.is_ready.return_value = True
        original = self.service.snapshot

        def during_probe():
            self.actions.on_open_web()  # A second click must not queue.
            return original()

        self.service.snapshot = Mock(side_effect=during_probe)
        with patch.object(app.webbrowser, "open", return_value=True) as browser:
            self.actions.on_open_web()
            browser.assert_called_once_with("http://localhost:30141", new=2)
        self.service.snapshot.assert_called_once()
        self.assertEqual(self.service.opens, ["http://localhost:30141"])  # Initial auto-open.
        self.assertFalse(self.model["uncertain"])
        self.assertEqual(self.model["active_url"], "http://localhost:30141")
        self.assertEqual(self.settings.load().active_port, 42002)
        self.service.start.assert_called_once()
        self.assertEqual(self.packages.check_calls, 0)

    def test_ordinary_recheck_never_opens_even_after_owned_recovery(self):
        self._unresponsive_child()
        with patch.object(app.webbrowser, "open") as browser:
            self.actions.on_open_web()  # Still unresponsive.
            self.assertTrue(self.model["uncertain"])
            self.service.is_ready.return_value = True
            self.actions.on_recheck()
            browser.assert_not_called()
        self.assertFalse(self.model["uncertain"])
        self.assertEqual(self.service.opens, ["http://localhost:30141"])
        self.service.start.assert_called_once()

    def test_recovery_rejects_a_different_receipt_or_replaced_process(self):
        self._unresponsive_child()
        self.service.is_ready.return_value = True
        ready = self.service.snapshot()
        with patch.object(app.webbrowser, "open") as browser:
            for fields in (
                dict(existing_service=True, pid=None), dict(pid=2), dict(running=False),
                dict(port=42002), dict(url="http://127.0.0.1:42002"),
            ):
                with self.subTest(fields=fields):
                    self.service.snapshot = Mock(return_value=replace(ready, **fields))
                    self.actions.on_open_web()
                    self.service.snapshot.assert_called_once()
                    self.assertTrue(self.model["uncertain"])
                    self.assertFalse(self.model["active_url"])

            with patch.object(self.service, "target", ("127.0.0.1", 42002)):
                self.service.snapshot.reset_mock()
                self.actions.on_open_web()
                self.service.snapshot.assert_not_called()

            def same_pid():
                self.service.process = SimpleNamespace(pid=ready.pid, poll=lambda: None)
                return ready

            self.service.snapshot = Mock(side_effect=same_pid)
            self.actions.on_open_web()
            browser.assert_not_called()
        self.assertTrue(self.model["uncertain"])
        self.assertFalse(self.model["can_stop_owned"])
        self.assertEqual(self.service.opens, ["http://localhost:30141"])
        self.service.start.assert_called_once()

    def test_recovery_discards_ready_reply_after_failure(self):
        self._unresponsive_child()
        self.service.is_ready.return_value = True
        ready = self.service.snapshot()

        def changed():
            self.service.on_event(BackendEvent("failed", "退出 29"))
            return ready

        self.service.snapshot = Mock(side_effect=changed)
        with patch.object(app.webbrowser, "open") as browser:
            self.actions.on_open_web()
            self.assertIn("退出 29", self.model["error"])
            self.assertFalse(self.model["active_url"])
            browser.assert_not_called()
        self.assertEqual(self.service.opens, ["http://localhost:30141"])
        self.service.start.assert_called_once()

    def test_change_after_recheck_cannot_authorize_current_or_later_open(self):
        self._unresponsive_child()
        self.service.is_ready.return_value = True
        recheck = self.app._recheck

        def moved(generation):
            verified = recheck(generation)
            self.service.target = ("127.0.0.1", 42002)
            return verified

        with patch.object(app.webbrowser, "open") as browser:
            with patch.object(self.app, "_recheck", side_effect=moved):
                self.actions.on_open_web()
            self.actions.on_open_web()
            browser.assert_not_called()
        self.assertTrue(self.model["uncertain"])
        self.assertFalse(self.model["active_url"])
        self.assertEqual(self.service.opens, ["http://localhost:30141"])

    def test_recovery_discards_ready_reply_after_exit(self):
        self._unresponsive_child()
        self.service.is_ready.return_value = True
        ready = self.service.snapshot()

        def closing():
            self.actions.on_exit()
            return ready

        self.service.snapshot = Mock(side_effect=closing)
        with patch.object(app.webbrowser, "open") as browser:
            self.actions.on_open_web()
            self.assertTrue(self.app._cancel.is_set())
            self.assertFalse(self.model["active_url"])
            browser.assert_not_called()
        self.assertEqual(self.service.opens, ["http://localhost:30141"])
        self.service.start.assert_called_once()

    def test_uncertain_stop_rejects_replaced_handle_even_with_the_same_pid(self):
        self._unresponsive_child()
        self.service.process = SimpleNamespace(pid=1, poll=lambda: None)
        self.actions.on_toggle_service("", 0, False)
        self.actions.on_recheck()
        self.service.stop.assert_not_called()
        self.assertFalse(self.model["can_stop_owned"])
        self.assertTrue(self.model["uncertain"])
        self.assertIn("身份", self.model["error"])

    def test_uncertain_shared_service_never_offers_owned_stop(self):
        self.service.existing_service = True
        self.app._bootstrap()
        self.service.is_ready = Mock(return_value=False)
        self.actions.on_open_web()
        self.actions.on_recheck()
        self.assertFalse(self.model["can_stop_owned"])
        self.service.is_ready.return_value = True
        with patch.object(app.webbrowser, "open") as browser:
            self.actions.on_open_web()
            browser.assert_not_called()
        self.assertTrue(self.model["uncertain"])
        self.assertEqual(self.service.opens, ["http://localhost:30141"])
        self.actions.on_toggle_service("", 0, False)
        self.service.stop.assert_not_called()
        self.service.start.assert_called_once()

    def test_unresponsive_attachment_allows_updates_only_after_real_shutdown(self):
        self.service.existing_service = True
        self.app._bootstrap()
        self.service.is_ready = Mock(return_value=False)
        self.service.snapshot = Mock(return_value=BackendSnapshot(
            False, False, False, *self.service.target, None, self.service.url,
        ))
        self.probe.return_value = "仍在监听"
        self.actions.on_open_web()
        self.actions.on_recheck()
        self.assertTrue(self.model["uncertain"])
        self.assertIn("仍在监听", self.model["error"])
        self.actions.on_check_updates()
        self.assertEqual(self.packages.install_calls, 0)
        self.probe.return_value = ""
        self.actions.on_recheck()
        self.assertFalse(self.model["uncertain"])
        self.service.stop.assert_not_called()
        self.service.start.assert_called_once()
        self.actions.on_check_updates()
        self.assertEqual(self.packages.install_calls, 2)

    def test_exit_precedes_slow_final_save_and_cancels_automatic_browser(self):
        started, release = threading.Event(), threading.Event()
        original = self.service._start

        def delayed(*args, **kwargs):
            started.set()
            release.wait(3)
            return original(*args, **kwargs)

        def save(settings):
            release.set()
            worker.join(2)
            self.assertFalse(worker.is_alive())
            self.settings.settings = settings

        self.service.start.side_effect = delayed
        worker = threading.Thread(target=self.app._bootstrap_guarded)
        worker.start()
        try:
            self.assertTrue(started.wait(2))
            with self.app._operation_lock:
                close = threading.Thread(target=self.actions.on_exit)
                close.start()
                close.join(1)
                self.assertFalse(close.is_alive())
            self.settings.save = save
            self.actions.on_target_changed("127.0.0.1", 42001, True)
            self.assertEqual(self.settings.load().active_port, 42001)
            self.assertFalse(self.service.opens)
            self.service.stop.assert_called_once()
        finally:
            release.set()
            worker.join(3)


class PortProbeTests(unittest.TestCase):
    def test_unresolvable_address_cannot_authorize_install(self):
        with patch.object(socket, "getaddrinfo", side_effect=socket.gaierror()):
            self.assertIn("解析", app._port_problem("unresolved.invalid", 41000))

    def test_localhost_and_wildcard_block_then_release_without_listening(self):
        # Only bind ephemeral sockets in this process. Never open a listener.
        with socket.socket() as held:
            held.bind(("127.0.0.1", 0))
            port = held.getsockname()[1]
            for host in ("127.0.0.1", "localhost", "0.0.0.0"):
                self.assertTrue(app._port_problem(host, port))
        self.assertFalse(app._port_problem("localhost", port))
        with socket.socket() as next_owner:
            next_owner.bind(("127.0.0.1", port))
