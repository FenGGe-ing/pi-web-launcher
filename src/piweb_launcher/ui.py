"""Dependency-free Win32 UI for the PiWeb launcher.

The window is intentionally drawn with GDI instead of a UI framework so the
single-file launcher has no runtime dependencies.  Public setters are safe to
call from bootstrap, registry, npm, and backend-output worker threads.
"""

from __future__ import annotations

import ctypes
import os
import threading
import time
from collections import deque
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from ctypes import wintypes

from .backend import build_url
from .models import StatusEvent, StatusLevel
from .settings import valid_host, valid_port
from .ui_glass import Glass


WINDOW_WIDTH = 560
WINDOW_HEIGHT = 360
UI_SCALE = 0.93
DEFAULT_HOST = "localhost"
DEFAULT_PORT = 30141
_SERVICE_CALLBACKS = frozenset({"on_toggle_service", "on_open_web", "on_recheck"})
_SERVICE_FIELDS = frozenset({"active_url", "pending_url", "shared", "uncertain", "can_stop_owned"})


def _display_url(host: str, port: int) -> str:
    return build_url(host, port) + "/"

# Window messages and styles.
WM_NCCREATE = 0x0081
WM_CREATE = 0x0001
WM_DESTROY = 0x0002
WM_CLOSE = 0x0010
WM_PAINT = 0x000F
WM_ERASEBKGND = 0x0014
WM_COMMAND = 0x0111
WM_TIMER = 0x0113
WM_CTLCOLORSTATIC = 0x0138
WM_CTLCOLOREDIT = 0x0133
WM_LBUTTONDOWN = 0x0201
WM_LBUTTONUP = 0x0202
WM_MOUSEMOVE = 0x0200
WM_MOUSELEAVE = 0x02A3
WM_KEYDOWN = 0x0100
WM_SIZE = 0x0005
WM_DPICHANGED = 0x02E0
WM_SETFONT = 0x0030
WM_SETICON = 0x0080
WM_APP_DISPATCH = 0x8000 + 41
WM_NCLBUTTONDOWN = 0x00A1

STATUS_ANIMATION_TIMER_ID = 0x5049
STATUS_ANIMATION_INTERVAL_MS = 90
STATUS_TRANSITION_STEPS = 10
TARGET_SAVE_TIMER_ID = 0x5054
TARGET_SAVE_DEBOUNCE_MS = 500

VK_ESCAPE = 0x1B
HTCAPTION = 2
SIZE_MINIMIZED = 1

WS_POPUP = 0x80000000
WS_CHILD = 0x40000000
WS_VISIBLE = 0x10000000
WS_TABSTOP = 0x00010000
WS_CLIPCHILDREN = 0x02000000
ES_AUTOHSCROLL = 0x0080
ES_NUMBER = 0x2000
EN_CHANGE = 0x0300
WS_EX_APPWINDOW = 0x00040000

CS_VREDRAW = 0x0001
CS_HREDRAW = 0x0002
CS_DBLCLKS = 0x0008

SW_SHOW = 5
SW_MINIMIZE = 6
SW_SHOWNORMAL = 1
SWP_NOZORDER = 0x0004
SWP_NOACTIVATE = 0x0010

DT_LEFT = 0x0000
DT_CENTER = 0x0001
DT_RIGHT = 0x0002
DT_VCENTER = 0x0004
DT_SINGLELINE = 0x0020
DT_END_ELLIPSIS = 0x8000
DT_NOPREFIX = 0x0800

TRANSPARENT = 1
PS_SOLID = 0
SRCCOPY = 0x00CC0020
FW_NORMAL = 400
FW_SEMIBOLD = 600
FW_BOLD = 700
DEFAULT_CHARSET = 1
CLEARTYPE_QUALITY = 5
DEFAULT_PITCH = 0
IDC_ARROW = 32512
IDI_APPLICATION = 32512
IMAGE_ICON = 1
ICON_SMALL = 0
ICON_BIG = 1
LR_SHARED = 0x00008000
APP_ICON_RESOURCE_ID = 1
SM_CXICON = 11
SM_CYICON = 12
SM_CXSMICON = 49
SM_CYSMICON = 50
TME_LEAVE = 0x00000002

COLOR_BG = (22, 22, 22)
COLOR_FRAME = (26, 26, 26)
COLOR_CARD = (18, 18, 18)
COLOR_CARD_ALT = (33, 33, 33)
COLOR_INPUT = (18, 18, 18)
COLOR_BORDER = (58, 58, 58)
COLOR_CARD_BORDER = (55, 55, 55)
COLOR_INPUT_BORDER = (60, 60, 60)
COLOR_BORDER_SOFT = (48, 48, 48)
COLOR_TEXT = (245, 246, 248)
COLOR_DETAIL_PRIMARY = (162, 162, 162)
COLOR_DETAIL = (184, 184, 184)
COLOR_LABEL = (168, 168, 168)
COLOR_TOGGLE_TEXT = (178, 178, 178)
COLOR_PLACEHOLDER = (87, 87, 87)
COLOR_MUTED = (154, 169, 184)
COLOR_DIM = (105, 105, 105)
COLOR_LINK = (138, 156, 177)
COLOR_IDLE = (112, 118, 126)
COLOR_STARTING = (242, 184, 66)
COLOR_STARTING_TEXT = (250, 218, 145)
COLOR_ACCENT = (35, 197, 94)
COLOR_ACCENT_HOVER = (45, 210, 106)
COLOR_ACCENT_DARK = (28, 58, 40)
COLOR_ACCENT_DARK_HOVER = (35, 73, 50)
COLOR_ACCENT_BORDER = (58, 117, 78)
COLOR_SUCCESS_TEXT = (170, 232, 187)
COLOR_GREEN_TEXT = (215, 247, 224)
COLOR_WINDOW_BORDER = (68, 68, 68)
COLOR_SUCCESS = COLOR_ACCENT
COLOR_WARNING = (246, 184, 76)
COLOR_ERROR = (239, 68, 68)
COLOR_ERROR_TEXT = (255, 179, 179)
COLOR_ERROR_DARK = (67, 29, 35)
COLOR_DANGER_HOVER = (91, 39, 46)


LRESULT = ctypes.c_ssize_t
WNDPROC = getattr(ctypes, "WINFUNCTYPE", ctypes.CFUNCTYPE)(
    LRESULT,
    wintypes.HWND,
    wintypes.UINT,
    wintypes.WPARAM,
    wintypes.LPARAM,
)


class WNDCLASSEXW(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.UINT),
        ("style", wintypes.UINT),
        ("lpfnWndProc", WNDPROC),
        ("cbClsExtra", ctypes.c_int),
        ("cbWndExtra", ctypes.c_int),
        ("hInstance", wintypes.HINSTANCE),
        ("hIcon", wintypes.HICON),
        ("hCursor", wintypes.HANDLE),
        ("hbrBackground", wintypes.HBRUSH),
        ("lpszMenuName", wintypes.LPCWSTR),
        ("lpszClassName", wintypes.LPCWSTR),
        ("hIconSm", wintypes.HICON),
    ]


class CREATESTRUCTW(ctypes.Structure):
    _fields_ = [
        ("lpCreateParams", ctypes.c_void_p),
        ("hInstance", wintypes.HINSTANCE),
        ("hMenu", wintypes.HMENU),
        ("hwndParent", wintypes.HWND),
        ("cy", ctypes.c_int),
        ("cx", ctypes.c_int),
        ("y", ctypes.c_int),
        ("x", ctypes.c_int),
        ("style", ctypes.c_long),
        ("lpszName", wintypes.LPCWSTR),
        ("lpszClass", wintypes.LPCWSTR),
        ("dwExStyle", wintypes.DWORD),
    ]


class PAINTSTRUCT(ctypes.Structure):
    _fields_ = [
        ("hdc", wintypes.HDC),
        ("fErase", wintypes.BOOL),
        ("rcPaint", wintypes.RECT),
        ("fRestore", wintypes.BOOL),
        ("fIncUpdate", wintypes.BOOL),
        ("rgbReserved", ctypes.c_byte * 32),
    ]


class TRACKMOUSEEVENT(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("dwFlags", wintypes.DWORD),
        ("hwndTrack", wintypes.HWND),
        ("dwHoverTime", wintypes.DWORD),
    ]


@dataclass(slots=True)
class WindowHandlers:
    """Callbacks invoked by user actions.

    Long-running service and utility callbacks are dispatched on daemon worker
    threads. Setting callbacks run synchronously. on_exit signals cancellation
    before the final settings flush. Cleanup runs after the message loop.
    """

    on_toggle_service: Callable[[str, int, bool], Any] | None = None
    on_auto_update_changed: Callable[[bool], Any] | None = None
    on_target_changed: Callable[[str, int, bool], Any] | None = None
    on_open_web: Callable[[], Any] | None = None
    on_open_log: Callable[[], Any] | None = None
    on_exit: Callable[[], Any] | None = None
    # Preserve the optional controller ABI without adding controls.
    on_theme_changed: Callable[[str], None] | None = None
    on_check_updates: Callable[[], None] | None = None
    on_recheck: Callable[[], None] | None = None


