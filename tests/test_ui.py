import unittest

from piweb_launcher.ui import (
    EN_CHANGE,
    ModernPiWebWindow,
    TARGET_SAVE_DEBOUNCE_MS,
    WM_COMMAND,
    WM_MOUSELEAVE,
    WindowHandlers,
    _display_url,
)
from piweb_launcher.ui_workbench import DARK, LIGHT, Layout, State, _blend_rgb


class StatusIndicatorTests(unittest.TestCase):
    def test_status_color_priority(self) -> None:
        # An intentional stop is neutral. Warnings and errors remain visible
        # in the dock even when the service badge is green.
        for palette in (LIGHT, DARK):
            def status(**changes):
                return Layout(1180, 760, State(dark=palette.dark, **changes)).status_color
            self.assertEqual(status(level="error", busy=True, running=True), palette.red)
            self.assertEqual(status(busy=True), palette.blue)
            self.assertEqual(status(running=True), palette.green)
            self.assertEqual(status(known=True), palette.weak)
            self.assertEqual(status(level="success", known=True), palette.weak)
            self.assertEqual(status(level="warning"), palette.amber)
            self.assertEqual(status(level="warning", running=True), palette.amber)
            self.assertEqual(status(), palette.weak)

    def test_rgb_blend_is_clamped_and_deterministic(self) -> None:
        self.assertEqual(
            _blend_rgb((0, 10, 20), (100, 110, 120), -1),
            (0, 10, 20),
        )
        self.assertEqual(
            _blend_rgb((0, 0, 0), (255, 255, 255), 0.5),
            (128, 128, 128),
        )
        self.assertEqual(
            _blend_rgb((0, 10, 20), (100, 110, 120), 2),
            (100, 110, 120),
        )

    def test_custom_display_uses_current_edit_values(self) -> None:
        window = ModernPiWebWindow.__new__(ModernPiWebWindow)
        window._use_custom_target = True
        window._target_host = "localhost"
        window._target_port = 30141
        window._host_edit = object()
        window._port_edit = object()
        values = {
            window._host_edit: "127.0.0.1",
            window._port_edit: "41000",
        }
        window._read_text = lambda control: values[control]

        self.assertEqual(window._effective_host(), "127.0.0.1")
        self.assertEqual(window._effective_port(), 41000)

    def test_hover_change_invalidates_only_old_and_new_hits(self) -> None:
        window = ModernPiWebWindow.__new__(ModernPiWebWindow)
        window.hwnd = None
        window._tracking_mouse = True
        window._hover = "web"
        invalidated: list[str | None] = []
        window._hit_test = lambda _x, _y: "auto_update"
        window._invalidate_hit = invalidated.append

        window._mouse_move(0, 0)

        self.assertEqual(window._hover, "auto_update")
        self.assertEqual(invalidated, ["web", "auto_update"])

    def test_mouse_leave_invalidates_only_previous_hit(self) -> None:
        window = ModernPiWebWindow.__new__(ModernPiWebWindow)
        window._tracking_mouse = True
        window._hover = "service"
        invalidated: list[str | None] = []
        window._invalidate_hit = invalidated.append

        result = window._window_proc(WM_MOUSELEAVE, 0, 0)

        self.assertEqual(result, 0)
        self.assertFalse(window._tracking_mouse)
        self.assertIsNone(window._hover)
        self.assertEqual(invalidated, ["service"])

    def test_hit_invalidation_uses_a_bounded_rectangle(self) -> None:
        window = ModernPiWebWindow.__new__(ModernPiWebWindow)
        areas: list[tuple[int, int, int, int]] = []
        window._invalidate_area = areas.append

        # Hover damage follows the responsive geometry of the visible page.
        window._layout = Layout(1180, 760, State(running=True, active_url="http://localhost:30141/"))
        window._invalidate_hit("web")
        window._invalidate_hit("custom")
        self.assertEqual(areas, [window._layout.hits["web"].inset(-5)])
        window._layout = Layout(960, 640, State(page="settings"))
        window._invalidate_hit("custom")
        self.assertEqual(areas[-1], window._layout.hits["custom"].inset(-5))

    def test_auto_update_state_readable_even_without_hover(self) -> None:
        for value in (True, False):
            for hover in (None, "auto_update"):
                view = Layout(960, 640, State(page="settings", auto_update=value, hover=hover))
                body = next(args for name, args, _ in view.ops if name == "_body")
                titles = [args[1] for name, args, _ in body if name == "text"
                          and args[0].intersects(view.hits["auto_update"])]
                self.assertEqual(titles, ["开启" if value else "关闭"])

    def test_auto_update_toggle_remains_clickable_while_busy(self) -> None:
        changed: list[bool] = []
        window = ModernPiWebWindow.__new__(ModernPiWebWindow)
        window._auto_update = True
        window._busy = True
        window._handlers = WindowHandlers(
            on_auto_update_changed=changed.append,
        )
        window._callbacks = {}
        window._invalidate_hit = lambda _name: None
        window.set_status = lambda *_args: None

        window._activate("auto_update")

        self.assertFalse(window._auto_update)
        self.assertEqual(changed, [False])

    def test_valid_target_is_debounced_but_invalid_half_input_is_not_saved(
        self,
    ) -> None:
        changed: list[tuple[str, int, bool]] = []
        window = ModernPiWebWindow.__new__(ModernPiWebWindow)
        window._host_edit = object()
        window._port_edit = object()
        values = {
            window._host_edit: "192.168.1.8",
            window._port_edit: "41000",
        }
        window._read_text = lambda control: values[control]
        window._use_custom_target = True
        window._target_host = "localhost"
        window._target_port = 30141
        window._last_notified_target = ("localhost", 30141, True)
        window._handlers = WindowHandlers(
            on_target_changed=lambda host, port, custom: changed.append(
                (host, port, custom)
            ),
        )
        window._callbacks = {}
        window.set_status = lambda *_args: None

        self.assertTrue(window._flush_valid_target())
        self.assertEqual(changed, [("192.168.1.8", 41000, True)])

        values[window._host_edit] = "http://"
        self.assertFalse(window._flush_valid_target(force=True))
        self.assertEqual(changed, [("192.168.1.8", 41000, True)])

    def test_edit_change_schedules_target_save(self) -> None:
        window = ModernPiWebWindow.__new__(ModernPiWebWindow)
        window._use_custom_target = True
        window._suppress_target_notifications = False
        calls: list[str] = []
        window._invalidate_target_display = lambda: calls.append("invalidate")
        window._schedule_target_save = lambda: calls.append("schedule")

        result = window._window_proc(
            WM_COMMAND,
            (EN_CHANGE << 16) | 1001,
            0,
        )

        self.assertEqual(result, 0)
        self.assertEqual(calls, ["invalidate", "schedule"])
        self.assertEqual(TARGET_SAVE_DEBOUNCE_MS, 500)

    def test_custom_toggle_saves_immediately_with_last_valid_target(self) -> None:
        changed: list[tuple[str, int, bool]] = []
        window = ModernPiWebWindow.__new__(ModernPiWebWindow)
        window.hwnd = None
        window._target_save_timer_active = False
        window._use_custom_target = False
        window._target_host = "pi.local"
        window._target_port = 41000
        window._last_notified_target = ("pi.local", 41000, False)
        window._host_edit = object()
        window._port_edit = object()
        window._read_text = lambda _control: ""
        window._handlers = WindowHandlers(
            on_target_changed=lambda host, port, custom: changed.append(
                (host, port, custom)
            ),
        )
        window._callbacks = {}
        window._enable_target_controls = lambda: None
        window._invalidate = lambda: None
        writes: list[tuple[object, str]] = []
        window._write_text = lambda control, value: writes.append((control, value))
        window._suppress_target_notifications = False
        window.set_status = lambda *_args: None

        window._activate("custom")

        self.assertTrue(window._use_custom_target)
        self.assertEqual(changed, [("pi.local", 41000, True)])
        self.assertEqual(
            writes,
            [
                (window._host_edit, "pi.local"),
                (window._port_edit, "41000"),
            ],
        )

    def test_service_start_flushes_target_before_dispatch(self) -> None:
        order: list[str] = []
        window = ModernPiWebWindow.__new__(ModernPiWebWindow)
        window.hwnd = None
        window._target_save_timer_active = False
        window._busy = False
        window._service_running = False
        window._use_custom_target = True
        window._target_host = "localhost"
        window._target_port = 30141
        window._last_notified_target = ("localhost", 30141, True)
        window._host_edit = object()
        window._port_edit = object()
        values = {
            window._host_edit: "127.0.0.1",
            window._port_edit: "41000",
        }
        window._read_text = lambda control: values[control]
        window._handlers = WindowHandlers(
            on_target_changed=lambda *_args: order.append("target"),
        )
        window._callbacks = {}
        window._invoke = lambda name, *_args: order.append(name)
        window.set_status = lambda *_args: None

        window._activate("service")

        self.assertEqual(order, ["target", "on_toggle_service"])

    def test_service_stop_ignores_invalid_half_entered_target(self) -> None:
        calls: list[tuple[object, ...]] = []
        window = ModernPiWebWindow.__new__(ModernPiWebWindow)
        window.hwnd = None
        window._target_save_timer_active = False
        window._busy = False
        window._service_running = True
        window._use_custom_target = True
        window._target_host = "pi.local"
        window._target_port = 41000
        window._host_edit = object()
        window._port_edit = object()
        window._read_text = lambda _control: "http://unfinished"
        window._invoke = lambda name, *args: calls.append((name, *args))

        window._activate("service")

        self.assertEqual(
            calls,
            [("on_toggle_service", "pi.local", 41000, False)],
        )

    def test_display_url_brackets_ipv6_literal(self) -> None:
        self.assertEqual(_display_url("::1", 30141), "http://[::1]:30141/")

    def test_disabled_custom_target_ignores_invalid_unfinished_edits(self) -> None:
        window = ModernPiWebWindow.__new__(ModernPiWebWindow)
        window._use_custom_target = False
        window._target_host = "pi.local"
        window._target_port = 41000
        window._host_edit = object()
        window._port_edit = object()
        window._read_text = lambda _control: "http://unfinished"

        self.assertEqual(
            window._validated_target(),
            ("pi.local", 41000, False),
        )

    def test_close_signals_exit_before_final_flush_and_destroy_only_once(self) -> None:
        order: list[str] = []
        window = ModernPiWebWindow.__new__(ModernPiWebWindow)
        window.hwnd = object()
        window._closing = False
        window._exit_called = False
        window._target_save_timer_active = False
        window._use_custom_target = True
        window._target_host = "localhost"
        window._target_port = 30141
        window._last_notified_target = ("localhost", 30141, True)
        window._host_edit = object()
        window._port_edit = object()
        values = {
            window._host_edit: "pi.local",
            window._port_edit: "32000",
        }
        window._read_text = lambda control: values[control]
        window._handlers = WindowHandlers(
            on_target_changed=lambda *_args: order.append("target"),
            on_exit=lambda: order.append("exit"),
        )
        window._callbacks = {}
        window.set_status = lambda *_args: None
        window._destroy_native_window = lambda: order.append("destroy")

        window._begin_close()
        window._begin_close()

        self.assertEqual(order, ["exit", "target", "destroy"])
        self.assertTrue(window._exit_called)


if __name__ == "__main__":
    unittest.main()
