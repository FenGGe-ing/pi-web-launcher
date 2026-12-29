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
