"""Window frame, painting, focus and input. Only the window thread enters here."""
from __future__ import annotations

import ctypes as ct
import os
import time
from ctypes import byref, wintypes as wt

from . import ui_native as win
from .ui_controls import CHANNELS, Editors, EM_SETSEL
from .ui_graphics import Box, Buffer, Canvas
from .ui_workbench import Layout, PAGES, TOP, resize_hit

WM_NCCALCSIZE, WM_NCHITTEST, WM_GETMINMAXINFO = 0x83, 0x84, 0x24
WM_MOUSEWHEEL, WM_CAPTURECHANGED, WM_PRINTCLIENT = 0x20A, 0x215, 0x318
TOAST, ANIMATE, SCROLLED = 0x5040, 0x5041, 0x5042
WINDOW_WIDTH, WINDOW_HEIGHT = 1180, 760


def dimensions(work, scale, width=WINDOW_WIDTH, height=WINDOW_HEIGHT):
    return min(work.right-work.left, round(width*scale)), min(work.bottom-work.top, round(height*scale))


class NativeHost:
    _layout = None
    _drag_scroll = None
    _editors = None
    _focus = None
    _pressed = None
    _hover = None
    _tracking_mouse = False
    _motion = False

    @property
    def _scale(self):
        return self._dpi/96

    def _create_window(self):
        win._enable_dpi_awareness()
        win._register_window_class()
        api = win._api()
        self._buffer = Buffer()
        self._motion = win.animations_enabled()
        self._dpi = win._system_dpi()
        simulation = os.environ.get("PIWEB_PREVIEW_DPI") if self._preview else None
        if simulation in ("96", "120", "144"):
            self._dpi = int(simulation)
        else:
            simulation = None
        area = win.monitor().work
        w, h = dimensions(area, self._scale)
        style = win.WS_POPUP | win.WS_CLIPCHILDREN | 0x000F0000  # system menu, size, min/max
        win._PENDING_WINDOWS[id(self)] = self
        try:
            self.hwnd = api.user32.CreateWindowExW(
                win.WS_EX_APPWINDOW, win._CLASS_NAME, self.title, style,
                (area.left+area.right-w)//2, (area.top+area.bottom-h)//2, w, h,
                None, None, api.kernel32.GetModuleHandleW(None), ct.c_void_p(id(self)))
            if not self.hwnd:
                raise ct.WinError()
        finally:
            win._PENDING_WINDOWS.pop(id(self), None)
        if not simulation and hasattr(api.user32, "GetDpiForWindow"):
            self._dpi = api.user32.GetDpiForWindow(self.hwnd) or self._dpi
        self._editors = Editors(self.hwnd)
        self._host_edit = self._editors.handles["host"]
        self._port_edit = self._editors.handles["port"]
        self._set_fields(self._target_host, self._target_port)
        self._size()

    def _size(self):
        if not self._editors:
            return
        api = win._api()
        rect = wt.RECT()
        api.user32.GetClientRect(self.hwnd, byref(rect))
        self._width, self._height = rect.right, rect.bottom
        self._state.maximized = bool(api.user32.IsZoomed(self.hwnd))
        region = None
        if not self._state.maximized:
            diameter = round(48*self._scale)
            region = api.gdi32.CreateRoundRectRgn(0, 0, rect.right+1, rect.bottom+1, diameter, diameter)
        if not api.user32.SetWindowRgn(self.hwnd, region, False) and region:
            api.gdi32.DeleteObject(region)
        self._invalidate()

    def _measure(self):
        s, scale = self._state, self._scale
        s.hover, s.pressed, s.focus = self._hover, self._pressed, self._focus
        self._layout = Layout(round(self._width/scale), round(self._height/scale), s)
        s.scroll = self._layout.scroll
        return self._layout

    def _invalidate(self):
        if not self.hwnd or not self._editors:
            return
        self._sync_state()
        view = self._measure()
        self._editors.configure(self._buffer, view.p, self._scale)
        self._editors.position(view, self._streams)
        win._api().user32.InvalidateRect(self.hwnd, None, False)

    def _invalidate_hit(self, name):
        if self._layout and name in self._layout.hits:
            self._invalidate_area(self._layout.hits[name].inset(-5))

    def _invalidate_area(self, box):
        if self.hwnd:
            rect = wt.RECT(*box.pixels(self._scale))
            win._api().user32.InvalidateRect(self.hwnd, byref(rect), False)

    def _paint(self, destination=None):
        if not self._layout:
            return
        api = win._api()
        ps = win.PAINTSTRUCT()
        dc = destination or api.user32.BeginPaint(self.hwnd, byref(ps))
        try:
            left, top, right, bottom = (0, 0, self._width, self._height) if destination else (
                ps.rcPaint.left, ps.rcPaint.top, ps.rcPaint.right, ps.rcPaint.bottom)
            width, height = right-left, bottom-top
            if width < 1 or height < 1:
                return
            self._buffer.ensure(dc, self._width, self._height)
            dirty = Box(*(v/self._scale for v in (left, top, width, height)))
            canvas = Canvas(self._buffer, self._scale, dirty)
            try:
                with canvas.clip(dirty):
                    canvas.background(self._state.dark)
                    self._measure().draw(canvas)
            finally:
                canvas.close()
            api.gdi32.BitBlt(dc, left, top, width, height, self._buffer.dc, left, top, win.SRCCOPY)
        finally:
            if not destination:
                api.user32.EndPaint(self.hwnd, byref(ps))

    def _hit_test(self, x, y):
        return self._layout.hit(x/self._scale, y/self._scale) if self._layout else None

    def _mouse_move(self, x, y):
        if self._drag_scroll and self._layout.travel:
            origin, start = self._drag_scroll
            self._scroll(start + round((y-origin)*self._layout.max_scroll/self._layout.travel/self._scale))
            return
        if not self._tracking_mouse and self.hwnd:
            event = win.TRACKMOUSEEVENT(ct.sizeof(win.TRACKMOUSEEVENT), win.TME_LEAVE, self.hwnd, 0)
            win._api().user32.TrackMouseEvent(byref(event))
            self._tracking_mouse = True
        hit = self._hit_test(x, y)
        if hit != self._hover:
            previous, self._hover = self._hover, hit
            self._invalidate_hit(previous)
            self._invalidate_hit(hit)

    def _pointer(self, x, y, down):
        api = win._api().user32
        hit = self._hit_test(x, y)
        if down:
            self._pressed = hit
            self._set_focus(None)
            if hit == "scroll":
                self._drag_scroll = y, self._state.scroll
            if hit:
                api.SetCapture(self.hwnd)
                self._invalidate_hit(hit)
            return
        pressed, self._pressed = self._pressed, None
        self._drag_scroll = None
        if api.GetCapture() == self.hwnd:
            api.ReleaseCapture()
        self._invalidate_hit(pressed)
        if pressed and pressed == hit and hit != "scroll":
            self._activate(hit)

    def _scroll(self, offset):
        value = min(self._layout.max_scroll, max(0, offset))
        if value != self._state.scroll:
            self._state.scroll = value
            self._invalidate()

    def _set_focus(self, key):
        old, self._focus = self._focus, key
        view = self._layout
        if view and key in view.body_hits:
            box = view.hits[key]
            diff = min(0, box.y-TOP-5) or max(0, box.y+box.h-TOP-view.viewport.h+5)
            if diff:
                self._scroll(view.scroll+round(diff))
        self._invalidate_hit(old)
        self._invalidate_hit(key)
        handle = self._editors.handles.get(self._state.log if key == "stream" else key, self.hwnd)
        win._api().user32.SetFocus(handle)

    def _key(self, vk, repeated=False):
        api = win._api().user32
        ctrl = api.GetKeyState(0x11) < 0
        focus, view = self._focus, self._layout
        if not view:
            return False
        if vk == win.VK_ESCAPE:
            if not repeated:
                if self._state.modal:
                    self._dismiss()
                else:
                    self.minimize()
            return True
        if vk == 9:
            step = -1 if api.GetKeyState(0x10) < 0 else 1
            tabs = view.tabs
            i = tabs.index(focus) if focus in tabs else (-1 if step > 0 else 0)
            if tabs:
                self._set_focus(tabs[(i+step) % len(tabs)])
            return True
        if not self._state.modal and ctrl and 49 <= vk <= 52:
            if not repeated:
                self._go(tuple(PAGES)[vk-49], keyboard=True)
            return True
        if focus in view.controls:
            if ctrl and vk == 65:
                api.SendMessageW(api.GetFocus(), EM_SETSEL, 0, -1)
                return True
            if vk == 13 and focus in ("host", "port"):
                if not repeated:
                    self._stop_target_save_timer()
                    self._flush_valid_target()
                    self._invalidate()
                return True
            return False
        if vk in (13, 32):
            if not repeated and focus in view.tabs:
                self._activate(focus)
            return True
        if vk in (35, 36, 37, 39):  # End, Home, Left, Right
            for pair in (("light", "dark"), ("log_launcher", "log_backend")):
                if focus in pair:
                    key = pair[int(vk in (35, 39))]
                    self._activate(key)
                    self._set_focus(key)
                    return True
        if not self._state.modal and vk in (33, 34, 35, 36, 38, 40):
            size = view.viewport.h-32
            self._scroll({33:view.scroll-size, 34:view.scroll+size, 35:view.max_scroll,
                          36:0, 38:view.scroll-48, 40:view.scroll+48}[vk])
            return True
        return False

    def _toast(self, message):
        self._state.toast = message
        win._api().user32.SetTimer(self.hwnd, TOAST, 1650, None)
        self._invalidate()

    def _animate(self, name):
        if self._motion:
            self._animation_start = time.monotonic()
            if win._api().user32.SetTimer(self.hwnd, ANIMATE, 16, None):
                self._state.animation = name, 0

    def _timer(self, timer):
        api = win._api().user32
        if timer == ANIMATE:
            fraction = min(1, (time.monotonic()-self._animation_start)/.13)
            name = self._state.animation[0]
            self._state.animation = name, 1-(1-fraction)**3
            self._invalidate_hit(name)
            if fraction == 1:
                api.KillTimer(self.hwnd, timer)
        elif timer == win.TARGET_SAVE_TIMER_ID:
            self._stop_target_save_timer()
            self._flush_valid_target()
            self._invalidate()
        elif timer in (TOAST, SCROLLED):
            api.KillTimer(self.hwnd, timer)
            if timer == TOAST:
                self._state.toast = ""
            elif self._state.log in self._editors.visible:
                self._on_scrolled()
            self._invalidate()

    def _command(self, control, event):
        if control in (1001, 1002) and event == win.EN_CHANGE and self._use_custom_target:
            if not self._suppress_target_notifications:
                self._invalidate_target_display()
                self._schedule_target_save()
        elif self._editors and 1001 <= control <= 1005:
            key = tuple(self._editors.handles)[control-1001]
            if event == 0x100:  # EN_SETFOCUS
                old = self._focus
                self._focus = "stream" if key in CHANNELS else key
                self._invalidate_hit(old)
                self._invalidate_hit(self._focus)
            elif event == 0x602 and key == self._state.log and not self._editors.changing:
                win._api().user32.SetTimer(self.hwnd, SCROLLED, 25, None)

    def _window_proc(self, message, wparam, lparam):
        if message == win.WM_MOUSELEAVE:
            self._tracking_mouse = False
            old, self._hover = self._hover, None
            self._invalidate_hit(old)
            return 0
        if message == win.WM_COMMAND:
            self._command(wparam & 0xFFFF, wparam >> 16)
            return 0
        api = win._api().user32
        if message in (WM_NCCALCSIZE, 0x85):  # WM_NCPAINT
            return 0
        if message == WM_GETMINMAXINFO:
            m = win.monitor(self.hwnd)
            size = ct.cast(lparam, ct.POINTER(win.MinMaxInfo)).contents
            size.min_track = wt.POINT(*dimensions(m.work, self._scale, 960, 640))
            size.max_position = wt.POINT(m.work.left-m.screen.left, m.work.top-m.screen.top)
            size.max_size = wt.POINT(m.work.right-m.work.left, m.work.bottom-m.work.top)
            return 0
        if message == WM_NCHITTEST and self._layout:
            point = wt.POINT(win._signed_word(lparam), win._signed_word(lparam >> 16))
            api.ScreenToClient(self.hwnd, byref(point))
            x, y = point.x/self._scale, point.y/self._scale
            edge = resize_hit(x, y, self._width/self._scale, self._height/self._scale, self._state.maximized)
            if self._state.modal:
                return 1
            if edge:
                return edge
            if y < TOP and not self._layout.hit(x, y):
                return win.HTCAPTION
            return 1
        if message == win.WM_ERASEBKGND:
            return 1
        if message in (win.WM_CTLCOLORSTATIC, win.WM_CTLCOLOREDIT) and self._editors:
            return self._editors.color(wparam)
        if message in (win.WM_PAINT, WM_PRINTCLIENT) and self._layout:
            self._paint(wparam if message == WM_PRINTCLIENT else None)
        elif message == win.WM_SIZE and wparam != win.SIZE_MINIMIZED:
            self._size()
        elif message == win.WM_DPICHANGED:
            self._dpi = (wparam & 0xffff) or 96
            rect = ct.cast(lparam, ct.POINTER(wt.RECT)).contents
            api.SetWindowPos(self.hwnd, None, rect.left, rect.top, rect.right-rect.left,
                             rect.bottom-rect.top, win.SWP_NOZORDER | win.SWP_NOACTIVATE)
            self._size()
        elif message == 0x1a:  # WM_SETTINGCHANGE
            self._motion = win.animations_enabled()
        elif message == win.WM_MOUSEMOVE:
            self._mouse_move(win._signed_word(lparam), win._signed_word(lparam >> 16))
        elif message in (win.WM_LBUTTONDOWN, win.WM_LBUTTONUP):
            self._pointer(win._signed_word(lparam), win._signed_word(lparam >> 16),
                          message == win.WM_LBUTTONDOWN)
        elif message == WM_CAPTURECHANGED:
            old, self._pressed, self._drag_scroll = self._pressed, None, None
            self._invalidate_hit(old)
        elif message == WM_MOUSEWHEEL and not self._state.modal:
            self._scroll(self._state.scroll-round(win._signed_word(wparam >> 16)*.6))
        elif message == win.WM_KEYDOWN and self._key(wparam, bool(lparam & 1 << 30)):
            return 0
        elif message == win.WM_TIMER:
            self._timer(wparam)
        elif message == win.WM_APP_DISPATCH:
            self._drain_pending()
        elif message == win.WM_CLOSE:
            self._request_close()
        elif message == win.WM_DESTROY:
            self._closing = True
            api.PostQuitMessage(0)
        elif message == 0x82:  # WM_NCDESTROY, after child controls have released their fonts
            handle, self.hwnd = self.hwnd, None
            win._WINDOWS.pop(handle, None)
            if self._editors:
                self._editors.close()
            self._buffer.close()
            return api.DefWindowProcW(handle, message, wparam, lparam)
        else:
            return api.DefWindowProcW(self.hwnd, message, wparam, lparam)
        return 0

    def _record_ui_error(self, error):
        self._last_ui_error = f"{type(error).__name__}: {error}"
