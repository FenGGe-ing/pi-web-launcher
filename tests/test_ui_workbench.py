"""Headless contract tests: no real settings, services, clipboard or HWNDs."""
import os
import threading
import unittest
from ctypes import wintypes
from unittest.mock import Mock, patch

from piweb_launcher.ui import ModernPiWebWindow, WindowHandlers
from piweb_launcher.ui_controls import MAX_CHARS, MAX_ROWS, Stream
from piweb_launcher.ui_graphics import Box, ICONS
from piweb_launcher.ui_host import dimensions
from piweb_launcher.ui_preview import populate
from piweb_launcher.ui_workbench import DARK, LIGHT, Layout, PAGES, State, resize_hit


class LayoutTests(unittest.TestCase):
    def test_all_actions_fit_the_target_window_and_dock(self):
        for w, h in ((960, 640), (1180, 760), (2560, 1400)):
            for page in PAGES:
                for dark in (True, False):
                    with self.subTest(size=(w, h), page=page, dark=dark):
                        state = State(page=page, dark=dark, custom=True, running=True, known=True,
                                      active_url="http://"+"long."*40+"test/", has_log=True)
                        view = Layout(w, h, state)
                        self.assertEqual(view.max_scroll, 0)
                        self.assertEqual(view.side, 216)
                        self.assertLessEqual(view.width, 920 if page == "logs" else 880)
                        self.assertEqual(view.x-view.side, (w-view.side-view.width)//2)
                        self.assertIn("web", view.tabs)
                        self.assertIn("service", view.tabs)
                        for name, b in view.hits.items():
                            self.assertEqual(view.hit(b.x+b.w/2, b.y+b.h/2), name)
                            self.assertGreater(b.w, 0)
                            self.assertLessEqual(b.x+b.w, w)
                            self.assertLessEqual(b.y+b.h, h)
                            if name in view.body_hits:
                                self.assertLessEqual(b.y+b.h, view.viewport.y+view.viewport.h)
                        for name, box in view.controls.items():
                            self.assertTrue(view.hits[name].contains(box.x, box.y))

    def test_body_scroll_cannot_steal_dock_clicks(self):
        for page in PAGES:
            state = State(page=page, known=True, custom=True, has_log=True)
            top = Layout(750, 464, state)
            state.scroll = 10000
            end = Layout(750, 464, state)
            self.assertGreater(end.max_scroll, 0)
            self.assertEqual(end.scroll, end.max_scroll)
            self.assertEqual(end.hits["service"], top.hits["service"])
            self.assertEqual(end.hits["page_settings"], top.hits["page_settings"])
            for layout in (top, end):
                b = layout.hits["service"]
                self.assertEqual(layout.hit(b.x+8, b.y+8), "service")
            bottom = max(end.hits[k].y+end.hits[k].h for k in end.body_hits)
            self.assertLessEqual(bottom, end.viewport.y+end.viewport.h)

    def test_theme_and_interaction_do_not_move_inputs(self):
        a = Layout(1180, 760, State(page="settings", custom=True))
        b = Layout(1180, 760, State(page="settings", custom=True, dark=True, focus="host",
                                  hover="port", pressed="custom", animation=("custom", .5),
                                  invalid_host=True, validation="错"*500))
        self.assertEqual(a.controls, b.controls)
        self.assertEqual(a.hits["port"], b.hits["port"])
        for scale in (1, 1.25, 1.5):
            l, t, r, d = b.controls["host"].pixels(scale)
            self.assertEqual(b.hit((l+r)/2/scale, (t+d)/2/scale), "host")

    def test_dialog_traps_focus_and_blocks_underlying_inputs(self):
        for dialog in ("exit", "update", "detail"):
            s = State(page="settings", custom=True, known=True, can_check=True, modal=dialog)
            view = Layout(960, 640, s)
            self.assertFalse(view.body_hits)
            self.assertNotIn("host", view.controls)
            self.assertNotIn("web", view.tabs)
            self.assertIsNone(view.hit(30, 88))
            self.assertEqual(view.tabs, ["detail", "copy_detail", "cancel"]
                             if dialog == "detail" else ["cancel", "confirm"])

    def test_disabled_buttons_explain_why_and_skip_tab_order(self):
        for state in (State(), State(busy=True), State(running=True), State(uncertain=True),
                      State(known=True, running=True, shared=True), State(known=True)):
            state.page = "updates"
            view = Layout(960, 640, state)
            self.assertTrue(view.disabled["update"])
            self.assertNotIn("update", view.tabs)
            self.assertIn("auto_update", view.tabs)

    def test_dpi_round_trip_frame_and_work_area(self):
        work = wintypes.RECT(-1000, 0, 0, 700)
        self.assertEqual(dimensions(work, 1.5), (1000, 700))
        for scale in (1, 1.25, 1.5):
            for x, y, expected in ((7, 10, 13), (959, 5, 14), (4, 250, 10), (958, 250, 11),
                                   (450, 2, 12), (10, 630, 16), (950, 630, 17),
                                   (400, 637, 15), (931, 24, 0)):
                x, y = round(x*scale)/scale, round(y*scale)/scale
                self.assertEqual(resize_hit(x, y, 960, 640), expected)
                self.assertEqual(resize_hit(x, y, 960, 640, True), 0)
        self.assertFalse(Box(0, 0, 14, 14).contains(14, 8))

    def test_palette_and_system_icons(self):
        self.assertEqual((LIGHT.primary, LIGHT.inverse), (0x18181B, 0xFAFAF9))
        self.assertEqual((DARK.primary, DARK.inverse), (0xF8FAFC, 0x0F172A))
        for p in (LIGHT, DARK):
            self.assertEqual(len({p.red, p.green, p.amber, p.blue}), 4)
        for page in PAGES:
            self.assertTrue(0xE000 <= ICONS[page] <= 0xF8FF)

    def test_unknown_and_busy_never_dispatch_a_start(self):
        self.assertEqual(State().primary[0], "wait")
        self.assertEqual(State(busy=True, known=True).primary[0], "wait")
        self.assertEqual(State(uncertain=True, known=True).primary[0], "verify")
        self.assertEqual(State(running=True, known=True).primary[0], "wait")
        self.assertEqual(State(known=True, validation="invalid").primary[0], "fix")
        self.assertEqual(State(known=True, error="recoverable").primary[0], "service")


class ControllerBridgeTests(unittest.TestCase):
    def window(self, **callbacks):
        with patch.dict(os.environ, {}, clear=True), patch.object(ModernPiWebWindow, "_create_window"):
            w = ModernPiWebWindow(WindowHandlers(**callbacks))
        w.hwnd = 1
        w._host_edit, w._port_edit = 101, 102
        fields = {101:"localhost", 102:"30141"}
        w._read_text = fields.__getitem__
        w._write_text = fields.__setitem__
        w._invalidate = w._sync_state
        w._set_focus = lambda name: setattr(w, "_focus", name)
        w._sync_state()
        return w

    def test_deltas_from_workers_merge_and_only_post_one_wakeup(self):
        w = self.window()
        def produce():
            w.set_workbench(theme="dark", node_version="22", pi_version="1", error="维护")
            w.set_workbench(git_version="2", busy=True, operation="准备")
            w.set_status("启动中")
            w.append_backend_output("data")
            w.append_launcher_output("event")
        with patch("piweb_launcher.ui._api") as api:
            t = threading.Thread(target=produce)
            t.start()
            t.join()
            self.assertFalse(w._state.dark)
            api.return_value.user32.PostMessageW.assert_called_once()
        w._drain_pending()
        self.assertTrue(w._state.dark)
        self.assertTrue(w._state.busy)
        self.assertEqual(w._state.versions, ("22", "2", "1", ""))
        self.assertEqual(w._state.status, "启动中")
        self.assertEqual(w._state.error, "维护")
        self.assertEqual(w._streams["backend"].text, "data")
        self.assertEqual(w._streams["launcher"].text, "event")
        w.set_workbench(error="", busy=False, operation="")
        self.assertFalse(w._state.busy)
        self.assertFalse(w._state.error)
        self.assertEqual(w._state.versions, ("22", "2", "1", ""))

    def test_recent_activity_has_one_original_timestamp_and_logs_keep_it(self):
        w = self.window()
        w.append_launcher_output("[09:08:07] 已检查")
        self.assertEqual(w._state.recent[0], ("09:08:07", "已检查"))
        self.assertEqual(w._streams["launcher"].text, "[09:08:07] 已检查")

    def test_effective_running_url_and_edit_are_independent(self):
        w = self.window()
        w.set_service_state(True)
        w.set_workbench(active_url="http://localhost:30141/", shared=True)
        w.set_active_target("::1", 41000, True)
        self.assertTrue(w._state.changed)
        self.assertEqual(w._state.target_url, "http://[::1]:41000/")
        w._copy, w._invoke = Mock(), Mock()
        w._activate("copy_url")
        w._copy.assert_called_once_with("http://localhost:30141/")
        w._activate("web")
        w._invoke.assert_called_once_with("on_open_web")
        w._activate("custom")
        self.assertEqual(w._state.target_url, "http://localhost:30141/")
        self.assertEqual(w.get_target(), ("::1", 41000, False))
        w._activate("custom")
        self.assertEqual(w.get_target(), ("::1", 41000, True))
        w.set_service_state(False)
        self.assertFalse(w._state.shared)
        self.assertFalse(w._state.active_url)

    def test_update_requires_explicit_confirmation_and_rechecks_state(self):
        callback = Mock()
        w = self.window(on_check_updates=callback)
        w.set_service_state(False)
        w._invoke = Mock()
        w._dismiss = lambda: setattr(w._state, "modal", "")
        w._activate("update")
        self.assertEqual((w._state.modal, w._focus), ("update", "cancel"))
        w._activate("cancel")
        w._invoke.assert_not_called()
        w._activate("update")
        w.set_workbench(busy=True)
        w._activate("confirm")
        w._invoke.assert_not_called()
        w.set_workbench(busy=False)
        w._activate("confirm")
        w._activate("confirm")
        w._invoke.assert_called_once_with("on_check_updates")

    def test_operation_latches_before_scheduling_async_callback(self):
        w = self.window(on_toggle_service=Mock())
        w.set_service_state(False)
        with patch("piweb_launcher.ui.threading.Thread") as thread:
            w._activate("service")
            self.assertTrue(w._state.busy)
            w._activate("service")
            w._invoke("on_toggle_service", "localhost", 30141, True)
            thread.assert_called_once()
            thread.call_args.kwargs["target"]()
            self.assertFalse(w._state.busy)
            w._handlers.on_toggle_service.assert_called_once_with("localhost", 30141, True)

    def test_new_start_click_within_100ms_of_confirmed_stop(self):
        for stop in ("service", "stop_owned"):
            with self.subTest(stop=stop), patch("piweb_launcher.ui_host.win._api") as api:
                def complete(host, port, start):
                    w.set_service_state(start)
                    w.set_workbench(uncertain=False, can_stop_owned=False,
                                    active_url=f"http://{host}:{port}" if start else "")
                    w._activate("service")  # Still in flight until the callback returns.

                w = self.window(on_toggle_service=Mock(side_effect=complete))
                w._dpi = 96
                w._details = Mock()
                api.return_value.user32.GetKeyState.return_value = 0
                owned = stop == "stop_owned"
                w.set_service_state(not owned)
                w.set_workbench(uncertain=owned, can_stop_owned=owned,
                                active_url="" if owned else "http://localhost:30141")
                w._layout = Layout(960, 640, w._state)
                old = w._layout.hits[stop]

                def click(box):
                    for down in (True, False):
                        w._pointer(box.x+box.w//2, box.y+box.h//2, down)

                with (patch("piweb_launcher.ui.threading.Thread") as thread,
                      patch("piweb_launcher.ui.time.monotonic", return_value=10) as now):
                    w._focus = stop
                    w._key(13)
                    thread.call_args.kwargs["target"]()
                    thread.assert_called_once()
                    w._layout = Layout(960, 640, w._state)
                    self.assertIn("service", w._layout.tabs)
                    now.return_value += .08
                    w._key(13, repeated=True)
                    click(old)
                    thread.assert_called_once()
                    click(w._layout.hits["service"])
                    self.assertEqual(thread.call_count, 2)
                    thread.call_args.kwargs["target"]()
                    w._layout = Layout(960, 640, w._state)
                    now.return_value += .08
                    click(w._layout.hits["service"])
                    self.assertEqual(thread.call_count, 3)
                    thread.call_args.kwargs["target"]()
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
                self.assertFalse(w._state.busy)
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
        self.assertEqual(w._state.level, "error")

    def test_paste_rejects_separators_and_signs_before_autosave(self):
        w = self.window(on_target_changed=Mock())
        w.set_active_target("test.example", 30141, True)
        for text in ("5_000", "+90", "0", "65536", ""):
            w._write_text(w._port_edit, text)
            self.assertFalse(w._flush_valid_target())
        w._handlers.on_target_changed.assert_not_called()

    def test_preview_does_not_call_business_or_consume_real_overrides(self):
        theme = Mock()
        w = self.window(on_theme_changed=theme)
        with patch.dict(os.environ, {"PIWEB_PREVIEW_THEME":"dark", "PIWEB_PREVIEW_STATE":"shared"}):
            populate(w)
        self.assertFalse(w._state.dark or w._state.shared)
        w._preview = True
        w._activate("theme")
        theme.assert_not_called()
        self.assertTrue(w._state.dark)

    def test_logs_do_not_override_an_error_or_each_other(self):
        w = self.window()
        w.set_status("连接失败", "具体错误", "error")
        w.append_backend_output("diagnostic\nline two")
        w.append_launcher_output("stopped")
        self.assertEqual((w._state.status, w._state.detail), ("连接失败", "具体错误"))
        self.assertEqual(w._state.unread, (1, 2))
        self.assertEqual(w._streams["backend"].text, "diagnostic\r\nline two")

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
        self.assertEqual(w._state.primary[0], "verify")
        with patch("piweb_launcher.ui.threading.Thread") as thread:
            w._activate("service")
            thread.assert_not_called()
            w._activate("verify")
            self.assertTrue(w._state.busy)
            w._activate("verify")
            w._activate("service")
            thread.assert_called_once()
            w.set_workbench(theme="dark", error="核对中")
            thread.call_args.kwargs["target"]()
        w._handlers.on_recheck.assert_called_once_with()
        self.assertFalse(w._state.busy)
        self.assert_no_mutation(w)

    def test_failed_before_drain_or_stale_verify_click_never_starts(self):
        w = self.pending_recheck()
        self.post_failure(w)
        self.assertTrue(w._state.uncertain)
        with patch("piweb_launcher.ui.threading.Thread") as thread:
            w._activate("verify")
            w._drain_pending()
            self.assertEqual(w._state.primary[0], "service")
            w._activate("verify")
            thread.assert_not_called()
        w._handlers.on_recheck.assert_not_called()
        self.assert_no_mutation(w)

    def test_recheck_expires_before_worker_even_if_another_attempt_is_uncertain(self):
        for timing in ("queued", "drained", "next_attempt"):
            with self.subTest(timing=timing):
                w = self.pending_recheck()
                with patch("piweb_launcher.ui.threading.Thread") as thread:
                    w._activate("verify")
                    worker = thread.call_args.kwargs["target"]
                self.post_failure(w)
                if timing != "queued":
                    w._drain_pending()
                if timing == "next_attempt":
                    w.set_workbench(uncertain=True)
                worker()
                self.assertFalse(w._state.busy)
                w._handlers.on_recheck.assert_not_called()
                self.assert_no_mutation(w)

    def test_missing_recheck_handler_never_falls_back_to_legacy_toggle(self):
        toggle = Mock()
        for legacy in (WindowHandlers(toggle, None, None, None, None, None), {"toggle": toggle}):
            w = self.window()
            w._handlers = legacy
            w.set_workbench(uncertain=True)
            w._layout = Layout(960, 640, w._state)
            self.assertNotIn("verify", w._layout.tabs)
            self.assertIn("verify", w._layout.disabled)
            w._toast = Mock()
            with patch("piweb_launcher.ui.threading.Thread") as thread:
                w._activate("verify")
                thread.assert_not_called()
            w._toast.assert_called_once()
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

    def test_wildcard_bind_keeps_raw_input_but_displays_and_copies_loopback(self):
        for bind, visit in (("0.0.0.0", "127.0.0.1"), ("::", "[::1]")):
            with self.subTest(bind=bind):
                url = f"http://{visit}:30141"
                w = self.window()
                w._copy, w._invoke = Mock(), Mock()
                w.set_active_target(bind, 30141, True)
                w.set_service_state(False)
                self.assertEqual(w._state.target_url, url + "/")
                w._activate("copy_url")
                w._copy.assert_called_once_with(url + "/")
                w._activate("service")
                w._invoke.assert_called_once_with("on_toggle_service", bind, 30141, True)
                w.set_service_state(True)
                w.set_workbench(active_url=url)
                self.assertFalse(w._state.changed)
                self.assertEqual(w.get_target(), (bind, 30141, True))
                w._copy.reset_mock()
                w._activate("copy_url")
                w._copy.assert_called_once_with(url)
                w._write_text(w._port_edit, "30142")
                w._sync_state()
                self.assertTrue(w._state.changed)

    def test_owned_unready_has_distinct_stop_and_recheck_keyboard_actions(self):
        for action, key in (("stop_owned", 32), ("verify", 13)):
            with self.subTest(action=action):
                w = self.pending_recheck()
                w.set_workbench(can_stop_owned=True)
                w.set_workbench(theme="dark", error="HTTP 503")
                w._layout = Layout(960, 640, w._state)
                self.assertEqual(w._layout.tabs[-3:], ["details", "stop_owned", "verify"])
                self.assertNotIn("service", w._layout.hits)
                with (patch("piweb_launcher.ui_host.win._api") as api,
                      patch("piweb_launcher.ui.threading.Thread") as thread):
                    api.return_value.user32.GetKeyState.return_value = 0
                    w._focus = "details"
                    w._key(9)
                    if action == "verify":
                        w._key(9)
                    self.assertEqual(w._focus, action)
                    w._key(key)
                    w._key(key, repeated=True)
                    thread.assert_called_once()
                    self.assertIn("stop_owned", Layout(960, 640, w._state).disabled)
                    thread.call_args.kwargs["target"]()
                if action == "verify":
                    w._handlers.on_recheck.assert_called_once_with()
                    self.assert_no_mutation(w)
                else:
                    w._handlers.on_toggle_service.assert_called_once_with("localhost", 30141, False)
                    w._handlers.on_recheck.assert_not_called()
                    w._handlers.on_target_changed.assert_not_called()

    def test_unready_stop_requires_current_ownership_and_never_stops_shared(self):
        w = self.pending_recheck()
        self.assertNotIn("stop_owned", Layout(960, 640, w._state).hits)
        w.set_workbench(can_stop_owned=True)
        w._request_close()
        self.assertEqual(w._focus, "cancel")
        dialog = Layout(960, 640, w._state)
        self.assertIn("停止服务并退出？", [args[1] for name, args, _ in dialog.ops if name == "text"])
        w._state.modal = ""
        with patch("piweb_launcher.ui.threading.Thread") as thread:
            w._activate("stop_owned")
            worker = thread.call_args.kwargs["target"]
        w.set_workbench(shared=True, can_stop_owned=True)
        worker()
        self.assertFalse(w._state.can_stop_owned)
        w.set_workbench(shared=False)
        self.assertNotIn("stop_owned", Layout(960, 640, w._state).hits)
        w.set_workbench(can_stop_owned=True)
        w.set_service_state(False)
        self.assertFalse(w._state.owned_unready)
        with patch("piweb_launcher.ui.threading.Thread") as thread:
            w._activate("stop_owned")
            thread.assert_not_called()
        self.assert_no_mutation(w)

    def test_confirmed_exit_cancels_auto_open_before_slow_pending_save(self):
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
        w._dismiss = lambda: setattr(w._state, "modal", "")
        w.set_active_target("localhost", 30141, True)
        w.set_busy(True)
        w._write_text(w._port_edit, "40118")
        w._target_save_timer_active = True
        w._request_close()
        self.assertEqual(w._focus, "cancel")
        w._activate("cancel")
        self.assertFalse(cancelled.is_set() or writing.is_set())
        w._handlers.on_toggle_service.assert_not_called()
        w._request_close()
        thread = threading.Thread(target=bootstrap)
        thread.start()
        with patch("piweb_launcher.ui._api") as api:
            w._activate("confirm")
            w._begin_close()
            api.return_value.user32.KillTimer.assert_called_once()
        thread.join()
        self.assertEqual(opened, [])
        self.assertEqual(saved, [(("localhost", 40118, True), True)])
        w._handlers.on_exit.assert_called_once_with()
        w._destroy_native_window.assert_called_once_with()

    def test_stop_focus_and_press_do_not_turn_into_a_start(self):
        w = self.window()
        w.set_service_state(True)
        w._focus = w._pressed = "service"
        w.set_service_state(False)
        self.assertIsNone(w._pressed)
        self.assertIsNone(w._focus)

    def test_changed_service_clears_old_confirmation_and_restore_focus(self):
        w = self.window()
        w.set_service_state(True)
        w._focus = "service"
        w._request_close()
        w._focus = w._pressed = "confirm"
        w.set_service_state(False)
        self.assertEqual(w._focus, "cancel")
        self.assertIsNone(w._pressed)
        dialog = Layout(960, 640, w._state)
        self.assertIn("退出 PiWeb 启动器？", [args[1] for name, args, _ in dialog.ops if name == "text"])
        w._layout = Layout(960, 640, State(known=True))
        w._dismiss()
        self.assertIsNone(w._focus)

    def test_service_change_while_flushing_target_cancels_action(self):
        w = self.window(on_toggle_service=Mock())
        w.set_service_state(False)
        w._handlers.on_target_changed = lambda *_: w.set_service_state(True)
        with patch("piweb_launcher.ui.threading.Thread") as thread:
            w._activate("service")
            thread.assert_not_called()

    def test_delayed_web_toggle_and_update_do_not_target_replacement_service(self):
        for action in ("web", "start", "stop", "update"):
            with self.subTest(action=action):
                w = self.window(on_toggle_service=Mock(), on_open_web=Mock(),
                                on_check_updates=Mock(), on_recheck=Mock())
                w.set_service_state(action in ("web", "stop"))
                if w._state.running:
                    w.set_workbench(active_url="http://localhost:30141/")
                with patch("piweb_launcher.ui.threading.Thread") as thread:
                    if action == "update":
                        w._dismiss = lambda: setattr(w._state, "modal", "")
                        w._activate("update")
                        w._activate("confirm")
                    else:
                        w._activate("web" if action == "web" else "service")
                    worker = thread.call_args.kwargs["target"]
                w.set_service_state(True)
                w.set_workbench(active_url="http://localhost:50001/", shared=True)
                worker()
                for callback in (w._handlers.on_toggle_service, w._handlers.on_open_web,
                                 w._handlers.on_check_updates, w._handlers.on_recheck):
                    callback.assert_not_called()


class LogTests(unittest.TestCase):
    def test_line_and_character_limits_include_extreme_lines(self):
        stream = Stream()
        stream.extend("a\n"*(MAX_ROWS+10))
        self.assertEqual(len(stream.rows), MAX_ROWS)
        self.assertEqual(stream.unread, MAX_ROWS)
        self.assertTrue(stream.clipped)
        stream.extend(("😀"*10000+"\n")*20)
        self.assertLessEqual(stream.length, MAX_CHARS)
        self.assertTrue(stream.rows[-1].startswith("…"))
        self.assertGreater(stream.dropped_chars, MAX_ROWS*3)

    def test_follow_hysteresis_and_unread(self):
        stream = Stream()
        stream.scrolled(32)
        self.assertTrue(stream.following)
        stream.scrolled(41)
        stream.extend("a\nb", visible=True)
        stream.scrolled(30)
        self.assertFalse(stream.following)
        self.assertEqual(stream.unread, 2)
        stream.scrolled(23)
        self.assertTrue(stream.following)
        self.assertEqual(stream.unread, 0)
        stream.extend("fresh", visible=True)
        self.assertEqual(stream.unread, 0)