class _WinApi:
    def __init__(self) -> None:
        if os.name != "nt":
            raise RuntimeError("PiWeb's Win32 UI is only available on Windows")
        self.user32 = ctypes.WinDLL("user32", use_last_error=True)
        self.gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)
        self.kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        try:
            self.dwmapi = ctypes.WinDLL("dwmapi", use_last_error=True)
            self.dwmapi.DwmSetWindowAttribute.argtypes = (
                wintypes.HWND,
                wintypes.DWORD,
                ctypes.c_void_p,
                wintypes.DWORD,
            )
            self.dwmapi.DwmSetWindowAttribute.restype = ctypes.c_long
        except OSError:
            self.dwmapi = None

        u = self.user32
        g = self.gdi32
        k = self.kernel32
        k.GetModuleHandleW.argtypes = (wintypes.LPCWSTR,)
        k.GetModuleHandleW.restype = wintypes.HMODULE

        u.RegisterClassExW.argtypes = (ctypes.POINTER(WNDCLASSEXW),)
        u.RegisterClassExW.restype = wintypes.ATOM
        u.CreateWindowExW.argtypes = (
            wintypes.DWORD,
            wintypes.LPCWSTR,
            wintypes.LPCWSTR,
            wintypes.DWORD,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            wintypes.HWND,
            wintypes.HMENU,
            wintypes.HINSTANCE,
            ctypes.c_void_p,
        )
        u.CreateWindowExW.restype = wintypes.HWND
        u.DefWindowProcW.argtypes = (
            wintypes.HWND,
            wintypes.UINT,
            wintypes.WPARAM,
            wintypes.LPARAM,
        )
        u.DefWindowProcW.restype = LRESULT
        u.DestroyWindow.argtypes = (wintypes.HWND,)
        u.DestroyWindow.restype = wintypes.BOOL
        u.ShowWindow.argtypes = (wintypes.HWND, ctypes.c_int)
        u.ShowWindow.restype = wintypes.BOOL
        u.UpdateWindow.argtypes = (wintypes.HWND,)
        u.UpdateWindow.restype = wintypes.BOOL
        u.GetMessageW.argtypes = (
            ctypes.POINTER(wintypes.MSG),
            wintypes.HWND,
            wintypes.UINT,
            wintypes.UINT,
        )
        u.GetMessageW.restype = wintypes.BOOL
        u.TranslateMessage.argtypes = (ctypes.POINTER(wintypes.MSG),)
        u.DispatchMessageW.argtypes = (ctypes.POINTER(wintypes.MSG),)
        u.DispatchMessageW.restype = LRESULT
        u.PostQuitMessage.argtypes = (ctypes.c_int,)
        u.PostMessageW.argtypes = (
            wintypes.HWND,
            wintypes.UINT,
            wintypes.WPARAM,
            wintypes.LPARAM,
        )
        u.PostMessageW.restype = wintypes.BOOL
        u.SetTimer.argtypes = (
            wintypes.HWND,
            ctypes.c_size_t,
            wintypes.UINT,
            ctypes.c_void_p,
        )
        u.SetTimer.restype = ctypes.c_size_t
        u.KillTimer.argtypes = (wintypes.HWND, ctypes.c_size_t)
        u.KillTimer.restype = wintypes.BOOL
        u.SendMessageW.argtypes = (
            wintypes.HWND,
            wintypes.UINT,
            wintypes.WPARAM,
            wintypes.LPARAM,
        )
        u.SendMessageW.restype = LRESULT
        u.BeginPaint.argtypes = (wintypes.HWND, ctypes.POINTER(PAINTSTRUCT))
        u.BeginPaint.restype = wintypes.HDC
        u.EndPaint.argtypes = (wintypes.HWND, ctypes.POINTER(PAINTSTRUCT))
        u.GetClientRect.argtypes = (wintypes.HWND, ctypes.POINTER(wintypes.RECT))
        u.InvalidateRect.argtypes = (
            wintypes.HWND,
            ctypes.POINTER(wintypes.RECT),
            wintypes.BOOL,
        )
        u.SetWindowPos.argtypes = (
            wintypes.HWND,
            wintypes.HWND,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            wintypes.UINT,
        )
        u.GetSystemMetrics.argtypes = (ctypes.c_int,)
        u.GetSystemMetrics.restype = ctypes.c_int
        u.GetWindowTextLengthW.argtypes = (wintypes.HWND,)
        u.GetWindowTextLengthW.restype = ctypes.c_int
        u.GetWindowTextW.argtypes = (
            wintypes.HWND,
            wintypes.LPWSTR,
            ctypes.c_int,
        )
        u.GetWindowTextW.restype = ctypes.c_int
        u.SetWindowTextW.argtypes = (wintypes.HWND, wintypes.LPCWSTR)
        u.SetWindowTextW.restype = wintypes.BOOL
        u.EnableWindow.argtypes = (wintypes.HWND, wintypes.BOOL)
        u.SetFocus.argtypes = (wintypes.HWND,)
        u.ReleaseCapture.restype = wintypes.BOOL
        u.SetCapture.argtypes = (wintypes.HWND,)
        u.TrackMouseEvent.argtypes = (ctypes.POINTER(TRACKMOUSEEVENT),)
        u.SetWindowRgn.argtypes = (
            wintypes.HWND,
            wintypes.HRGN,
            wintypes.BOOL,
        )
        u.LoadCursorW.argtypes = (wintypes.HINSTANCE, ctypes.c_void_p)
        u.LoadCursorW.restype = wintypes.HANDLE
        u.LoadIconW.argtypes = (wintypes.HINSTANCE, ctypes.c_void_p)
        u.LoadIconW.restype = wintypes.HICON
        u.LoadImageW.argtypes = (
            wintypes.HINSTANCE,
            ctypes.c_void_p,
            wintypes.UINT,
            ctypes.c_int,
            ctypes.c_int,
            wintypes.UINT,
        )
        u.LoadImageW.restype = wintypes.HANDLE
        if hasattr(u, "GetDpiForWindow"):
            u.GetDpiForWindow.argtypes = (wintypes.HWND,)
            u.GetDpiForWindow.restype = wintypes.UINT

        g.CreateSolidBrush.argtypes = (wintypes.COLORREF,)
        g.CreateSolidBrush.restype = wintypes.HBRUSH
        g.CreateCompatibleDC.argtypes = (wintypes.HDC,)
        g.CreateCompatibleDC.restype = wintypes.HDC
        g.DeleteDC.argtypes = (wintypes.HDC,)
        g.DeleteDC.restype = wintypes.BOOL
        g.CreateCompatibleBitmap.argtypes = (
            wintypes.HDC,
            ctypes.c_int,
            ctypes.c_int,
        )
        g.CreateCompatibleBitmap.restype = wintypes.HBITMAP
        g.BitBlt.argtypes = (
            wintypes.HDC,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            wintypes.HDC,
            ctypes.c_int,
            ctypes.c_int,
            wintypes.DWORD,
        )
        g.BitBlt.restype = wintypes.BOOL
        g.CreatePen.argtypes = (ctypes.c_int, ctypes.c_int, wintypes.COLORREF)
        g.CreatePen.restype = wintypes.HPEN
        g.SelectObject.argtypes = (wintypes.HDC, wintypes.HGDIOBJ)
        g.SelectObject.restype = wintypes.HGDIOBJ
        g.DeleteObject.argtypes = (wintypes.HGDIOBJ,)
        u.FillRect.argtypes = (
            wintypes.HDC,
            ctypes.POINTER(wintypes.RECT),
            wintypes.HBRUSH,
        )
        g.RoundRect.argtypes = (
            wintypes.HDC,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
        )
        g.Ellipse.argtypes = (
            wintypes.HDC,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
        )
        g.SetBkMode.argtypes = (wintypes.HDC, ctypes.c_int)
        g.SetTextColor.argtypes = (wintypes.HDC, wintypes.COLORREF)
        g.SetBkColor.argtypes = (wintypes.HDC, wintypes.COLORREF)
        g.CreateFontW.argtypes = (
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            wintypes.DWORD,
            wintypes.DWORD,
            wintypes.DWORD,
            wintypes.DWORD,
            wintypes.DWORD,
            wintypes.DWORD,
            wintypes.DWORD,
            wintypes.DWORD,
            wintypes.LPCWSTR,
        )
        g.CreateFontW.restype = wintypes.HFONT
        u.DrawTextW.argtypes = (
            wintypes.HDC,
            wintypes.LPCWSTR,
            ctypes.c_int,
            ctypes.POINTER(wintypes.RECT),
            wintypes.UINT,
        )
        u.DrawTextW.restype = ctypes.c_int
        g.CreateRoundRectRgn.argtypes = (
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
        )
        g.CreateRoundRectRgn.restype = wintypes.HRGN


_API: _WinApi | None = None
_WINDOWS: dict[int, ModernPiWebWindow] = {}
_PENDING_WINDOWS: dict[int, ModernPiWebWindow] = {}
_CLASS_NAME = "PiWebLauncherModernWindow_v2"
_CLASS_REGISTERED = False
_WINDOW_ICON_LARGE: wintypes.HICON | None = None
_WINDOW_ICON_SMALL: wintypes.HICON | None = None


def _api() -> _WinApi:
    global _API
    if _API is None:
        _API = _WinApi()
    return _API


def _handle_value(handle: Any) -> int:
    if handle is None:
        return 0
    if isinstance(handle, int):
        return handle
    return int(ctypes.cast(handle, ctypes.c_void_p).value or 0)


def _valid_gdi_handle(handle: Any) -> bool:
    value = _handle_value(handle)
    return value not in {0, -1, int(ctypes.c_void_p(-1).value or -1)}


