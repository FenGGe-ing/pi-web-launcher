"""Exercise the compact launcher with in-memory controls and fake callbacks."""

import os
import threading
import unittest
from unittest.mock import Mock, patch

from piweb_launcher import ui
from piweb_launcher.ui import ModernPiWebWindow, WindowHandlers


class ControllerBridgeTests(unittest.TestCase):
    def window(self, **callbacks):
        with (patch.dict(os.environ, {}, clear=True), patch.object(ui, "_enable_dpi_awareness"),
              patch.object(ui, "_register_window_class"), patch.object(ModernPiWebWindow, "_create_window")):
            w = ModernPiWebWindow(WindowHandlers(**callbacks))
        w.hwnd = 1
        w._host_edit, w._port_edit = 101, 102
        fields = {101: "localhost", 102: "30141"}
        w._read_text = fields.__getitem__
        w._write_text = fields.__setitem__
        w._invalidate, w._invalidate_hit = Mock(), Mock()
        w._enable_target_controls, w._sync_indicator_animation = Mock(), Mock()
        return w

    def test_deltas_only_wake_once_and_logs_cannot_hide_errors(self):
        w = self.window()
        def produce():
            w.set_service_state(True)
            w.set_workbench(active_url="http://localhost:30141", shared=True)
            w.set_workbench(busy=True, operation="检查")
            w.set_status("连接失败", "具体错误", "error")
            for i in range(300):
                w.append_backend_output(f"line {i}")
                w.append_launcher_output(f"event {i}")

        with patch.object(ui, "_api") as api:
            t = threading.Thread(target=produce)
            t.start()
            t.join()
            self.assertFalse(w._shared or w._busy)
            self.assertLessEqual(len(w._pending), 5)
            api.return_value.user32.PostMessageW.assert_called_once()
        w._drain_pending()
        self.assertTrue(w._service_running and w._shared and w._busy)
        self.assertEqual((w._status, w._detail), ("连接失败", "具体错误"))
        self.assertEqual(len(w._launcher_events), 64)
        w.set_workbench(busy=False)
        w.set_status("已就绪", level="success")
        w.append_backend_output("current log")
        self.assertEqual(w._detail, "current log")

    def test_effective_running_url_and_edit_are_independent(self):
        w = self.window(on_open_web=Mock())
        w.set_service_state(True)
        w.set_workbench(active_url="http://localhost:30141", shared=True)
        w.set_active_target("::1", 41000, True)
        self.assertEqual(w._access_url(), "http://localhost:30141/")
        w._invoke = Mock()
        w._activate("web")
        w._invoke.assert_called_once_with("on_open_web")
        w._activate("custom")
        self.assertEqual(w.get_target(), ("::1", 41000, False))
        w._activate("custom")
        self.assertEqual(w.get_target(), ("::1", 41000, True))
        w.set_service_state(False)
        self.assertFalse(w._shared or w._active_url)
        self.assertEqual(w._access_url(), "http://[::1]:41000/")

    def test_failed_probe_displays_original_address_until_stopped_or_detached(self):
        for shared in (False, True):
            with self.subTest(shared=shared):
                w = self.window(on_recheck=Mock())
                w._invoke = Mock()
                url = "http://127.0.0.1:45003"
                w.set_service_state(True)
                w.set_workbench(active_url=url, shared=shared)
                w.set_active_target("127.0.0.1", 40012, True)
                w.set_service_state(False)
                # Older controllers only supplied the flags after clearing A.
                w.set_workbench(active_url="", uncertain=True, shared=False, can_stop_owned=not shared)
                self.assertEqual(w._access_url(), url + "/")
                self.assertEqual(w._card_address(), "127.0.0.1:45003")
                self.assertEqual(w.get_target(), ("127.0.0.1", 40012, True))
                self.assertFalse(w._active_url or w._service_running)
                w._activate("service" if shared else "web")
                w._invoke.assert_called_once_with("on_recheck" if shared else "on_open_web")
                w.set_service_state(False)
                w.set_workbench(uncertain=False, active_url="")
                self.assertEqual(w._card_address(), "127.0.0.1:40012")
                self.assertFalse(w._pending_url)

    def test_attempted_address_not_active_and_expires_on_failure(self):
        w = self.window(on_recheck=Mock())
        w.set_active_target("localhost", 40012, True)
        w.set_service_state(False)
        w.set_workbench(uncertain=True, pending_url="http://[::1]:45003")
        w.set_workbench(busy=False)
        self.assertEqual(w._access_url(), "http://[::1]:45003/")
        self.assertEqual(w._card_address(), "[::1]:45003")
        self.assertFalse(w._active_url or w._service_running)
        with patch("piweb_launcher.ui.threading.Thread") as thread:
            w._activate("service")
            worker = thread.call_args.kwargs["target"]
        self.post_failure(w)
        w._drain_pending()
        worker()
        w._handlers.on_recheck.assert_not_called()
        self.assertFalse(w._pending_url)
        self.assertEqual(w._access_url(), "http://localhost:40012/")
        w.set_service_state(True)
        w.set_workbench(active_url="http://localhost:40012", pending_url="http://[::1]:45003")
        self.assertEqual(w._card_address(), "localhost:40012")
        self.assertFalse(w._pending_url)

    def test_stale_url_cannot_survive_a_completed_stop_and_new_attempt(self):
        w = self.window()
        w.set_service_state(True)
        w.set_workbench(active_url="http://localhost:45003")
        w.set_service_state(False)
        w.set_status("PiWeb 已停止")
        w.set_active_target("localhost", 40012, True)
        w.set_workbench(uncertain=True)
        self.assertFalse(w._pending_url)
        self.assertNotIn("45003", w._access_url())
        w.set_workbench(pending_url="http://localhost:43100")
        self.assertEqual(w._card_address(), "localhost:43100")
        w.set_workbench(uncertain=False)
        self.assertEqual(w._card_address(), "localhost:40012")

    def test_corrected_port_restores_prior_status_on_debounce_even_if_unchanged(self):
        for corrected in ("41001", "30141"):
            with self.subTest(corrected=corrected), patch.object(ui, "_api"):
                w = self.window(on_target_changed=Mock())
                w.set_service_state(False)
                w.set_status("PiWeb 已停止", "PiWeb 后台服务尚未启动")
                w.set_active_target("localhost", 30141, True)
                w._write_text(w._port_edit, "65536")
                w._activate("service")
                w._activate("service")
                self.assertEqual((w._status, w._level), ("端口无效", "error"))
                w._write_text(w._port_edit, corrected)
                w._window_proc(ui.WM_TIMER, ui.TARGET_SAVE_TIMER_ID, 0)
                self.assertEqual((w._status, w._detail, w._level),
                                 ("PiWeb 已停止", "PiWeb 后台服务尚未启动", "info"))
                if corrected == "41001":
                    w._handlers.on_target_changed.assert_called_once_with("localhost", 41001, True)
                else:
                    w._handlers.on_target_changed.assert_not_called()

    def test_correcting_input_does_not_hide_service_or_write_errors(self):
        with patch.object(ui, "_api"):
            w = self.window(on_target_changed=Mock())
            w.set_service_state(False)
            w.set_active_target("localhost", 30141, True)
            w.set_status("服务异常", "真实故障", "error")
            w._write_text(w._host_edit, "http://")
            w._activate("service")
            w._write_text(w._host_edit, "localhost")
            self.assertTrue(w._flush_valid_target())
            self.assertEqual((w._status, w._detail), ("服务异常", "真实故障"))
            w._write_text(w._port_edit, "0")
            w._activate("service")
            w._write_text(w._port_edit, "41001")
            w._handlers.on_target_changed.side_effect = OSError("写盘失败")
            self.assertFalse(w._flush_valid_target())
            w._handlers.on_target_changed.side_effect = None
            self.assertTrue(w._flush_valid_target())
            self.assertEqual((w._detail, w._level), ("写盘失败", "error"))

    def test_operation_latches_before_scheduling_async_callback(self):
        w = self.window(on_toggle_service=Mock())
        w.set_service_state(False)
        with patch("piweb_launcher.ui.threading.Thread") as thread:
            w._activate("service")
            self.assertTrue(w._busy)
            w._activate("service")
            w._invoke("on_toggle_service", "localhost", 30141, True)
            thread.assert_called_once()
            thread.call_args.kwargs["target"]()
            self.assertFalse(w._busy)
            w._handlers.on_toggle_service.assert_called_once_with("localhost", 30141, True)

    def test_same_card_reverses_immediately_only_after_confirmed_stop(self):
        for owned in (True, False):
            with (self.subTest(owned=owned), patch.object(ui, "_api"),
                  patch("piweb_launcher.ui.threading.Thread") as thread,
                  patch("piweb_launcher.ui.time.monotonic", return_value=10) as now):
                def complete(host, port, start):
                    w.set_service_state(start)
                    w.set_workbench(uncertain=False, can_stop_owned=False,
                                    active_url=f"http://{host}:{port}" if start else "")
                    w._activate("service")  # Still in flight.

                w = self.window(on_toggle_service=Mock(side_effect=complete))
                w.set_service_state(not owned)
                w.set_workbench(uncertain=owned, can_stop_owned=owned)
                for i in range(3):
                    w._mouse_down(150, 100)
                    w._mouse_up(150, 100)
                    thread.call_args.kwargs["target"]()
                    self.assertEqual(thread.call_count, i + 1)
                    now.return_value += .08
                self.assertEqual([c.args[2] for c in w._handlers.on_toggle_service.call_args_list],
                                 [False, True, False])

    def test_same_direction_retry_is_dropped_not_queued(self):
        for running in (False, True):
            with (self.subTest(running=running), patch("piweb_launcher.ui.threading.Thread") as thread,
                  patch("piweb_launcher.ui.time.monotonic", return_value=10) as now):
                w = self.window(on_toggle_service=Mock())
                w.set_service_state(running)
                w._activate("service")
                thread.call_args.kwargs["target"]()
                w.set_service_state(running)  # Failure left the prior state unchanged.
                now.return_value += .08
                w._activate("service")
                now.return_value += .4
                w._drain_pending()
                thread.assert_called_once()
                self.assertFalse(w._busy)
                w._activate("service")
                self.assertEqual(thread.call_count, 2)
                thread.call_args.kwargs["target"]()

    def test_failed_save_rolls_back_and_blocks_start(self):
        w = self.window(on_target_changed=Mock(side_effect=OSError("write failed")))
        w._invoke = Mock()
        w.set_service_state(False)
        w.set_active_target("old.example", 31000, True)
        w._write_text(w._host_edit, "new.example")
        w._activate("service")
        w._invoke.assert_not_called()
        self.assertEqual(w._target_host, "old.example")
        self.assertEqual(w._level, "error")

    def test_paste_rejects_separators_and_signs_before_autosave(self):
        w = self.window(on_target_changed=Mock())
        w.set_active_target("test.example", 30141, True)
        for text in ("5_000", "+90", "0", "65536", ""):
            w._write_text(w._port_edit, text)
            self.assertFalse(w._flush_valid_target())
        w._handlers.on_target_changed.assert_not_called()

    def test_save_failure_never_blocks_stop(self):
        w = self.window(on_target_changed=Mock(side_effect=OSError("write failed")))
        w._invoke = Mock()
        w.set_service_state(True)
        w.set_active_target("old.example", 31000, True)
        w._write_text(w._host_edit, "new.example")
        w._activate("service")
        w._invoke.assert_called_once_with("on_toggle_service", "old.example", 31000, False)
        self.assertEqual(w._level, "error")

    def test_failed_settings_callbacks_roll_back_switches(self):
        w = self.window(on_auto_update_changed=Mock(side_effect=OSError()),
                        on_target_changed=Mock(side_effect=OSError()))
        w.set_service_state(True)
        w.set_active_target("old.example", 31000, True)
        w._write_text(w._port_edit, "32000")
        w._activate("custom")
        w._activate("auto_update")
        self.assertTrue(w._use_custom_target and w._auto_update)
        self.assertEqual(w._target_port, 31000)
        w._handlers.on_auto_update_changed.assert_called_once_with(False)
        self.assertEqual(w._level, "error")

    def test_saved_auto_update_uses_original_ready_status_until_next_event(self):
        w = self.window(on_auto_update_changed=Mock())
        w.set_service_state(True)
        w.set_status("PiWeb 已就绪", "当前服务", "success")
        for enabled, title, level in ((False, "自动更新已关闭", "warning"),
                                      (True, "自动更新已开启", "success")):
            w._activate("auto_update")
            w._handlers.on_auto_update_changed.assert_called_with(enabled)
            self.assertIs(w._auto_update, enabled)
            self.assertEqual((w._status, w._detail, w._level), (title, "将在下次启动时生效", level))
            w.append_backend_output("新一行")
            self.assertEqual((w._status, w._detail), (title, "新一行"))
        w.set_status("打开网页失败", "请手动访问", "warning")
        w.append_backend_output("普通输出")
        self.assertEqual((w._status, w._detail), ("打开网页失败", "请手动访问"))

    def test_no_saved_notice_if_stopped_busy_unconfirmed_or_without_a_save(self):
        for case in ("stopped", "busy", "uncertain", "preview", "absent"):
            with self.subTest(case=case):
                save = Mock()
                w = self.window(on_auto_update_changed=None if case == "absent" else save)
                w._preview = case == "preview"
                w.set_service_state(case != "stopped")
                w.set_workbench(busy=case == "busy", uncertain=case == "uncertain")
                w.set_status("原状态", "原说明")
                w._activate("auto_update")
                self.assertEqual((w._status, w._detail), ("原状态", "原说明"))
                if case in ("preview", "absent"):
                    save.assert_not_called()
                else:
                    save.assert_called_once_with(False)
                if case == "absent":
                    self.assertTrue(w._auto_update)

    def test_save_does_not_mask_service_errors_even_when_queued_during_write(self):
        w = self.window(on_auto_update_changed=Mock())
        w.set_service_state(True)
        w.set_status("连接失败", "连接已断开", "error")
        w._activate("auto_update")
        self.assertEqual((w._status, w._detail), ("连接失败", "连接已断开"))
        w.set_status("PiWeb 已就绪", "当前服务", "success")
        w._handlers.on_auto_update_changed.side_effect = lambda _: self.post_failure(w)
        w._activate("auto_update")
        self.assertEqual((w._status, w._detail, w._level), ("后端异常退出", "进程已结束", "error"))
        self.assertFalse(w._service_running)

    def test_initial_error_blocks_invalid_actions_but_keeps_log_and_retry_available(self):
        save = Mock()
        w = self.window(on_auto_update_changed=save, on_target_changed=save)
        w._invoke = Mock()
        w.set_status("无法读取设置", "请修复文件或访问权限后重启", "error")
        for action in ("web", "service", "custom", "auto_update"):
            w._activate(action)
        save.assert_not_called()
        w._invoke.assert_not_called()
        self.assertEqual((w._status, w._detail), ("无法读取设置", "请修复文件或访问权限后重启"))
        w._activate("log")
        w._invoke.assert_called_once_with("on_open_log")
        w.set_service_state(False)
        w.set_status("准备环境失败", "请重试", "error")
        w._activate("service")
        w._invoke.assert_called_with("on_toggle_service", "localhost", 30141, True)

    def test_preview_never_dispatches_business(self):
        callback = Mock()
        w = self.window(on_toggle_service=callback, on_open_web=callback, on_exit=callback,
                        on_auto_update_changed=callback, on_target_changed=callback, on_open_log=callback)
        w._preview = True
        w._destroy_native_window = Mock()
        w.set_service_state(True)
        for action in ("custom", "auto_update", "web", "log", "service", "exit"):
            w._activate(action)
        callback.assert_not_called()

    def pending_recheck(self):
        w = self.window(on_toggle_service=Mock(), on_check_updates=Mock(), on_recheck=Mock(),
                        on_target_changed=Mock(), on_open_web=Mock())
        w.set_active_target("127.0.0.1", 42110, False)
        w.set_service_state(True)
        w.set_workbench(active_url="http://localhost:30141/")
        # A failed browser probe leaves only the original controller attempt.
        w.set_service_state(False)
        w.set_workbench(active_url="", shared=False, uncertain=True)
        return w

    def post_failure(self, w):
        def failed():
            w.set_service_state(False)
            w.set_workbench(active_url="", shared=False, uncertain=False)
            w.set_status("后端异常退出", "进程已结束", "error")

        with patch("piweb_launcher.ui._api") as api:
            event = threading.Thread(target=failed)
            event.start()
            event.join()
            api.return_value.user32.PostMessageW.assert_called_once()

    def assert_no_mutation(self, w):
        w._handlers.on_toggle_service.assert_not_called()
        w._handlers.on_target_changed.assert_not_called()
        w._handlers.on_check_updates.assert_not_called()
        w._handlers.on_open_web.assert_not_called()

    def test_recheck_has_no_target_and_latches_until_worker_finishes(self):
        w = self.pending_recheck()
        with patch("piweb_launcher.ui.threading.Thread") as thread:
            w._activate("service")
            self.assertTrue(w._busy)
            w._activate("service")
            thread.assert_called_once()
            w.set_workbench(theme="dark", error="核对中")
            thread.call_args.kwargs["target"]()
        w._handlers.on_recheck.assert_called_once_with()
        self.assertFalse(w._busy)
        self.assert_no_mutation(w)

    def test_failed_before_drain_and_pressed_card_never_start(self):
        w = self.pending_recheck()
        self.post_failure(w)
        self.assertTrue(w._uncertain)
        with patch.object(ui, "_api"), patch("piweb_launcher.ui.threading.Thread") as thread:
            w._activate("service")
            w._mouse_down(150, 100)
            w._drain_pending()
            w._mouse_up(150, 100)
            thread.assert_not_called()
        w._handlers.on_recheck.assert_not_called()
        self.assert_no_mutation(w)

    def test_recheck_expires_before_worker_even_if_another_attempt_is_uncertain(self):
        for timing in ("queued", "drained", "next_attempt"):
            with self.subTest(timing=timing):
                w = self.pending_recheck()
                with patch("piweb_launcher.ui.threading.Thread") as thread:
                    w._activate("service")
                    worker = thread.call_args.kwargs["target"]
                self.post_failure(w)
                if timing != "queued":
                    w._drain_pending()
                if timing == "next_attempt":
                    w.set_workbench(uncertain=True)
                worker()
                self.assertFalse(w._busy)
                w._handlers.on_recheck.assert_not_called()
                self.assert_no_mutation(w)

    def test_missing_recheck_handler_never_falls_back_to_legacy_toggle(self):
        toggle = Mock()
        for legacy in (WindowHandlers(toggle, None, None, None, None, None), {"toggle": toggle}):
            w = self.window()
            w._handlers = legacy
            w.set_workbench(uncertain=True)
            with patch("piweb_launcher.ui.threading.Thread") as thread:
                w._activate("service")
                thread.assert_not_called()
            toggle.assert_not_called()

    def test_disabled_custom_address_never_reaches_start_or_stop(self):
        for running in (True, False):
            w = self.window(on_toggle_service=Mock())
            w.set_active_target("127.0.0.1", 42110, False)
            w.set_service_state(running)
            with patch("piweb_launcher.ui.threading.Thread") as thread:
                w._activate("service")
                thread.call_args.kwargs["target"]()
            w._handlers.on_toggle_service.assert_called_once_with("localhost", 30141, not running)
            self.assertEqual(w.get_target(), ("127.0.0.1", 42110, False))

    def test_wildcard_bind_keeps_raw_input_and_displays_loopback(self):
        for bind, visit in (("0.0.0.0", "127.0.0.1"), ("::", "[::1]")):
            w = self.window()
            w._invoke = Mock()
            w.set_active_target(bind, 30141, True)
            w.set_service_state(False)
            self.assertEqual(w._access_url(), f"http://{visit}:30141/")
            w._activate("service")
            w._invoke.assert_called_once_with("on_toggle_service", bind, 30141, True)
            self.assertEqual(w.get_target(), (bind, 30141, True))

    def test_unready_stop_requires_current_ownership_and_never_stops_shared(self):
        w = self.pending_recheck()
        w.set_workbench(can_stop_owned=True)
        with patch("piweb_launcher.ui.threading.Thread") as thread:
            w._activate("service")
            worker = thread.call_args.kwargs["target"]
        w.set_workbench(shared=True, can_stop_owned=True)
        worker()
        self.assertFalse(w._can_stop_owned)
        w.set_workbench(shared=False)
        self.assertFalse(w._can_stop_owned)
        w.set_workbench(can_stop_owned=True)
        w.set_service_state(False)
        self.assertFalse(w._can_stop_owned)
        self.assert_no_mutation(w)

    def test_explicit_web_retry_after_failed_probe_is_immediate_and_opens_only_once(self):
        url = "http://localhost:30141"
        opened = []

        def probe():
            if not w._uncertain:
                w.set_service_state(False)
                w.set_workbench(active_url="", pending_url=url, uncertain=True, can_stop_owned=True)
                w._activate("web")  # Still in flight.
                return
            opened.append(url)  # The controller owns the original target.
            w.set_service_state(True)
            w.set_workbench(active_url=url, uncertain=False)

        w = self.window(on_toggle_service=Mock(), on_recheck=Mock(), on_open_web=probe)
        w.set_service_state(True)
        w.set_workbench(active_url=url)
        w.set_active_target("localhost", 41001, True)
        with (patch("piweb_launcher.ui.threading.Thread") as thread,
              patch("piweb_launcher.ui.time.monotonic", return_value=10) as now):
            w._activate("web")
            thread.call_args.kwargs["target"]()
            thread.assert_called_once()
            self.assertFalse(opened)
            now.return_value += .08
            w._activate("web")
            self.assertEqual(thread.call_count, 2)
            thread.call_args.kwargs["target"]()
            now.return_value += .08
            w._activate("web")
            self.assertEqual(thread.call_count, 2)
        self.assertEqual(opened, [url])
        w._handlers.on_recheck.assert_not_called()
        w._handlers.on_toggle_service.assert_not_called()

    def test_exit_cancels_auto_open_before_slow_pending_save(self):
        cancelled, writing, ready = threading.Event(), threading.Event(), threading.Event()
        opened, saved = [], []

        def slow_save(*target):
            writing.set()
            saved.append((target, ready.wait(2)))

        def bootstrap():
            if writing.wait(2) and not cancelled.is_set():
                opened.append(True)
            ready.set()

        w = self.window(on_exit=Mock(side_effect=cancelled.set), on_target_changed=slow_save,
                        on_toggle_service=Mock())
        w._destroy_native_window = Mock()
        w.set_active_target("localhost", 30141, True)
        w.set_busy(True)
        w._write_text(w._port_edit, "40118")
        w._target_save_timer_active = True
        thread = threading.Thread(target=bootstrap)
        thread.start()
        with patch("piweb_launcher.ui._api") as api:
            w._activate("exit")
            w._begin_close()
            api.return_value.user32.KillTimer.assert_called_once()
        thread.join()
        self.assertEqual(opened, [])
        self.assertEqual(saved, [(("localhost", 40118, True), True)])
        w._handlers.on_exit.assert_called_once_with()
        w._destroy_native_window.assert_called_once_with()

    def test_service_change_while_flushing_target_cancels_action(self):
        w = self.window(on_toggle_service=Mock())
        w.set_service_state(False)
        w._handlers.on_target_changed = lambda *_: w.set_service_state(True)
        with patch("piweb_launcher.ui.threading.Thread") as thread:
            w._activate("service")
            thread.assert_not_called()

    def test_delayed_web_and_toggle_do_not_target_replacement_service(self):
        for action in ("web", "start", "stop"):
            with self.subTest(action=action):
                w = self.window(on_toggle_service=Mock(), on_open_web=Mock())
                w.set_service_state(action != "start")
                with patch("piweb_launcher.ui.threading.Thread") as thread:
                    w._activate("web" if action == "web" else "service")
                    worker = thread.call_args.kwargs["target"]
                w.set_service_state(True)
                w.set_workbench(active_url="http://localhost:50001/", shared=True)
                worker()
                w._handlers.on_toggle_service.assert_not_called()
                w._handlers.on_open_web.assert_not_called()
