"""Controller regressions. No real Node, registry, browser, HWND or OS process."""

from __future__ import annotations

import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from piweb_launcher import app, backend
from piweb_launcher.backend import BackendEvent, BackendSnapshot, build_url
from piweb_launcher.models import PIWEB_PACKAGE, PI_AGENT_PACKAGE, PackageState, RegistryResult
from piweb_launcher.settings import LauncherSettings, SettingsStore

if __package__:
    from . import test_app as fixtures
else:
    import test_app as fixtures


class _Workbench(fixtures._Window):
    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.model = {}
        self.output = []
        self.events = []
        self.busy = False

    def set_busy(self, busy, detail=None):
        self.busy = busy

    def set_workbench(self, **changes):
        self.model.update(changes)

    def append_launcher_output(self, line):
        self.events.append(line)

    def append_backend_output(self, line):
        self.output.append(line)


class _Backend(fixtures._Backend):
    """The controller owns callbacks, the backend owns identity/health checks."""

    def __init__(self, path, *, on_output, on_event):
        super().__init__()
        self.on_output, self.on_event = on_output, on_event
        self.existing_service = False
        self.target = ("localhost", 30141)
        self.opens = []
        self.start = Mock(side_effect=self._start)
        self.stop = Mock(side_effect=self._stop)
        self.close = Mock()
        self.open_log = Mock()

    @property
    def url(self):
        return build_url(*self.target)

    def _start(self, runtime, entry, host, port, env, *, extra_args):
        self.target = (host, port)
        self.started = True
        self.on_event(BackendEvent("existing" if self.existing_service else "ready", self.url))
        return True

    def _stop(self):
        self.started = self.existing_service = False

    def open_web(self):
        self.opens.append(self.url)
        return True

    def snapshot(self):
        return BackendSnapshot(
            self.started, self.is_ready(), self.existing_service, *self.target,
            1 if self.started and not self.existing_service else None, self.url,
        )


class WorkbenchTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        # The real bind probe has separate, ephemeral-port coverage in
        # test_controller_safety. This backend and its listeners are fakes.
        self.enterContext(patch.object(app, "_port_problem", return_value=""))
        self.ready = self.enterContext(
            patch.object(backend, "is_piweb_ready", return_value=False, create=True)
        )
        self.settings = SettingsStore(self.root / "settings.json")
        self.manager = fixtures._PackageManager(
            self.root / "npm", local_complete=True, offline=False,
        )
        self.runtime = fixtures._RuntimeManager(self.root)
        self.runtime_factory = Mock(return_value=self.runtime)
        self.mutex = fixtures._Mutex()

    def make_app(self, backend_factory=_Backend):
        self.app = app.PiWebApplication(
            data_root=self.root, environ={"APPDATA": str(self.root)},
            settings_store=self.settings, window_factory=_Workbench,
            runtime_factory=self.runtime_factory, package_factory=lambda *a, **kw: self.manager,
            backend_factory=backend_factory, mutex=self.mutex, registry_fast_wait=0.3,
            registry_timeout=0.5, shutdown_join=0.1,
        )
        self.addCleanup(self.app.shutdown)
        self.window = self.app.window
        self.model = self.window.model
        self.backend = self.app.backend
        self.handlers = self.window.handlers

    def start(self, *, auto_update=False):
        self.settings.save(LauncherSettings(auto_update=auto_update))
        self.make_app()
        self.app._bootstrap_guarded()
        self.assertTrue(self.window.running, self.window.statuses)

    def stop(self):
        # A half-edited target must never stop a different service or prevent stop.
        self.handlers.on_toggle_service("", 0, False)
        self.assertFalse(self.window.running)
        self.assertFalse(self.model["active_url"])

    def update_to(self, version):
        self.manager.latest = {
            name: RegistryResult(name, version) for name in self.manager.local
        }

    def test_optional_handlers_and_incremental_state(self):
        # Also exercise the new handler contract on a checkout with the old UI.
        with patch.object(app, "WindowHandlers", side_effect=lambda **kw: SimpleNamespace(
            **kw, on_theme_changed=None, on_check_updates=None
        )):
            self.start()
        self.assertEqual(self.model["theme"], "light")
        self.assertEqual(self.model["node_version"], "24.1.0")
        self.assertEqual(self.model["git_version"], "2.50.0")
        self.assertEqual(self.model["pi_version"], "1.0.0")
        self.assertEqual(self.model["web_version"], "1.0.0")
        self.assertEqual(self.model["operation"], "")
        self.assertEqual(self.backend.opens, ["http://localhost:30141"])
        self.assertEqual(self.backend.start.call_args.kwargs["extra_args"], ("--no-open",))
        self.handlers.on_theme_changed("dark")
        self.handlers.on_check_updates()
        self.assertEqual(self.manager.check_calls, 0)
        self.assertEqual(self.model["theme"], "dark")
        self.handlers.on_open_log()
        self.backend.open_log.assert_called_once()
        self.assertTrue(any("就绪" in line for line in self.window.events))

    def test_actual_target_stays_until_restart_and_manual_start_never_opens(self):
        self.start()
        self.handlers.on_target_changed("::", 41000, True)
        self.assertEqual(self.model["active_url"], "http://localhost:30141")
        self.handlers.on_open_web()
        self.assertEqual(self.backend.opens, ["http://localhost:30141"] * 2)
        self.stop()
        self.handlers.on_open_web()
        self.handlers.on_toggle_service("::", 41000, True)
        self.assertEqual(self.model["active_url"], "http://[::1]:41000")
        self.assertEqual(len(self.backend.opens), 2)
        self.handlers.on_open_web()
        self.assertEqual(self.backend.opens[-1], self.model["active_url"])

    def test_detach_does_not_reopen_or_update_external_service(self):
        self.make_app()
        self.backend.existing_service = True
        self.app._bootstrap()
        self.assertTrue(self.model["shared"])
        self.handlers.on_target_changed("127.0.0.1", 41000, True)
        self.stop()
        self.assertIn("外部服务未停止", self.window.statuses[-1][1])
        self.handlers.on_open_web()
        self.assertEqual(len(self.backend.opens), 1)
        self.ready.return_value = True
        self.app._on_check_updates()
        self.ready.assert_called_once_with("localhost", 30141)
        self.assertEqual(self.manager.check_calls, 1)
        self.assertEqual(self.manager.install_calls, 0)

    def test_conflicting_listener_is_not_opened(self):
        self.make_app()
        self.backend.start.side_effect = None
        self.backend.start.return_value = False
        self.backend.last_error = "30141 端口被占用，无法确认 Pi Web"
        self.app._bootstrap_guarded()
        self.assertIn("无法确认 Pi Web", self.model["error"])
        self.assertFalse(self.model["active_url"])
        self.assertFalse(self.window.busy)
        self.handlers.on_open_web()
        self.assertFalse(self.backend.opens)

    def test_duplicate_launcher_uses_piweb_health_and_skips_bootstrap(self):
        for healthy in (False, True):
            with self.subTest(healthy=healthy):
                self.mutex.acquire = Mock(return_value=False)
                self.make_app()
                self.ready.reset_mock()
                self.ready.return_value = healthy
                with patch.object(app.webbrowser, "open") as browser:
                    self.assertEqual(self.app.run(), 0)
                    self.ready.assert_called_once_with("localhost", 30141)
                    if healthy:
                        browser.assert_called_once_with("http://localhost:30141", new=2)
                    else:
                        browser.assert_not_called()
                self.runtime_factory.assert_not_called()
                self.backend.start.assert_not_called()

    def test_exit_during_duplicate_launcher_probe_suppresses_browser(self):
        self.mutex.acquire = Mock(return_value=False)
        self.make_app()

        def ready_after_exit(*args, **kwargs):
            self.handlers.on_exit()
            return True

        self.ready.side_effect = ready_after_exit
        with patch.object(app.webbrowser, "open") as browser:
            self.assertEqual(self.app.run(), 0)
            self.ready.assert_called_once()
            browser.assert_not_called()
            self.runtime_factory.assert_not_called()

    def test_exit_during_final_health_probe_suppresses_auto_and_manual_open(self):
        self.settings.save(LauncherSettings(auto_update=False))
        self.runtime.info.node_exe.touch()
        self.manager.npm_prefix.mkdir()
        self.manager.local[PIWEB_PACKAGE.name].entry_path.touch()
        for manual in (False, True):
            with (
                self.subTest(manual=manual),
                patch.object(backend, "_probe_piweb", return_value=True),
                patch.object(app.webbrowser, "open", return_value=True) as browser,
            ):
                self.make_app(backend.BackendManager)
                self.ready.side_effect = None
                self.ready.return_value = True
                if manual:
                    self.app._bootstrap()
                    browser.assert_called_once_with("http://localhost:30141", new=2)
                    browser.reset_mock()
                self.ready.reset_mock()

                def finish_probe(*args, **kwargs):
                    # The manual action checks once before open_web's snapshot.
                    if self.ready.call_count == (2 if manual else 1):
                        self.handlers.on_exit()
                    return True

                self.ready.side_effect = finish_probe
                if manual:
                    self.handlers.on_open_web()
                else:
                    self.app._bootstrap()
                self.assertTrue(self.app._cancel.is_set())
                self.assertTrue(self.backend.existing_service)  # Cleanup is still pending.
                browser.assert_not_called()
                self.assertEqual(self.model["operation"], "正在退出")

    def test_browser_and_console_failures_are_nonfatal(self):
        self.make_app()
        self.backend.open_web = Mock(return_value=False)
        self.app._bootstrap()
        self.assertIn("打开网页失败", self.window.statuses[-1][0])
        self.assertIn(self.model["active_url"], self.window.statuses[-1][1])
        self.backend.open_log.side_effect = OSError("unavailable")
        self.handlers.on_open_log()
        self.assertEqual(self.window.statuses[-1][2], "warning")
        self.assertTrue(self.window.running)
        self.assertFalse(self.model["error"])

    def test_environment_failure_can_be_retried_manually(self):
        self.runtime_factory.side_effect = [OSError("模拟环境不可用"), self.runtime]
        self.make_app()
        with patch.object(self.window, "set_service_state", wraps=self.window.set_service_state) as state:
            self.app._bootstrap_guarded()
        state.assert_called_once_with(False)
        self.assertIn("模拟环境不可用", self.model["error"])
        self.assertIn("launcher.log", self.window.statuses[-1][1])
        self.assertIn("模拟环境不可用", (self.root / "launcher.log").read_text(encoding="utf-8"))
        self.assertFalse(self.model["busy"])
        self.handlers.on_toggle_service("127.0.0.1", 41000, True)
        self.assertEqual(self.runtime_factory.call_count, 2)
        self.assertEqual(self.model["active_url"], "http://127.0.0.1:41000")
        self.assertFalse(self.model["error"])
        self.assertFalse(self.backend.opens)

    def test_manual_start_environment_exception_is_safe_to_retry(self):
        self.start()
        self.stop()
        with patch.object(self.runtime, "environment_for", side_effect=OSError("缺少组件")):
            self.handlers.on_toggle_service("localhost", 30141, True)
        self.assertFalse(self.model["uncertain"])
        self.assertFalse(self.window.busy)
        self.assertFalse(self.model["busy"])
        self.assertIn("缺少组件", self.model["error"])
        self.handlers.on_toggle_service("localhost", 30141, True)
        self.assertTrue(self.window.running)
        self.assertEqual(self.backend.start.call_count, 2)
        self.assertEqual(len(self.backend.opens), 1)

    def test_lost_start_reply_only_rechecks_original_target(self):
        self.make_app()

        def lose_reply(*args, **kwargs):
            self.handlers.on_target_changed("127.0.0.1", 41000, True)
            raise TimeoutError("未收到回执")

        self.backend.start.side_effect = lose_reply
        self.app._bootstrap_guarded()
        self.assertTrue(self.model["uncertain"])
        self.assertEqual(self.model["pending_url"], "http://localhost:30141")
        self.assertFalse(self.model["active_url"])
        self.assertIn("重新核对", self.model["error"])
        self.handlers.on_open_web()
        self.assertFalse(self.backend.opens)
        self.app._on_check_updates()
        self.assertEqual(self.manager.check_calls, 1)
        self.backend.started = True
        self.backend.target = ("localhost", 41000)
        self.handlers.on_toggle_service("localhost", 41000, True)
        self.assertTrue(self.model["uncertain"])
        self.backend.target = ("localhost", 30141)
        self.handlers.on_toggle_service("localhost", 41000, True)
        self.assertFalse(self.model["uncertain"])
        self.assertEqual(self.model["active_url"], "http://localhost:30141")
        self.assertFalse(self.model["pending_url"])
        self.backend.start.assert_called_once()
        self.assertFalse(self.backend.opens)

    def test_stop_exception_does_not_queue_restart_or_another_stop(self):
        self.start()
        self.backend.stop.side_effect = TimeoutError("停止确认超时")
        self.stop()
        self.assertTrue(self.model["uncertain"])
        self.assertFalse(self.model["busy"])
        self.backend.started = False
        self.handlers.on_toggle_service("localhost", 30141, True)
        self.assertFalse(self.model["uncertain"])
        self.assertFalse(self.window.running)
        self.backend.stop.assert_called_once()
        self.backend.start.assert_called_once()

    def test_exit_after_ready_and_stale_callbacks_across_restart(self):
        self.start()
        event, output = self.backend.on_event, self.backend.on_output
        self.backend.started = False
        event(BackendEvent("failed", "PiWeb 后端已退出，代码 23"))
        self.assertIn("23", self.model["error"])
        self.assertIn("后台命令行", self.window.statuses[-1][1])
        self.assertFalse(self.window.running)
        self.assertFalse(self.model["active_url"])
        self.handlers.on_toggle_service("localhost", 30141, True)
        event(BackendEvent("failed", "迟到的旧进程"))
        output("旧进程输出")
        self.backend.on_output("新进程输出")
        self.assertEqual(self.window.output, ["新进程输出"])
        self.assertTrue(self.window.running)
        self.assertFalse(self.model["error"])
        self.assertEqual(len(self.backend.opens), 1)

    def test_early_exit_wins_over_an_already_in_flight_success(self):
        self.make_app()

        def exit_during_start(*args, **kwargs):
            self.backend.on_event(BackendEvent("ready", "就绪"))
            self.backend.on_event(BackendEvent("failed", "退出 23"))
            return True

        self.backend.start.side_effect = exit_during_start
        self.app._bootstrap()
        self.assertIn("23", self.model["error"])
        self.assertFalse(self.model["active_url"])
        self.assertFalse(self.backend.opens)
        self.assertFalse(self.model["busy"])

    def test_manual_update_uses_current_registry_and_preserves_preferences(self):
        self.start()
        self.stop()
        self.update_to("2.0.0")
        with patch.object(self.manager, "install_exact", wraps=self.manager.install_exact) as npm:
            self.app._on_check_updates()
        self.assertEqual(
            [call.args[0].package_name for call in npm.call_args_list],
            [PI_AGENT_PACKAGE.name, PIWEB_PACKAGE.name],
        )
        self.assertIn("已安装", self.model["update_summary"])
        self.assertIn("检查于", self.model["update_summary"])
        self.assertEqual(self.model["pi_version"], "2.0.0")
        self.assertEqual(self.model["web_version"], "2.0.0")
        self.assertFalse(self.settings.load().auto_update)
        self.assertEqual(len(self.backend.opens), 1)
        self.backend.start.assert_called_once()
        self.assertFalse(self.model["busy"])
        self.assertFalse(self.window.running)
        self.app._on_check_updates()
        self.assertEqual(self.manager.check_calls, 2)
        self.assertEqual(self.manager.install_calls, 2)
        self.assertIn("无需更改", self.model["update_summary"])

    def test_manual_check_distinguishes_offline_fallback_and_failure(self):
        self.start()
        self.stop()
        with patch.object(self.manager, "check_latest", side_effect=OSError("offline")):
            self.app._on_check_updates()
        self.assertIn("无法联网", self.model["update_summary"])
        self.assertEqual(self.window.statuses[-1][2], "warning")
        self.assertFalse(self.model["error"])
        self.update_to("2.0.0")
        with patch.object(self.manager, "install_exact", side_effect=lambda decision: SimpleNamespace(
            success=False, fallback_available=True, state=decision.local
        )):
            self.app._on_check_updates()
        self.assertIn("继续使用 1.0.0", self.model["update_summary"])
        self.assertNotIn("已安装", self.model["update_summary"])
        self.assertEqual(self.model["web_version"], "1.0.0")
        self.assertFalse(self.model["error"])
        with patch.object(self.manager, "install_exact", side_effect=lambda decision: SimpleNamespace(
            success=False, fallback_available=False, state=PackageState(decision.package_name, False),
            error="模拟修复失败", output="token=hidden-sample",
        )):
            self.app._on_check_updates()
        self.assertIn("模拟修复失败", self.model["error"])
        self.assertNotIn("hidden-sample", self.model["error"])
        self.assertFalse(self.model["pi_version"])
        self.assertFalse(self.model["busy"])
        self.assertIsNone(self.app.piweb_entry)
        self.app._on_check_updates()
        self.assertEqual(self.model["pi_version"], "2.0.0")
        self.assertFalse(self.model["error"])
        self.assertEqual(len(self.backend.opens), 1)

    def test_check_refuses_a_service_that_started_while_querying(self):
        self.start()
        self.stop()
        self.update_to("2.0.0")
        # A detached manager reports no attachment, even when another
        # launcher has just occupied the same address during our query.
        self.ready.side_effect = [False, True]
        self.app._on_check_updates()
        self.assertEqual(self.manager.install_calls, 0)
        self.assertIn("未应用", self.model["update_summary"])
        self.assertFalse(self.model["busy"])

    def test_fresh_cache_shows_time_and_manual_check_bypasses_cache(self):
        self.start(auto_update=True)
        self.app.shutdown()
        self.make_app()
        self.app._bootstrap()
        self.assertEqual(self.manager.check_calls, 1)
        self.assertIn("6 小时缓存", self.model["update_summary"])
        self.stop()
        self.update_to("2.0.0")
        self.app._on_check_updates()
        self.assertEqual(self.manager.check_calls, 2)
        self.assertEqual(self.model["web_version"], "2.0.0")

    def test_disabled_checks_show_last_verified_time_without_network(self):
        self.start(auto_update=True)
        self.handlers.on_auto_update_changed(False)
        self.app.shutdown()
        self.make_app()
        self.app._bootstrap()
        self.assertEqual(self.manager.check_calls, 1)
        self.assertIn("上次检查", self.model["update_summary"])
        self.assertIn("自动更新已关闭", self.model["update_summary"])
        self.assertNotIn("6 小时缓存", self.model["update_summary"])

    def test_advisory_state_write_errors_warn_without_stopping_verified_packages(self):
        self.make_app()

        def discover(**kwargs):
            kwargs["state_saver"](kwargs["state"])
            return self.runtime

        self.runtime_factory.side_effect = discover
        with patch.object(self.app.state_store, "save", side_effect=PermissionError):
            self.app._bootstrap_guarded()
        self.assertTrue(self.window.running)
        self.assertFalse(self.model["error"])
        self.assertIn("版本缓存保存失败", self.model["update_summary"])
        self.assertIn("环境缓存保存失败", self.window.statuses[-1][1])
        self.assertEqual(self.window.statuses[-1][2], "warning")

    def test_late_probe_cannot_overwrite_a_newer_check_or_service(self):
        self.start()
        self.stop()
        wait = threading.Event()
        worker = self.app._schedule_late_registry_result(
            self.manager, self.manager.inspect_all(),
            (wait, {"results": dict(self.manager.latest)}, time.monotonic()),
        )
        try:
            self.update_to("2.0.0")
            self.app._on_check_updates()
            latest = self.model["update_summary"]
            status = self.window.statuses[-1]
        finally:
            wait.set()
            worker.join(2)
        self.assertFalse(worker.is_alive())
        self.assertEqual(self.app.state.registry[PIWEB_PACKAGE.name].version, "2.0.0")
        self.assertEqual(self.model["update_summary"], latest)
        self.assertEqual(self.window.statuses[-1], status)

    def test_busy_operation_rejects_repeated_clicks_without_queueing(self):
        self.start()
        self.stop()
        started, release = threading.Event(), threading.Event()

        def check(*args, **kwargs):
            started.set()
            release.wait(3)
            return self.manager.latest

        with patch.object(self.manager, "check_latest", side_effect=check) as calls:
            worker = threading.Thread(target=self.app._on_check_updates)
            worker.start()
            try:
                self.assertTrue(started.wait(2))
                self.assertTrue(self.model["busy"])
                self.app._on_check_updates()
                self.handlers.on_toggle_service("localhost", 30141, True)
                self.handlers.on_open_web()
                self.assertTrue(self.window.busy)
            finally:
                release.set()
                worker.join(2)
            self.assertFalse(worker.is_alive())
            calls.assert_called_once()
        self.backend.start.assert_called_once()
        self.assertFalse(self.window.running)
        self.assertFalse(self.model["busy"])

    def test_close_cancels_immediately_and_reaps_once_after_ui_returns(self):
        self.make_app()
        in_start, finish = threading.Event(), threading.Event()
        order = []

        def start(*args, **kwargs):
            in_start.set()
            finish.wait(3)
            return True

        def run():
            self.assertTrue(in_start.wait(2))
            self.handlers.on_exit()
            self.handlers.on_exit()
            self.assertTrue(self.app._cancel.is_set())
            self.assertEqual(self.model["operation"], "正在退出")
            order.append("loop returned")
            return 0

        def close():
            order.append("close")
            finish.set()

        self.window.run = run
        self.backend.start.side_effect = start
        self.backend.close.side_effect = close
        self.assertEqual(self.app.run(), 0)
        self.app.shutdown()
        self.assertEqual(order, ["loop returned", "close"])
        self.backend.close.assert_called_once()
        self.assertEqual(self.mutex.release_calls, 1)
        self.assertFalse(self.backend.opens)
        self.assertFalse(self.model["active_url"])

    def test_close_failure_reported_without_leaking_mutex(self):
        self.make_app()
        self.backend.close.side_effect = OSError("模拟无法回收")
        self.window.run = lambda: (self.handlers.on_exit() or 0)
        with self.assertRaisesRegex(RuntimeError, "未能确认"):
            self.app.run()
        self.assertIn("模拟无法回收", self.model["error"])
        self.assertIn("launcher.log", self.window.statuses[-1][1])
        self.assertTrue(self.mutex.released.wait(2))

    def test_settings_round_trip_preserves_custom_target_and_theme(self):
        self.start()
        self.handlers.on_target_changed("pi.example", 41001, True)
        self.app._on_theme_changed("dark")
        self.handlers.on_auto_update_changed(True)
        self.handlers.on_target_changed("pi.example", 41001, False)
        self.assertEqual(self.settings.load(), LauncherSettings("pi.example", 41001, False, True, "dark"))
        self.assertEqual((self.app.settings.active_host, self.app.settings.active_port),
                         ("localhost", 30141))
        self.app.shutdown()
        self.make_app()
        self.assertEqual(self.model["theme"], "dark")
        with self.assertRaises(ValueError):
            self.handlers.on_target_changed("", 99999, True)
        self.assertEqual(self.settings.load().port, 41001)

    def test_damaged_settings_never_start_or_write_defaults(self):
        damaged = b"{incomplete"
        self.settings.path.write_bytes(damaged)
        self.make_app()
        self.assertIn("修复", self.model["error"])
        original = self.window.statuses[-1]
        self.handlers.on_open_web()
        self.assertEqual(self.window.statuses[-1], original)
        self.assertIn("settings.json", self.model["error"])
        self.assertFalse(self.backend.opens)
        with self.assertRaises(ValueError):
            self.handlers.on_auto_update_changed(False)
        with self.assertRaises(ValueError):
            self.app._on_theme_changed("dark")
        self.handlers.on_toggle_service("localhost", 30141, True)
        self.assertEqual(self.window.statuses[-1], original)
        self.assertIn("修复", self.model["error"])
        self.assertEqual(self.app.run(), 0)
        self.assertEqual(self.settings.path.read_bytes(), damaged)
        self.runtime_factory.assert_not_called()
        self.backend.start.assert_not_called()

    def test_save_failure_propagates_to_ui_and_does_not_publish_failed_values(self):
        self.start()
        with patch.object(self.settings, "save", side_effect=OSError("模拟只读目录")):
            with self.assertRaisesRegex(ValueError, "设置未保存"):
                self.app._on_theme_changed("dark")
            self.assertEqual(self.model["theme"], "light")
            self.assertIn("模拟只读目录", self.model["error"])
            self.assertEqual(self.settings.load().theme, "light")
        self.app._on_theme_changed("dark")
        self.assertFalse(self.model["error"])
        self.assertEqual(self.settings.load().theme, "dark")

    def test_retrying_settings_does_not_hide_a_later_process_failure(self):
        self.start()
        with patch.object(self.settings, "save", side_effect=OSError("模拟只读目录")):
            with self.assertRaises(ValueError):
                self.app._on_theme_changed("dark")
        self.backend.on_event(BackendEvent("failed", "退出 23"))
        self.app._on_theme_changed("dark")
        self.assertIn("23", self.model["error"])
        self.assertFalse(self.window.running)

    def test_log_and_exception_redaction_and_bounds(self):
        self.start()
        for line in (
            "Authorization: Bearer hidden-sample",
            '{"api_key":"hidden-sample"}',
            "https://user:hidden-sample@sample.invalid/health?data=hidden-sample",
            r"C:\Users\hidden-sample\AppData\Local",
            "hidden-sample@example.invalid",
            "--password hidden-sample",
        ):
            self.backend.on_output(line)
            self.backend.on_event(BackendEvent("warning", line))
            self.app._record_exception("测试", OSError(line))
        self.backend.on_output("\x1b[31m就绪\x1b[0m\r\n" + "长行 " * 5000)
        self.assertEqual(len(self.window.output[-1]), 1024)
        self.assertTrue(self.window.output[-1].startswith("就绪"))
        self.assertNotIn("hidden-sample", str(self.window.output))
        self.assertNotIn("hidden-sample", str(self.window.events))
        self.assertNotIn("hidden-sample", (self.root / "launcher.log").read_text(encoding="utf-8"))
        self.assertEqual(self.window.statuses[-1][2], "success")