def _load_app_icons(
    instance: wintypes.HINSTANCE,
) -> tuple[wintypes.HICON, wintypes.HICON]:
    api = _api()
    resource = ctypes.c_void_p(APP_ICON_RESOURCE_ID)
    large = api.user32.LoadImageW(
        instance,
        resource,
        IMAGE_ICON,
        api.user32.GetSystemMetrics(SM_CXICON),
        api.user32.GetSystemMetrics(SM_CYICON),
        LR_SHARED,
    )
    small = api.user32.LoadImageW(
        instance,
        resource,
        IMAGE_ICON,
        api.user32.GetSystemMetrics(SM_CXSMICON),
        api.user32.GetSystemMetrics(SM_CYSMICON),
        LR_SHARED,
    )
    resource_icon = api.user32.LoadIconW(instance, resource)
    fallback = api.user32.LoadIconW(None, ctypes.c_void_p(IDI_APPLICATION))
    return (
        wintypes.HICON(large or resource_icon or fallback),
        wintypes.HICON(small or resource_icon or fallback),
    )


@WNDPROC
def _global_window_proc(
    hwnd: wintypes.HWND,
    message: int,
    wparam: int,
    lparam: int,
) -> int:
    key = _handle_value(hwnd)
    window = _WINDOWS.get(key)
    if message == WM_NCCREATE:
        try:
            create = ctypes.cast(
                lparam,
                ctypes.POINTER(CREATESTRUCTW),
            ).contents
            identity = int(create.lpCreateParams or 0)
            window = _PENDING_WINDOWS.pop(identity, None)
            if window is not None:
                _WINDOWS[key] = window
                window.hwnd = hwnd
        except (TypeError, ValueError):
            window = None
    if window is not None:
        try:
            return int(window._window_proc(message, wparam, lparam))
        except Exception as exc:
            window._record_ui_error(exc)
    return int(_api().user32.DefWindowProcW(hwnd, message, wparam, lparam))


def _register_window_class() -> None:
    global _CLASS_REGISTERED, _WINDOW_ICON_LARGE, _WINDOW_ICON_SMALL
    if _CLASS_REGISTERED:
        return
    api = _api()
    instance = api.kernel32.GetModuleHandleW(None)
    cursor = api.user32.LoadCursorW(None, ctypes.c_void_p(IDC_ARROW))
    large_icon, small_icon = _load_app_icons(instance)
    _WINDOW_ICON_LARGE = large_icon
    _WINDOW_ICON_SMALL = small_icon
    window_class = WNDCLASSEXW(
        cbSize=ctypes.sizeof(WNDCLASSEXW),
        style=CS_HREDRAW | CS_VREDRAW | CS_DBLCLKS,
        lpfnWndProc=_global_window_proc,
        cbClsExtra=0,
        cbWndExtra=0,
        hInstance=instance,
        hIcon=large_icon,
        hCursor=cursor,
        hbrBackground=None,
        lpszMenuName=None,
        lpszClassName=_CLASS_NAME,
        hIconSm=small_icon,
    )
    atom = api.user32.RegisterClassExW(ctypes.byref(window_class))
    if not atom:
        error = ctypes.get_last_error()
        # ERROR_CLASS_ALREADY_EXISTS
        if error != 1410:
            raise ctypes.WinError(error)
    _CLASS_REGISTERED = True


