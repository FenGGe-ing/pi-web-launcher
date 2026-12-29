"""Win32 bindings. Keep HWND, result and callback types pointer-sized."""
from __future__ import annotations

import ctypes
import os
import sys
from ctypes import wintypes
from pathlib import Path
from typing import Any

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
        pointer, integer, handle = ctypes.c_void_p, ctypes.c_int, wintypes.HANDLE

        def bind(func, result, *args):
            func.restype, func.argtypes = result, args

        bind(u.GetMonitorInfoW, integer, handle, pointer)
        bind(u.MonitorFromWindow, handle, handle, integer)
        bind(u.IsZoomed, integer, handle)
        bind(u.GetKeyState, ctypes.c_short, integer)
        bind(u.GetFocus, handle)
        bind(u.GetWindowRect, integer, handle, pointer)
        bind(u.ScreenToClient, integer, handle, pointer)
        bind(u.GetScrollInfo, integer, handle, integer, pointer)
        bind(u.ShowScrollBar, integer, handle, integer, integer)
        self.themes = ctypes.WinDLL("uxtheme")
        bind(self.themes.SetWindowTheme, integer, handle, wintypes.LPCWSTR, wintypes.LPCWSTR)
        bind(u.SetCursor, handle, handle)
        bind(u.DrawIconEx, integer, handle, integer, integer, handle, integer,
             integer, integer, handle, integer)
        bind(u.DestroyIcon, integer, handle)
        bind(u.OpenClipboard, integer, handle)
        bind(u.SetClipboardData, handle, integer, handle)
        bind(k.GlobalAlloc, handle, integer, ctypes.c_size_t)
        bind(k.GlobalLock, pointer, handle)
        bind(k.GlobalUnlock, integer, handle)
        bind(k.GlobalFree, handle, handle)
        bind(g.SaveDC, integer, handle)
        bind(g.CreateRectRgn, handle, integer, integer, integer, integer)
        bind(u.GetCapture, handle)
        bind(g.RestoreDC, integer, handle, integer)
        bind(g.IntersectClipRect, integer, handle, integer, integer, integer, integer)
        bind(g.GetTextExtentPoint32W, integer, handle, wintypes.LPCWSTR, integer, pointer)
        bind(u.RedrawWindow, integer, handle, pointer, handle, integer)
        bind(u.SystemParametersInfoW, integer, integer, integer, pointer, integer)
        bind(u.IsWindowVisible, integer, handle)
        bind(u.SetFocus, handle, handle)
        bind(u.SetCapture, handle, handle)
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
        g.SelectObject.argtypes = (wintypes.HDC, wintypes.HGDIOBJ)
        g.SelectObject.restype = wintypes.HGDIOBJ
        g.DeleteObject.argtypes = (wintypes.HGDIOBJ,)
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
_WINDOWS: dict[int, Any] = {}
_PENDING_WINDOWS: dict[int, Any] = {}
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
    # The source distribution uses the same icon as the embedded EXE resource.
    if not getattr(sys, "frozen", False):
        path = Path(__file__).resolve().parents[2] / "assets" / "PiWeb.ico"
        name = ctypes.c_wchar_p(str(path))
        icons = [
            api.user32.LoadImageW(None, ctypes.cast(name, ctypes.c_void_p),
                                  IMAGE_ICON, size, size, 0x10)  # LR_LOADFROMFILE
            for size in (32, 16)
        ]
        if all(icons):
            return tuple(wintypes.HICON(icon) for icon in icons)
        for icon in icons:
            if icon:
                api.user32.DestroyIcon(icon)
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


def _signed_word(value: int) -> int:
    return ctypes.c_short(value & 0xFFFF).value




class MonitorInfo(ctypes.Structure):
    _fields_ = [("size", wintypes.DWORD), ("screen", wintypes.RECT),
                ("work", wintypes.RECT), ("flags", wintypes.DWORD)]


class MinMaxInfo(ctypes.Structure):
    _fields_ = [(key, wintypes.POINT) for key in
                ("reserved", "max_size", "max_position", "min_track", "max_track")]


def monitor(hwnd=None):
    u = _api().user32
    info = MonitorInfo(ctypes.sizeof(MonitorInfo))
    if not u.GetMonitorInfoW(u.MonitorFromWindow(hwnd, 2 if hwnd else 1), ctypes.byref(info)):
        info.screen = info.work = wintypes.RECT(0, 0, u.GetSystemMetrics(0), u.GetSystemMetrics(1))
    return info


def animations_enabled():
    enabled = wintypes.BOOL()
    u = _api().user32
    return (not u.GetSystemMetrics(0x1000) and  # SM_REMOTESESSION
            bool(u.SystemParametersInfoW(0x1042, 0, ctypes.byref(enabled), 0) and enabled.value))


def copy_text(hwnd, value):
    # Ownership moves to Windows only when SetClipboardData succeeds.
    if not value:
        return False
    api = _api()
    u, k = api.user32, api.kernel32
    data = (value + "\0").encode("utf-16-le", "replace")
    block = k.GlobalAlloc(2, len(data))
    if not block:
        return False
    try:
        address = k.GlobalLock(block)
        if not address:
            return False
        try:
            ctypes.memmove(address, data, len(data))
        finally:
            k.GlobalUnlock(block)
        if not u.OpenClipboard(hwnd):
            return False
        try:
            if not u.EmptyClipboard() or not u.SetClipboardData(13, block):
                return False
            block = None
            return True
        finally:
            u.CloseClipboard()
    finally:
        if block:
            k.GlobalFree(block)