class PreviewTests(unittest.TestCase):
    def test_launcher_preview_and_smoke_do_not_bootstrap(self):
        for state, title, running in (
            ("starting", "正在启动 PiWeb", None),
            ("stopped", "PiWeb 已停止", False),
            ("error", "PiWeb 后端启动失败", False),
            ("custom", "PiWeb 已就绪", True),
            ("success", "正在复用已有服务", True),
            ("shared", "正在复用已有服务", True),  # Unknown states use the original default.
            (None, None, None),  # Smoke test.
        ):
            env = {"PIWEB_LAUNCHER_SMOKE_TEST": "1"}
            if state is not None:
                env = {
                    "PIWEB_LAUNCHER_UI_PREVIEW": "1",
                    "PIWEB_LAUNCHER_UI_PREVIEW_STATE": state,
                    "PIWEB_LAUNCHER_UI_PREVIEW_AUTO_UPDATE": "0",
                    "PIWEB_PREVIEW_STATE": "shared",  # Stale workbench option must not win.
                }
            with (
                self.subTest(state=state),
                patch.dict(os.environ, env, clear=True),
                patch.object(app, "ModernPiWebWindow") as window,
                patch.object(app, "PiWebApplication") as controller,
                patch.object(app.threading, "Timer"),
                patch.object(app, "_show_fatal_error") as fatal,
            ):
                window.return_value.run.return_value = 0
                self.assertEqual(app.main(), 0)
                controller.assert_not_called()
                fatal.assert_not_called()
                if state is None:
                    window.return_value.set_status.assert_not_called()
                    continue
                self.assertFalse(window.call_args.kwargs["auto_update"])
                preview = window.return_value
                preview.set_status.assert_called_once()
                self.assertEqual(preview.set_status.call_args.args[0], title)
                if running is None:
                    preview.set_busy.assert_called_once_with(True, "正在等待 PiWeb 服务端口")
                    preview.set_service_state.assert_not_called()
                else:
                    preview.set_service_state.assert_called_once_with(running)
                if state == "custom":
                    preview.set_active_target.assert_called_once_with("127.0.0.1", 41000, True)