class ModernPiWebWindow:
    """Compact PiWeb control window backed by one Win32 message loop."""

    _preview = False
    _uncertain = False
    _can_stop_owned = False
    _shared = False
    _active_url = ""
    _pending_url = ""
    _before_validation: tuple[str, str, str] | None = None
    _posted_service_revision = _applied_service_revision = 0

    _base_hits = {
        "minimize": (472, 14, 24, 25),
        "close": (506, 14, 24, 25),
        "service": (32, 78, 496, 92),
        "custom": (92, 244, 52, 24),
        "web": (32, 284, 98, 41),
        "auto_update": (146, 284, 104, 41),
        "log": (266, 284, 132, 41),
        "exit": (414, 284, 92, 41),
    }

    def __init__(
        self,
        handlers: WindowHandlers | Mapping[str, Callable[..., Any]] | object | None = None,
        *,
        callbacks: Mapping[str, Callable[..., Any]] | None = None,
        title: str = "PiWeb",
        host: str = DEFAULT_HOST,
        port: int = DEFAULT_PORT,
        use_custom_target: bool = False,
        auto_update: bool = True,
    ) -> None:
        if not valid_host(host) or not valid_port(port):
            raise ValueError("invalid initial PiWeb target")
        _enable_dpi_awareness()
        _register_window_class()
        self._handlers = handlers or WindowHandlers()
        self._callbacks = dict(callbacks or {})
        self._preview = os.environ.get("PIWEB_LAUNCHER_UI_PREVIEW") == "1"
        self.title = title
        self.hwnd: wintypes.HWND | None = None
        self._host_edit: wintypes.HWND | None = None
        self._port_edit: wintypes.HWND | None = None
        self._edit_font: wintypes.HFONT | None = None
        self._edit_brush: wintypes.HBRUSH | None = None
        self._text_fonts: dict[tuple[int, int, int], wintypes.HFONT] = {}
        self._dpi = 96
        self._status = "正在准备 PiWeb"
        self._detail = "首次启动可能需要准备运行环境"
        self._level = "info"
        self._service_running = False
        self._service_state_known = False
        self._busy = False
        self._controller_busy = False
        self._inflight: set[str] = set()
        self._last_dispatch: dict[str, tuple[bool | None, float]] = {}
        self._auto_update = bool(auto_update)
        self._update_notice = False
        self._use_custom_target = bool(use_custom_target)
        self._target_host = host.strip()
        self._target_port = int(port)
        self._last_notified_target = (
            self._target_host,
            self._target_port,
            self._use_custom_target,
        )
        self._suppress_target_notifications = False
        self._target_save_timer_active = False
        self._hover: str | None = None
        self._pressed: str | None = None
        self._tracking_mouse = False
        self._closing = False
        self._exit_called = False
        self._indicator_phase = 0
        self._indicator_transition_step = STATUS_TRANSITION_STEPS
        self._indicator_start_color = COLOR_IDLE
        self._indicator_display_color = COLOR_IDLE
        self._indicator_target_color = COLOR_IDLE
        self._indicator_timer_active = False
        self._ui_thread_id = threading.get_ident()
        self._pending: deque[tuple[str, tuple[Any, ...]]] = deque()
        self._launcher_events: deque[str] = deque(maxlen=64)
        self._state_lock = threading.RLock()
        self._last_ui_error: str | None = None
        self._glass: Glass | None = None
        self._create_window()

    def run(self) -> int:
        """Show the window and run its message loop on the creating thread."""

        if self.hwnd is None:
            raise RuntimeError("window has already been destroyed")
        self._ui_thread_id = threading.get_ident()
        api = _api()
        api.user32.ShowWindow(self.hwnd, SW_SHOW)
        api.user32.UpdateWindow(self.hwnd)
        message = wintypes.MSG()
        while True:
            result = api.user32.GetMessageW(ctypes.byref(message), None, 0, 0)
            if result == 0:
                return int(message.wParam)
            if result == -1:
                raise ctypes.WinError(ctypes.get_last_error())
            api.user32.TranslateMessage(ctypes.byref(message))
            api.user32.DispatchMessageW(ctypes.byref(message))

    def set_status(
        self,
        text: str | StatusEvent,
        detail: str = "",
        level: str | StatusLevel = "info",
    ) -> None:
        """Set the primary and secondary status text from any thread."""

        if isinstance(text, StatusEvent):
            event = text
            text = event.message
            detail = event.detail or ""
            level = event.level
        normalized_level = (
            level.value if isinstance(level, StatusLevel) else str(level).lower()
        )
        if normalized_level == "normal":
            normalized_level = "info"
        if normalized_level not in {"info", "success", "warning", "error"}:
            normalized_level = "info"
        self._post("status", str(text), str(detail), normalized_level)

    def set_service_state(
        self,
        running: bool,
        *,
        detail: str | None = None,
    ) -> None:
        self._post("service", bool(running), detail)

    def set_active_target(
        self,
        host: str,
        port: int,
        use_custom_target: bool | None = None,
    ) -> None:
        if not valid_host(host) or not valid_port(port):
            raise ValueError("invalid PiWeb target")
        custom = self._use_custom_target if use_custom_target is None else bool(
            use_custom_target
        )
        self._post("target", host.strip(), int(port), custom)

    def set_auto_update(self, enabled: bool) -> None:
        """Update the displayed automatic-update preference from any thread."""

        self._post("auto_update", bool(enabled))

    def set_busy(self, busy: bool, detail: str | None = None) -> None:
        self._post("busy", bool(busy), detail)

    def set_workbench(self, **changes: Any) -> None:
        """Accept controller deltas without changing the original layout."""
        fields = {k: v for k, v in changes.items() if k in _SERVICE_FIELDS or k == "busy"}
        if fields:
            self._post("workbench", fields)

    def append_launcher_output(self, text: str) -> None:
        # Keep diagnostics separate from the service status and error text.
        with self._state_lock:
            if not self._closing:
                self._launcher_events.append(str(text)[:512])

    def append_backend_output(self, line: str) -> None:
        clean = str(line).strip()
        if clean:
            self._post("detail", clean[-180:])

    def get_target(self) -> tuple[str, int, bool]:
        """Return the current edited target.

        This method is intended for UI-thread callbacks.  Worker code should
        use the values supplied to action handlers.
        """

        host = self._read_text(self._host_edit).strip() or self._target_host
        port_text = self._read_text(self._port_edit).strip()
        try:
            port = int(port_text)
        except ValueError:
            port = self._target_port
        return host, port, self._use_custom_target

    def close(self) -> None:
        hwnd = self.hwnd
        if hwnd is None:
            return
        _api().user32.PostMessageW(hwnd, WM_CLOSE, 0, 0)

    destroy = close

    def minimize(self) -> None:
        self._post("minimize")

    def _create_window(self) -> None:
        api = _api()
        instance = api.kernel32.GetModuleHandleW(None)
        preview_dpi = os.environ.get("PIWEB_PREVIEW_DPI") if self._preview else None
        simulated = preview_dpi in ("96", "120", "144")
        dpi = int(preview_dpi) if simulated else _system_dpi()
        self._dpi = dpi
        width = self._scale(WINDOW_WIDTH)
        height = self._scale(WINDOW_HEIGHT)
        x = max(0, (api.user32.GetSystemMetrics(0) - width) // 2)
        y = max(0, (api.user32.GetSystemMetrics(1) - height) // 2)
        identity = id(self)
        _PENDING_WINDOWS[identity] = self
        hwnd = api.user32.CreateWindowExW(
            WS_EX_APPWINDOW,
            _CLASS_NAME,
            self.title,
            WS_POPUP | WS_CLIPCHILDREN,
            x,
            y,
            width,
            height,
            None,
            None,
            instance,
            ctypes.c_void_p(identity),
        )
        if not hwnd:
            _PENDING_WINDOWS.pop(identity, None)
            raise ctypes.WinError(ctypes.get_last_error())
        self.hwnd = hwnd
        if _WINDOW_ICON_LARGE:
            api.user32.SendMessageW(
                hwnd,
                WM_SETICON,
                ICON_BIG,
                _handle_value(_WINDOW_ICON_LARGE),
            )
        if _WINDOW_ICON_SMALL:
            api.user32.SendMessageW(
                hwnd,
                WM_SETICON,
                ICON_SMALL,
                _handle_value(_WINDOW_ICON_SMALL),
            )
        if not simulated and hasattr(api.user32, "GetDpiForWindow"):
            self._dpi = int(api.user32.GetDpiForWindow(hwnd) or dpi)
        self._create_edit_controls()
        self._apply_rounding()
        self._apply_dwm_style()

    def _create_edit_controls(self) -> None:
        assert self.hwnd is not None
        api = _api()
        instance = api.kernel32.GetModuleHandleW(None)
        edit_style = WS_CHILD | WS_VISIBLE | WS_TABSTOP | ES_AUTOHSCROLL
        self._suppress_target_notifications = True
        try:
            self._host_edit = api.user32.CreateWindowExW(
                0,
                "EDIT",
                self._target_host,
                edit_style,
                0,
                0,
                0,
                0,
                self.hwnd,
                1001,
                instance,
                None,
            )
            self._port_edit = api.user32.CreateWindowExW(
                0,
                "EDIT",
                str(self._target_port),
                edit_style | ES_NUMBER,
                0,
                0,
                0,
                0,
                self.hwnd,
                1002,
                instance,
                None,
            )
        finally:
            self._suppress_target_notifications = False
        if not self._host_edit or not self._port_edit:
            raise ctypes.WinError(ctypes.get_last_error())
        self._recreate_control_resources()
        self._layout_controls()
        self._enable_target_controls()

    def _recreate_control_resources(self) -> None:
        api = _api()
        self._clear_text_fonts()
        if self._edit_font:
            api.gdi32.DeleteObject(self._edit_font)
        if self._edit_brush:
            api.gdi32.DeleteObject(self._edit_brush)
        self._edit_font = api.gdi32.CreateFontW(
            -self._scale(12),
            0,
            0,
            0,
            FW_NORMAL,
            0,
            0,
            0,
            DEFAULT_CHARSET,
            0,
            0,
            CLEARTYPE_QUALITY,
            DEFAULT_PITCH,
            "Microsoft YaHei UI",
        )
        self._edit_brush = api.gdi32.CreateSolidBrush(_color(COLOR_INPUT))
        for control in (self._host_edit, self._port_edit):
            if control:
                api.user32.SendMessageW(
                    control,
                    WM_SETFONT,
                    _handle_value(self._edit_font),
                    1,
                )

    def _layout_controls(self) -> None:
        api = _api()
        placements = (
            (self._host_edit, (105, 196, 238, 24)),
            (self._port_edit, (423, 196, 63, 24)),
        )
        for control, (x, y, width, height) in placements:
            if control:
                api.user32.SetWindowPos(
                    control,
                    None,
                    self._scale(x),
                    self._scale(y),
                    self._scale(width),
                    self._scale(height),
                    SWP_NOZORDER | SWP_NOACTIVATE,
                )

    def _window_proc(self, message: int, wparam: int, lparam: int) -> int:
        if message == WM_PAINT:
            self._paint()
            return 0
        if message == WM_ERASEBKGND:
            return 1
        if (
            message == WM_TIMER
            and int(wparam) == STATUS_ANIMATION_TIMER_ID
        ):
            self._advance_indicator_animation()
            return 0
        if message == WM_TIMER and int(wparam) == TARGET_SAVE_TIMER_ID:
            self._stop_target_save_timer()
            self._flush_valid_target()
            return 0
        if message == WM_CTLCOLORSTATIC or message == WM_CTLCOLOREDIT:
            hdc = wintypes.HDC(wparam)
            api = _api()
            api.gdi32.SetBkColor(hdc, _color(COLOR_INPUT))
            api.gdi32.SetTextColor(
                hdc,
                _color(
                    COLOR_TEXT
                    if self._use_custom_target
                    else COLOR_PLACEHOLDER
                ),
            )
            return _handle_value(self._edit_brush)
        if message == WM_COMMAND:
            control_id = int(wparam) & 0xFFFF
            notification = (int(wparam) >> 16) & 0xFFFF
            if (
                notification == EN_CHANGE
                and control_id in {1001, 1002}
                and self._use_custom_target
            ):
                self._invalidate_target_display()
                if not self._suppress_target_notifications:
                    self._schedule_target_save()
                return 0
        if message == WM_MOUSEMOVE:
            self._mouse_move(_signed_word(lparam), _signed_word(lparam >> 16))
            return 0
        if message == WM_MOUSELEAVE:
            self._tracking_mouse = False
            if self._hover is not None:
                previous_hover = self._hover
                self._hover = None
                self._invalidate_hit(previous_hover)
            return 0
        if message == WM_LBUTTONDOWN:
            self._mouse_down(_signed_word(lparam), _signed_word(lparam >> 16))
            return 0
        if message == WM_LBUTTONUP:
            self._mouse_up(_signed_word(lparam), _signed_word(lparam >> 16))
            return 0
        if message == WM_KEYDOWN and wparam == VK_ESCAPE:
            self.minimize()
            return 0
        if message == WM_SIZE:
            if wparam != SIZE_MINIMIZED:
                self._apply_rounding()
            return 0
        if message == WM_DPICHANGED:
            self._handle_dpi_change(wparam, lparam)
            return 0
        if message == WM_APP_DISPATCH:
            self._drain_pending()
            return 0
        if message == WM_CLOSE:
            self._begin_close()
            return 0
        if message == WM_DESTROY:
            self._cleanup()
            _api().user32.PostQuitMessage(0)
            return 0
        return int(
            _api().user32.DefWindowProcW(self.hwnd, message, wparam, lparam)
        )

    def _paint(self) -> None:
        if self.hwnd is None:
            return
        api = _api()
        paint = PAINTSTRUCT()
        screen_hdc = api.user32.BeginPaint(self.hwnd, ctypes.byref(paint))
        if not screen_hdc:
            return
        hdc = screen_hdc
        memory_dc: wintypes.HDC | None = None
        memory_bitmap: wintypes.HBITMAP | None = None
        old_bitmap: wintypes.HGDIOBJ | None = None
        buffered = False
        try:
            client = wintypes.RECT()
            api.user32.GetClientRect(self.hwnd, ctypes.byref(client))
            client_width = max(1, client.right - client.left)
            client_height = max(1, client.bottom - client.top)
            memory_dc = api.gdi32.CreateCompatibleDC(screen_hdc)
            if memory_dc:
                memory_bitmap = api.gdi32.CreateCompatibleBitmap(
                    screen_hdc,
                    client_width,
                    client_height,
                )
                if memory_bitmap:
                    old_bitmap = api.gdi32.SelectObject(
                        memory_dc,
                        memory_bitmap,
                    )
                    if _valid_gdi_handle(old_bitmap):
                        hdc = memory_dc
                        buffered = True

            if self._glass is None:
                self._glass = Glass(api.gdi32, client_width, client_height,
                                    (COLOR_BG, COLOR_FRAME, COLOR_CARD))
            background = self._glass.brushes.get(COLOR_BG)
            if not background:
                background = api.gdi32.CreateSolidBrush(_color(COLOR_BG))
            api.user32.FillRect(hdc, ctypes.byref(client), background)
            if not self._glass.brushes:
                api.gdi32.DeleteObject(background)

            # The original launcher used one restrained, inset frame rather
            # than a stack of dashboard cards.  Keep that compact silhouette
            # so the controls read as one small desktop utility.
            self._draw_round_rect(
                hdc,
                (18, 18, 524, 324),
                COLOR_FRAME,
                COLOR_BORDER_SOFT,
                20,
                glass=True,
            )
            self._draw_text(
                hdc,
                "π PiWeb",
                (32, 25, 220, 39),
                COLOR_TEXT,
                22,
                FW_BOLD,
            )
            self._draw_text(
                hdc,
                self._access_url(),
                (308, 27, 150, 30),
                COLOR_LINK,
                12,
                flags=DT_RIGHT | DT_VCENTER | DT_SINGLELINE | DT_END_ELLIPSIS | DT_NOPREFIX,
            )
            self._draw_window_buttons(hdc)

            status_color = self._status_target_color()
            service_hover = self._hover == "service" and not self._initial_error()
            card_border = (
                COLOR_ACCENT_BORDER
                if service_hover and not self._busy
                else COLOR_CARD_BORDER
            )
            self._draw_round_rect(
                hdc,
                (32, 78, 496, 92),
                COLOR_CARD,
                card_border,
                20,
                glass=True,
            )
            self._draw_status_indicator(hdc, (56, 110, 22, 22))

            if self._service_running:
                primary_text = "已开启"
                service_text = f"PiWeb 后台服务: {self._card_address()}"
                detail_text = self._detail or "服务正在运行"
            else:
                primary_text = self._status or "未开启"
                service_text = self._detail or "PiWeb 后台服务尚未启动"
                detail_text = f"目标地址: {self._card_address()}"

            self._draw_text(
                hdc,
                primary_text,
                (92, 98, 248, 30),
                COLOR_TEXT,
                17,
                FW_SEMIBOLD,
            )
            self._draw_text(
                hdc,
                service_text,
                (92, 126, 286, 21),
                COLOR_DETAIL_PRIMARY if self._level != "error" else COLOR_ERROR,
                12,
            )
            self._draw_text(
                hdc,
                detail_text,
                (92, 146, 404, 19),
                COLOR_DETAIL if self._service_running else COLOR_DIM,
                12,
            )

            if self._busy:
                side_text = "处理中…"
            elif self._uncertain:
                side_text = "点击停止服务" if self._can_stop_owned else "点击重新核对"
            elif self._shared and service_hover:
                side_text = "点击断开连接"
            elif service_hover:
                side_text = "点击停止服务" if self._service_running else "点击启动服务"
            elif self._service_running:
                side_text = self._status or "服务运行中"
            elif self._level == "error":
                side_text = "启动失败"
            elif self._level == "warning":
                side_text = "需要注意"
            else:
                side_text = "等待启动"
            self._draw_text(
                hdc,
                side_text,
                (365, 99, 143, 29),
                (
                    COLOR_STARTING_TEXT
                    if self._busy
                    else COLOR_ERROR_TEXT
                    if self._level == "error"
                    else COLOR_SUCCESS_TEXT
                    if self._service_running
                    else status_color
                ),
                12,
                FW_NORMAL,
                DT_RIGHT | DT_VCENTER | DT_SINGLELINE | DT_END_ELLIPSIS | DT_NOPREFIX,
            )

            self._draw_text(
                hdc,
                "IP",
                (35, 190, 43, 37),
                COLOR_LABEL,
                12,
                flags=DT_LEFT | DT_VCENTER | DT_SINGLELINE | DT_NOPREFIX,
            )
            self._draw_input_border(hdc, (92, 188, 262, 39))
            self._draw_text(
                hdc,
                "端口",
                (365, 190, 42, 37),
                COLOR_LABEL,
                12,
                flags=DT_LEFT | DT_VCENTER | DT_SINGLELINE | DT_NOPREFIX,
            )
            self._draw_input_border(hdc, (410, 188, 88, 39))

            self._draw_toggle(hdc)
            self._draw_text(
                hdc,
                (
                    f"开启时使用 "
                    f"{self._effective_host()}:{self._effective_port()}"
                    if self._use_custom_target
                    else f"关闭时使用 {DEFAULT_HOST}:{DEFAULT_PORT}"
                ),
                (300, 241, 208, 30),
                COLOR_MUTED if self._use_custom_target else COLOR_DIM,
                11,
                flags=DT_RIGHT | DT_VCENTER | DT_SINGLELINE | DT_END_ELLIPSIS | DT_NOPREFIX,
            )

            self._draw_action_button(hdc, "web", "打开网页", primary=True)
            self._draw_action_button(
                hdc,
                "auto_update",
                self._auto_update_button_text(),
            )
            self._draw_action_button(hdc, "log", "后台命令行")
            self._draw_action_button(hdc, "exit", "退出", primary=True)
            self._draw_text(
                hdc,
                "拖动顶部区域可移动窗口",
                (32, 328, 280, 14),
                COLOR_DIM,
                10,
                flags=DT_LEFT | DT_VCENTER | DT_SINGLELINE | DT_NOPREFIX,
            )
        finally:
            if buffered and memory_dc and memory_bitmap and old_bitmap:
                left = int(paint.rcPaint.left)
                top = int(paint.rcPaint.top)
                width = max(0, int(paint.rcPaint.right) - left)
                height = max(0, int(paint.rcPaint.bottom) - top)
                if width and height:
                    api.gdi32.BitBlt(
                        screen_hdc,
                        left,
                        top,
                        width,
                        height,
                        memory_dc,
                        left,
                        top,
                        SRCCOPY,
                    )
                api.gdi32.SelectObject(memory_dc, old_bitmap)
            if memory_bitmap:
                api.gdi32.DeleteObject(memory_bitmap)
            if memory_dc:
                api.gdi32.DeleteDC(memory_dc)
            api.user32.EndPaint(self.hwnd, ctypes.byref(paint))

    def _status_target_color(self) -> tuple[int, int, int]:
        if self._level == "error":
            return COLOR_ERROR
        if self._busy:
            return COLOR_STARTING
        if self._service_running:
            return COLOR_SUCCESS
        if self._service_state_known:
            return COLOR_ERROR
        if self._level == "success":
            return COLOR_SUCCESS
        if self._level == "warning":
            return COLOR_WARNING
        return COLOR_IDLE

    def _indicator_should_pulse(self) -> bool:
        return self._busy or self._level == "error"

    def _sync_indicator_animation(self) -> None:
        target = self._status_target_color()
        if target != self._indicator_target_color:
            self._indicator_start_color = self._indicator_display_color
            self._indicator_target_color = target
            self._indicator_transition_step = 0
            self._indicator_phase = 0
        should_run = (
            self._indicator_transition_step < STATUS_TRANSITION_STEPS
            or self._indicator_should_pulse()
        )
        if should_run and not self._indicator_timer_active and self.hwnd:
            timer = _api().user32.SetTimer(
                self.hwnd,
                STATUS_ANIMATION_TIMER_ID,
                STATUS_ANIMATION_INTERVAL_MS,
                None,
            )
            self._indicator_timer_active = bool(timer)
            if not timer:
                self._indicator_display_color = target
                self._indicator_transition_step = STATUS_TRANSITION_STEPS
        elif not should_run:
            self._stop_indicator_timer()

    def _stop_indicator_timer(self) -> None:
        if self._indicator_timer_active and self.hwnd:
            _api().user32.KillTimer(
                self.hwnd,
                STATUS_ANIMATION_TIMER_ID,
            )
        self._indicator_timer_active = False

    def _advance_indicator_animation(self) -> None:
        if self._closing or not self.hwnd:
            self._stop_indicator_timer()
            return
        if self._indicator_transition_step < STATUS_TRANSITION_STEPS:
            self._indicator_transition_step += 1
            progress = (
                self._indicator_transition_step / STATUS_TRANSITION_STEPS
            )
            # Smoothstep avoids a sharp start or stop when state changes.
            eased = progress * progress * (3.0 - 2.0 * progress)
            self._indicator_display_color = _blend_rgb(
                self._indicator_start_color,
                self._indicator_target_color,
                eased,
            )
        else:
            self._indicator_display_color = self._indicator_target_color
        self._indicator_phase = (self._indicator_phase + 1) % 24
        self._invalidate_area((52, 106, 30, 30))
        if (
            self._indicator_transition_step >= STATUS_TRANSITION_STEPS
            and not self._indicator_should_pulse()
        ):
            self._stop_indicator_timer()

    def _draw_status_indicator(
        self,
        hdc: wintypes.HDC,
        rect: tuple[int, int, int, int],
    ) -> None:
        color = self._indicator_display_color
        if self._indicator_should_pulse():
            phase = self._indicator_phase
            pulse = phase / 12.0 if phase <= 12 else (24 - phase) / 12.0
            color = _blend_rgb(
                color,
                COLOR_TEXT,
                0.03 + (0.10 * pulse),
            )
        edge = _blend_rgb(color, COLOR_CARD, 0.18)
        self._draw_round_rect(hdc, rect, edge, edge, 10)
        x, y, width, height = rect
        self._draw_round_rect(
            hdc,
            (x + 1, y + 1, width - 2, height - 2),
            color,
            color,
            8,
        )

    def _draw_window_buttons(self, hdc: wintypes.HDC) -> None:
        for name, glyph in (("minimize", "—"), ("close", "×")):
            hovered = self._hover == name
            fill = (
                COLOR_DANGER_HOVER
                if hovered and name == "close"
                else COLOR_CARD_ALT
                if hovered
                else COLOR_BG
            )
            self._draw_round_rect(
                hdc,
                self._base_hits[name],
                fill,
                COLOR_WINDOW_BORDER,
                12,
            )
            self._draw_text(
                hdc,
                glyph,
                self._base_hits[name],
                COLOR_TEXT if hovered else COLOR_MUTED,
                15 if name == "close" else 12,
                FW_NORMAL,
                DT_CENTER | DT_VCENTER | DT_SINGLELINE | DT_NOPREFIX,
            )

    def _draw_toggle(self, hdc: wintypes.HDC) -> None:
        rect = self._base_hits["custom"]
        fill = COLOR_ACCENT_DARK if self._use_custom_target else COLOR_CARD_ALT
        border = COLOR_ACCENT_BORDER if self._use_custom_target else COLOR_BORDER
        self._draw_round_rect(hdc, rect, fill, border, 24)
        knob_x = rect[0] + (29 if self._use_custom_target else 3)
        knob_color = COLOR_GREEN_TEXT if self._use_custom_target else COLOR_LABEL
        self._draw_dot(hdc, (knob_x, rect[1] + 3, 18, 18), knob_color)
        self._draw_text(
            hdc,
            "使用输入地址启动",
            (153, 241, 166, 30),
            COLOR_TEXT if self._use_custom_target else COLOR_TOGGLE_TEXT,
            12,
            flags=DT_LEFT | DT_VCENTER | DT_SINGLELINE | DT_NOPREFIX,
        )

    def _draw_action_button(
        self,
        hdc: wintypes.HDC,
        name: str,
        text: str,
        *,
        primary: bool = False,
    ) -> None:
        hovered = self._hover == name and (
            not self._busy or name == "auto_update"
        )
        pressed = self._pressed == name
        if name == "auto_update":
            if self._auto_update:
                fill = COLOR_ACCENT_DARK_HOVER if hovered else COLOR_ACCENT_DARK
                border = COLOR_ACCENT_HOVER if hovered else COLOR_ACCENT_BORDER
                text_color = COLOR_GREEN_TEXT
            else:
                fill = COLOR_DANGER_HOVER if hovered else COLOR_ERROR_DARK
                border = COLOR_ERROR if hovered else COLOR_ERROR_TEXT
                text_color = COLOR_ERROR_TEXT
        elif primary:
            fill = COLOR_ACCENT_DARK_HOVER if hovered else COLOR_ACCENT_DARK
            border = COLOR_ACCENT_HOVER if hovered else COLOR_ACCENT_BORDER
            text_color = COLOR_GREEN_TEXT
        else:
            fill = COLOR_CARD_ALT if not hovered else COLOR_BORDER
            border = COLOR_BORDER
            text_color = COLOR_TEXT
        if pressed:
            fill = tuple(max(0, value - 10) for value in fill)
        self._draw_round_rect(hdc, self._base_hits[name], fill, border, 18)
        self._draw_text(
            hdc,
            text,
            self._base_hits[name],
            (
                COLOR_MUTED
                if self._busy and name == "service"
                else text_color
            ),
            12,
            FW_NORMAL,
            DT_CENTER | DT_VCENTER | DT_SINGLELINE | DT_NOPREFIX,
        )

    def _auto_update_button_text(self) -> str:
        if self._hover == "auto_update":
            return "自动更新开" if self._auto_update else "自动更新关"
        return "自动更新"

    def _draw_input_border(
        self,
        hdc: wintypes.HDC,
        rect: tuple[int, int, int, int],
    ) -> None:
        border = COLOR_ACCENT_BORDER if self._use_custom_target else COLOR_BORDER
        if not self._use_custom_target:
            border = COLOR_INPUT_BORDER
        self._draw_round_rect(hdc, rect, COLOR_INPUT, border, 20)

    def _draw_round_rect(
        self,
        hdc: wintypes.HDC,
        rect: tuple[int, int, int, int],
        fill_color: tuple[int, int, int],
        border_color: tuple[int, int, int],
        radius: int,
        *,
        glass: bool = False,
    ) -> None:
        api = _api()
        x, y, width, height = [self._scale(value) for value in rect]
        surface = self._glass.brushes.get(fill_color) if glass and self._glass else None
        brush = surface or api.gdi32.CreateSolidBrush(_color(fill_color))
        pen = api.gdi32.CreatePen(PS_SOLID, 1, _color(border_color))
        old_brush = api.gdi32.SelectObject(hdc, brush)
        old_pen = api.gdi32.SelectObject(hdc, pen)
        api.gdi32.RoundRect(
            hdc,
            x,
            y,
            x + width,
            y + height,
            self._scale(radius),
            self._scale(radius),
        )
        api.gdi32.SelectObject(hdc, old_brush)
        api.gdi32.SelectObject(hdc, old_pen)
        if not surface:
            api.gdi32.DeleteObject(brush)
        api.gdi32.DeleteObject(pen)

    def _draw_dot(
        self,
        hdc: wintypes.HDC,
        rect: tuple[int, int, int, int],
        color: tuple[int, int, int],
    ) -> None:
        api = _api()
        x, y, width, height = [self._scale(value) for value in rect]
        brush = api.gdi32.CreateSolidBrush(_color(color))
        pen = api.gdi32.CreatePen(PS_SOLID, 1, _color(color))
        old_brush = api.gdi32.SelectObject(hdc, brush)
        old_pen = api.gdi32.SelectObject(hdc, pen)
        api.gdi32.Ellipse(hdc, x, y, x + width, y + height)
        api.gdi32.SelectObject(hdc, old_brush)
        api.gdi32.SelectObject(hdc, old_pen)
        api.gdi32.DeleteObject(brush)
        api.gdi32.DeleteObject(pen)

    def _draw_text(
        self,
        hdc: wintypes.HDC,
        text: str,
        rect: tuple[int, int, int, int],
        color: tuple[int, int, int],
        size: int,
        weight: int = FW_NORMAL,
        flags: int = DT_LEFT | DT_VCENTER | DT_SINGLELINE | DT_END_ELLIPSIS | DT_NOPREFIX,
    ) -> None:
        api = _api()
        key = (self._dpi, int(size), int(weight))
        font = self._text_fonts.get(key)
        if not font:
            font = api.gdi32.CreateFontW(
                -self._scale(size),
                0,
                0,
                0,
                weight,
                0,
                0,
                0,
                DEFAULT_CHARSET,
                0,
                0,
                CLEARTYPE_QUALITY,
                DEFAULT_PITCH,
                "Microsoft YaHei UI",
            )
            if not font:
                return
            self._text_fonts[key] = font
        old_font = api.gdi32.SelectObject(hdc, font)
        api.gdi32.SetBkMode(hdc, TRANSPARENT)
        api.gdi32.SetTextColor(hdc, _color(color))
        x, y, width, height = [self._scale(value) for value in rect]
        text_rect = wintypes.RECT(x, y, x + width, y + height)
        api.user32.DrawTextW(hdc, str(text), -1, ctypes.byref(text_rect), flags)
        api.gdi32.SelectObject(hdc, old_font)

    def _clear_text_fonts(self) -> None:
        if not self._text_fonts:
            return
        api = _api()
        for font in self._text_fonts.values():
            api.gdi32.DeleteObject(font)
        self._text_fonts.clear()

    def _mouse_move(self, x: int, y: int) -> None:
        if not self._tracking_mouse and self.hwnd is not None:
            event = TRACKMOUSEEVENT(
                ctypes.sizeof(TRACKMOUSEEVENT),
                TME_LEAVE,
                self.hwnd,
                0,
            )
            _api().user32.TrackMouseEvent(ctypes.byref(event))
            self._tracking_mouse = True
        hit = self._hit_test(x, y)
        if hit != self._hover:
            previous_hover = self._hover
            self._hover = hit
            self._invalidate_hit(previous_hover)
            self._invalidate_hit(hit)

    def _mouse_down(self, x: int, y: int) -> None:
        hit = self._hit_test(x, y)
        if hit is not None:
            self._pressed = hit
            if self.hwnd:
                _api().user32.SetCapture(self.hwnd)
            self._invalidate_hit(hit)
            return
        if y < self._scale(58) and self.hwnd is not None:
            _api().user32.ReleaseCapture()
            _api().user32.SendMessageW(
                self.hwnd,
                WM_NCLBUTTONDOWN,
                HTCAPTION,
                0,
            )

    def _mouse_up(self, x: int, y: int) -> None:
        pressed, self._pressed = self._pressed, None
        _api().user32.ReleaseCapture()
        self._invalidate_hit(pressed)
        if pressed is not None and pressed == self._hit_test(x, y):
            self._activate(pressed)

    def _initial_error(self) -> bool:
        # A settings read failure prevents bootstrap from publishing a state.
        return not self._service_state_known and not self._busy and self._level == "error"

    def _activate(self, action: str) -> None:
        if action == "minimize":
            if self.hwnd:
                _api().user32.ShowWindow(self.hwnd, SW_MINIMIZE)
            return
        if action in {"close", "exit"}:
            self._begin_close()
            return
        if action in ("service", "web", "custom", "auto_update") and self._initial_error():
            return
        if action == "custom":
            self._stop_target_save_timer()
            previous = self._use_custom_target
            self._use_custom_target = not self._use_custom_target
            self._enable_target_controls()
            self._invalidate()
            current_target = self._target_candidate()
            target = self._target_candidate(use_saved_fallback=True)
            if target is not None and current_target is None:
                self._suppress_target_notifications = True
                try:
                    self._write_text(self._host_edit, target[0])
                    self._write_text(self._port_edit, str(target[1]))
                finally:
                    self._suppress_target_notifications = False
            if target is not None and not self._notify_target_changed(
                *target,
                force=True,
            ):
                self._use_custom_target = previous
                self._enable_target_controls()
                self._invalidate()
            return
        if action == "auto_update":
            enabled = not self._auto_update
            if not self._preview and self._handler("on_auto_update_changed") is None:
                return
            if not self._call_handler("on_auto_update_changed", enabled):
                return
            self._auto_update = enabled
            self._invalidate_hit("auto_update")
            if not self._busy and not self._preview:
                # Apply after any service failure queued during the synchronous save.
                self._post("auto_update_saved", enabled)
            return
        revision = self._applied_service_revision
        if action in ("service", "web") and (self._busy or revision != self._posted_service_revision):
            return
        # Only the card requests a check without opening the browser.
        if self._uncertain and action == "service" and not self._can_stop_owned:
            if self._handler("on_recheck") is not None:
                self._invoke("on_recheck")
            return
        if action == "service":
            if not self._service_state_known and not self._can_stop_owned:
                return
            should_run = not (self._service_running or self._can_stop_owned)
            if not should_run:
                # Stopping never depends on an edit that may only be half
                # entered. Preserve any valid target, then stop immediately.
                self._stop_target_save_timer()
                self._flush_valid_target()
            else:
                target = self._validated_target()
                if target is None:
                    return
                self._stop_target_save_timer()
                if not self._notify_target_changed(*target, force=True):
                    return
            # A synchronous save may have allowed a new snapshot to arrive.
            if revision == self._posted_service_revision:
                self._invoke(
                    "on_toggle_service",
                    self._target_host if self._use_custom_target else DEFAULT_HOST,
                    self._target_port if self._use_custom_target else DEFAULT_PORT,
                    should_run,
                )
            return
        if action == "web":
            self._invoke("on_open_web")
        elif action == "log":
            self._invoke("on_open_log")

    def _validated_target(self) -> tuple[str, int, bool] | None:
        if not self._use_custom_target:
            # Disabled edit controls may still contain an unfinished value from
            # before the custom-target switch was turned off.  The service will
            # use localhost in this mode, so retain the last valid saved values
            # instead of blocking the action on disabled text.
            return self._target_host, self._target_port, False
        host = self._read_text(self._host_edit).strip()
        port = self._read_text(self._port_edit).strip()
        if not valid_host(host):
            self._post("validation", "地址无效", "请输入 IP 地址或有效的主机名", "error")
            if self._host_edit:
                _api().user32.SetFocus(self._host_edit)
            return None
        if not valid_port(port):
            self._post("validation", "端口无效", "端口范围应为 1–65535", "error")
            if self._port_edit:
                _api().user32.SetFocus(self._port_edit)
            return None
        return host, int(port), True

    def _target_candidate(
        self,
        *,
        use_saved_fallback: bool = False,
    ) -> tuple[str, int, bool] | None:
        host = self._read_text(self._host_edit).strip()
        port = self._read_text(self._port_edit).strip()
        if valid_host(host) and valid_port(port):
            return host, int(port), self._use_custom_target
        if (
            use_saved_fallback
            and valid_host(self._target_host)
            and valid_port(self._target_port)
        ):
            return (
                self._target_host,
                self._target_port,
                self._use_custom_target,
            )
        return None

    def _schedule_target_save(self) -> None:
        if self._closing or self._suppress_target_notifications or not self.hwnd:
            return
        self._stop_target_save_timer()
        timer = _api().user32.SetTimer(
            self.hwnd,
            TARGET_SAVE_TIMER_ID,
            TARGET_SAVE_DEBOUNCE_MS,
            None,
        )
        self._target_save_timer_active = bool(timer)
        if not timer:
            self._flush_valid_target()

    def _stop_target_save_timer(self) -> None:
        if self._target_save_timer_active and self.hwnd:
            _api().user32.KillTimer(self.hwnd, TARGET_SAVE_TIMER_ID)
        self._target_save_timer_active = False

    def _flush_valid_target(self, *, force: bool = False) -> bool:
        target = self._target_candidate()
        if target is None:
            return False
        return self._notify_target_changed(*target, force=force)

    def _notify_target_changed(
        self,
        host: str,
        port: int,
        custom: bool,
        *,
        force: bool = False,
    ) -> bool:
        target = (host.strip(), int(port), bool(custom))
        if not valid_host(target[0]) or not valid_port(target[1]):
            return False
        if force or target != self._last_notified_target:
            if not self._call_handler("on_target_changed", *target):
                return False
            self._target_host, self._target_port, self._use_custom_target = target
            self._last_notified_target = target
        self._clear_validation()
        return True

    def _clear_validation(self) -> None:
        if self._before_validation is not None and not self._closing:
            self._status, self._detail, self._level = self._before_validation
            self._before_validation = None
            self._sync_indicator_animation()
            self._invalidate()

    def _handler(self, name: str) -> Callable[..., Any] | None:
        if self._preview:
            return None
        aliases = {
            "on_recheck": ("on_recheck",),
            "on_toggle_service": ("on_toggle_service", "toggle_service", "toggle"),
            "on_auto_update_changed": (
                "on_auto_update_changed",
                "auto_update_changed",
                "set_auto_update",
            ),
            "on_target_changed": (
                "on_target_changed",
                "target_changed",
                "save_target",
            ),
            "on_open_web": ("on_open_web", "open_web"),
            "on_open_log": ("on_open_log", "open_log", "open_backend"),
            "on_exit": ("on_exit", "exit", "close"),
        }[name]
        for alias in aliases:
            callback = self._callbacks.get(alias)
            if callable(callback):
                return callback
            if isinstance(self._handlers, Mapping):
                callback = self._handlers.get(alias)
            else:
                callback = getattr(self._handlers, alias, None)
            if callable(callback):
                return callback
        return None

    def _invoke(self, name: str, *arguments: Any) -> None:
        if self._preview:
            return
        revision = self._applied_service_revision
        now = time.monotonic()
        # Allow an intentional reverse action once the preceding one completes.
        direction = arguments[2] if name == "on_toggle_service" else None
        previous, sent_at = self._last_dispatch.get(name, (None, -1))
        if name in self._inflight or (direction == previous and now - sent_at < .4):
            return
        self._last_dispatch[name] = direction, now
        self._inflight.add(name)
        self._sync_busy()

        def invoke() -> None:
            try:
                with self._state_lock:
                    if self._closing or (name in _SERVICE_CALLBACKS and
                                         revision != self._posted_service_revision):
                        return
                self._call_handler(name, *arguments)
            finally:
                self._post("done", name)

        threading.Thread(
            target=invoke,
            name=f"piweb-ui-{name.removeprefix('on_')}",
            daemon=True,
        ).start()

    def _call_handler(self, name: str, *arguments: Any) -> bool:
        callback = self._handler(name)
        if callback is None:
            return True
        try:
            callback(*arguments)
            return True
        except Exception as exc:
            self.set_status("操作失败", str(exc), "error")
            return False

    def _begin_close(self) -> None:
        if self._closing:
            return
        self._closing = True
        # Stop automatic browser launch before a potentially slow disk write.
        if not self._exit_called:
            self._exit_called = True
            self._call_handler("on_exit")
        try:
            self._stop_target_save_timer()
            self._flush_valid_target(force=True)
        finally:
            self._destroy_native_window()

    def _destroy_native_window(self) -> None:
        if self.hwnd:
            _api().user32.DestroyWindow(self.hwnd)

    def _post(self, action: str, *values: Any) -> None:
        with self._state_lock:
            hwnd = self.hwnd
            if self._closing or not hwnd:
                return
            if action == "service" or (
                action == "workbench" and not _SERVICE_FIELDS.isdisjoint(values[0])
            ):
                self._posted_service_revision += 1
            notify = not self._pending
            # Only the newest backend line fits in the original status area.
            if action == "detail" and self._pending and self._pending[-1][0] == action:
                self._pending.pop()
            self._pending.append((action, values))
        if threading.get_ident() == self._ui_thread_id:
            self._drain_pending()
        elif notify:
            _api().user32.PostMessageW(hwnd, WM_APP_DISPATCH, 0, 0)

    def _drain_pending(self) -> None:
        with self._state_lock:
            batch, self._pending = self._pending, deque()
            revision = self._posted_service_revision
        if revision != self._applied_service_revision:
            self._applied_service_revision = revision
            # The same card can now have a different action on mouse-up.
            if self._pressed in ("service", "web"):
                self._pressed = None
        for action, values in batch:
            # A legacy service(False) hint is valid only for its immediately
            # following workbench delta, even across separate message drains.
            if action != "workbench" and not self._uncertain:
                self._pending_url = ""
            if action in ("status", "validation"):
                self._update_notice = False
                # Only a local input error can be dismissed by a valid edit.
                # New controller statuses, including save failures, supersede it.
                if action == "status":
                    self._before_validation = None
                elif self._before_validation is None:
                    self._before_validation = self._status, self._detail, self._level
                self._status, self._detail, self._level = values
            elif action == "auto_update_saved":
                if (
                    self._service_running and not self._uncertain
                    and not self._controller_busy and self._level != "error"
                ):
                    self._status = "自动更新已开启" if values[0] else "自动更新已关闭"
                    self._detail = "将在下次启动时生效"
                    self._level = "success" if values[0] else "warning"
                    self._update_notice = True
            elif action == "detail" and self._service_running and (
                self._update_notice or self._level not in ("warning", "error")
            ):
                self._detail = values[0]
            elif action == "service":
                self._service_running = bool(values[0])
                self._service_state_known = True
                self._can_stop_owned = False
                if self._service_running:
                    self._pending_url = ""
                else:
                    # Older controllers clear the active URL just before
                    # sending the uncertain flag. Keep only a display hint.
                    self._pending_url = self._active_url or self._pending_url
                    self._active_url, self._shared = "", False
                if values[1] is not None:
                    self._detail = str(values[1])
            elif action == "busy":
                self._controller_busy = bool(values[0])
                if values[1] is not None:
                    self._detail = str(values[1])
            elif action == "workbench":
                delta = values[0]
                self._controller_busy = bool(delta.get("busy", self._controller_busy))
                self._active_url = delta.get("active_url", self._active_url)
                self._shared = bool(delta.get("shared", self._shared))
                if delta.get("uncertain") and not self._uncertain:
                    # A failed probe opened nothing. Allow an immediate explicit retry.
                    self._last_dispatch.pop("on_open_web", None)
                self._uncertain = bool(delta.get("uncertain", self._uncertain))
                self._pending_url = delta.get("pending_url", self._pending_url) if self._uncertain else ""
                self._can_stop_owned = (self._uncertain and not self._shared and
                                        bool(delta.get("can_stop_owned", self._can_stop_owned)))
            elif action == "done":
                self._inflight.discard(values[0])
            elif action == "target":
                self._clear_validation()
                self._target_host = str(values[0])
                self._target_port = int(values[1])
                self._use_custom_target = bool(values[2])
                self._last_notified_target = (
                    self._target_host,
                    self._target_port,
                    self._use_custom_target,
                )
                self._stop_target_save_timer()
                self._suppress_target_notifications = True
                try:
                    self._write_text(self._host_edit, self._target_host)
                    self._write_text(self._port_edit, str(self._target_port))
                finally:
                    self._suppress_target_notifications = False
                self._enable_target_controls()
            elif action == "auto_update":
                self._auto_update = bool(values[0])
            elif action == "minimize" and self.hwnd:
                _api().user32.ShowWindow(self.hwnd, SW_MINIMIZE)
        if batch:
            self._sync_busy()
            self._sync_indicator_animation()
            self._invalidate()

    def _sync_busy(self) -> None:
        busy = self._controller_busy or not self._inflight.isdisjoint(_SERVICE_CALLBACKS)
        if self._busy != busy:
            self._busy = busy
            self._enable_target_controls()
            self._invalidate_hit("service")

    def _enable_target_controls(self) -> None:
        enabled = self._use_custom_target and not self._busy
        for control in (self._host_edit, self._port_edit):
            if control:
                _api().user32.EnableWindow(control, enabled)

    def _read_text(self, control: wintypes.HWND | None) -> str:
        if not control:
            return ""
        api = _api()
        length = api.user32.GetWindowTextLengthW(control)
        buffer = ctypes.create_unicode_buffer(length + 1)
        api.user32.GetWindowTextW(control, buffer, len(buffer))
        return buffer.value

    def _write_text(self, control: wintypes.HWND | None, value: str) -> None:
        if control:
            _api().user32.SetWindowTextW(control, value)

    def _effective_host(self) -> str:
        if not self._use_custom_target:
            return DEFAULT_HOST
        candidate = self._read_text(self._host_edit).strip()
        return candidate if valid_host(candidate) else self._target_host

    def _access_url(self) -> str:
        if self._service_running and self._active_url:
            return self._active_url.rstrip("/") + "/"
        if self._uncertain and self._pending_url:
            return self._pending_url.rstrip("/") + "/"
        return _display_url(self._effective_host(), self._effective_port())

    def _card_address(self) -> str:
        if self._service_running or self._uncertain:
            return self._access_url().split("://", 1)[-1].rstrip("/")
        return f"{self._effective_host()}:{self._effective_port()}"

    def _effective_port(self) -> int:
        if not self._use_custom_target:
            return DEFAULT_PORT
        candidate = self._read_text(self._port_edit).strip()
        return int(candidate) if valid_port(candidate) else self._target_port

    def _hit_test(self, x: int, y: int) -> str | None:
        for name, rect in self._base_hits.items():
            left, top, width, height = [self._scale(value) for value in rect]
            if left <= x < left + width and top <= y < top + height:
                return name
        return None

    def _scale(self, value: int) -> int:
        return max(1, round(value * UI_SCALE * self._dpi / 96))

    def _invalidate(self) -> None:
        if self.hwnd:
            _api().user32.InvalidateRect(self.hwnd, None, False)

    def _invalidate_hit(self, name: str | None) -> None:
        if not name or name == "custom":
            return
        rect = self._base_hits.get(name)
        if rect is None:
            return
        x, y, width, height = rect
        self._invalidate_area((x - 2, y - 2, width + 4, height + 4))

    def _invalidate_target_display(self) -> None:
        for rect in (
            (300, 22, 162, 38),
            (30, 76, 500, 96),
            (296, 239, 214, 34),
        ):
            self._invalidate_area(rect)

    def _invalidate_area(
        self,
        rect: tuple[int, int, int, int],
    ) -> None:
        if not self.hwnd:
            return
        x, y, width, height = [self._scale(value) for value in rect]
        native_rect = wintypes.RECT(x, y, x + width, y + height)
        _api().user32.InvalidateRect(
            self.hwnd,
            ctypes.byref(native_rect),
            False,
        )

    def _apply_rounding(self) -> None:
        if not self.hwnd:
            return
        client = wintypes.RECT()
        api = _api()
        api.user32.GetClientRect(self.hwnd, ctypes.byref(client))
        region = api.gdi32.CreateRoundRectRgn(
            0,
            0,
            client.right + 1,
            client.bottom + 1,
            self._scale(20),
            self._scale(20),
        )
        # SetWindowRgn takes ownership of the region on success.
        if not api.user32.SetWindowRgn(self.hwnd, region, True):
            api.gdi32.DeleteObject(region)

    def _apply_dwm_style(self) -> None:
        if not self.hwnd or _api().dwmapi is None:
            return
        dwmapi = _api().dwmapi
        try:
            dark = ctypes.c_int(1)
            corner = ctypes.c_int(2)  # DWMWCP_ROUND
            dwmapi.DwmSetWindowAttribute(
                self.hwnd,
                20,  # DWMWA_USE_IMMERSIVE_DARK_MODE
                ctypes.byref(dark),
                ctypes.sizeof(dark),
            )
            dwmapi.DwmSetWindowAttribute(
                self.hwnd,
                33,  # DWMWA_WINDOW_CORNER_PREFERENCE
                ctypes.byref(corner),
                ctypes.sizeof(corner),
            )
        except (AttributeError, OSError):
            pass

    def _handle_dpi_change(self, wparam: int, lparam: int) -> None:
        if self._glass:
            self._glass.close()
            self._glass = None
        self._dpi = int(wparam & 0xFFFF) or 96
        suggested = ctypes.cast(lparam, ctypes.POINTER(wintypes.RECT)).contents
        if self.hwnd:
            _api().user32.SetWindowPos(
                self.hwnd,
                None,
                suggested.left,
                suggested.top,
                suggested.right - suggested.left,
                suggested.bottom - suggested.top,
                SWP_NOZORDER | SWP_NOACTIVATE,
            )
        self._recreate_control_resources()
        self._layout_controls()
        self._apply_rounding()
        self._invalidate()

    def _cleanup(self) -> None:
        if self._glass:
            self._glass.close()
            self._glass = None
        self._stop_indicator_timer()
        self._stop_target_save_timer()
        hwnd, self.hwnd = self.hwnd, None
        if hwnd:
            _WINDOWS.pop(_handle_value(hwnd), None)
        api = _api()
        self._clear_text_fonts()
        if self._edit_font:
            api.gdi32.DeleteObject(self._edit_font)
            self._edit_font = None
        if self._edit_brush:
            api.gdi32.DeleteObject(self._edit_brush)
            self._edit_brush = None

    def _record_ui_error(self, error: Exception) -> None:
        self._last_ui_error = f"{type(error).__name__}: {error}"


# Familiar shorter alias for callers that do not care about the visual theme.
PiWebWindow = ModernPiWebWindow
UiHandlers = WindowHandlers


def _enable_dpi_awareness() -> None:
    if os.name != "nt":
        return
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    try:
        # DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 == (HANDLE)-4
        user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
    except (AttributeError, OSError):
        try:
            user32.SetProcessDPIAware()
        except (AttributeError, OSError):
            pass


def _system_dpi() -> int:
    api = _api()
    try:
        api.user32.GetDpiForSystem.restype = wintypes.UINT
        return int(api.user32.GetDpiForSystem() or 96)
    except AttributeError:
        return 96


def _color(rgb: tuple[int, int, int]) -> int:
    red, green, blue = rgb
    return red | (green << 8) | (blue << 16)


def _blend_rgb(
    start: tuple[int, int, int],
    end: tuple[int, int, int],
    ratio: float,
) -> tuple[int, int, int]:
    amount = min(1.0, max(0.0, float(ratio)))
    return tuple(
        round(source + ((target - source) * amount))
        for source, target in zip(start, end, strict=True)
    )


def _signed_word(value: int) -> int:
    return ctypes.c_short(value & 0xFFFF).value


__all__ = [
    "ModernPiWebWindow",
    "PiWebWindow",
    "UiHandlers",
    "WindowHandlers",
]
