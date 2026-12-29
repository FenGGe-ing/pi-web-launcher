"""Native edit islands and bounded, independently scrollable output streams."""
from __future__ import annotations

import ctypes as ct
from collections import deque
from ctypes import wintypes as wt
from dataclasses import dataclass, field

from . import ui_native as win
from .ui_graphics import bgr

EM_GETSEL, EM_SETSEL = 0xB0, 0xB1
EM_LINESCROLL, EM_GETFIRSTVISIBLELINE = 0xB6, 0xCE
EM_SETLIMITTEXT, EM_REPLACESEL = 0xC5, 0xC2
EM_SETMARGINS = 0xD3
WM_SETREDRAW = 11
CHANNELS = ("launcher", "backend")
MAX_ROWS = 1200
MAX_CHARS = 120_000


@dataclass
class Stream:
    rows: deque = field(default_factory=deque)
    length: int = 0
    unread: int = 0
    following: bool = True
    clipped: bool = False
    revision: int = 0
    dropped_chars: int = 0

    def extend(self, value, visible=False):
        for row in value.replace("\0", "").splitlines():
            if not row:
                continue
            if len(row) > 8192:
                row = "…" + row[-8191:]
                self.clipped = True
            self.rows.append(row)
            self.length += len(row)+2
            self.revision += 1
            if not (visible and self.following):
                self.unread += 1
            while self.length > MAX_CHARS or len(self.rows) > MAX_ROWS:
                old = self.rows.popleft()
                self.length -= len(old)+2
                # Native EDIT offsets are measured in UTF-16 code units.
                self.dropped_chars += len(old.encode("utf-16-le", "replace"))//2+2
                self.clipped = True
            self.unread = min(self.unread, len(self.rows))

    @property
    def text(self):
        return "\r\n".join(self.rows)

    def scrolled(self, distance):
        if distance > 40:
            self.following = False
        elif distance < 24:
            self.following = True
            self.unread = 0


class ScrollInfo(ct.Structure):
    _fields_ = [(key, ct.c_int) for key in
                ("size", "mask", "minimum", "maximum", "page", "position", "track")]


class Editors:
    """Native text and selection stay alive when another page covers them."""
    def __init__(self, parent):
        self.u = win._api().user32
        self.parent = parent
        self.handles = {}
        self.visible = {}
        self.shown = {}
        self.brush = self.palette = self.scale = None
        self.changing = False
        for index, name in enumerate(("host", "port", "detail", *CHANNELS)):
            style = win.WS_CHILD | win.WS_TABSTOP
            if index < 2:
                style |= win.ES_AUTOHSCROLL
            else:
                style |= 0x00200000 | 0x0004 | 0x0040 | 0x0800  # vertical, multiline, read-only
            control = self.u.CreateWindowExW(
                0, "EDIT", "", style, 0, 0, 0, 0, parent, wt.HMENU(1001+index),
                win._api().kernel32.GetModuleHandleW(None), None)
            if not control:
                raise ct.WinError()
            self.handles[name] = control
            self.u.SendMessageW(control, EM_SETLIMITTEXT, (1024 if index < 2 else 0x100000), 0)

    def configure(self, buffer, palette, scale):
        changing_theme = self.palette != palette
        if changing_theme:
            g = win._api().gdi32
            brush = g.CreateSolidBrush(bgr(palette.field))
            if self.brush:
                g.DeleteObject(self.brush)
            self.brush = brush
            self.palette = palette
        if self.scale != scale:
            self.scale = scale
            for key, handle in self.handles.items():
                # A single CJK-capable face avoids the compressed bitmap
                # fallback Windows uses for Chinese in a Consolas EDIT.
                size = 15 if key in CHANNELS else 14
                font = buffer.font("Microsoft YaHei UI", round(size*scale))
                self.u.SendMessageW(handle, win.WM_SETFONT, font, 0)
                self.u.SendMessageW(handle, EM_SETMARGINS, 3, 0)
        if changing_theme:
            for key in ("detail", *CHANNELS):
                win._api().themes.SetWindowTheme(
                    self.handles[key], "DarkMode_Explorer" if palette.dark else "Explorer", None)
            for name in self.visible:
                self.u.InvalidateRect(self.handles[name], None, True)

    def color(self, dc):
        g = win._api().gdi32
        g.SetBkColor(dc, bgr(self.palette.field))
        g.SetTextColor(dc, bgr(self.palette.text))
        return win._handle_value(self.brush)

    def position(self, layout, streams):
        locations = {}
        s = layout.s
        for name, box in layout.controls.items():
            key = s.log if name == "stream" else name
            if name != "detail":
                top, low = layout.viewport.y, layout.viewport.y+layout.viewport.h
                if box.y+box.h <= top or box.y >= low:
                    continue
                # WM_PAINT clipping on the parent does not clip child HWNDs.
                # Use a local region so a partly scrolled row is still legible.
                trim = max(0, top-box.y), max(0, box.y+box.h-low)
            else:
                trim = (0, 0)
            locations[key] = (*box.pixels(self.scale), *(round(v*self.scale) for v in trim))
        for name in self.visible.keys()-locations.keys():
            self.u.ShowWindow(self.handles[name], 0)
        for name, pos in locations.items():
            if pos == self.visible.get(name):
                continue
            x, y, r, b, top, bottom = pos
            control = self.handles[name]
            self.u.SetWindowPos(control, None, x, y, r-x, b-y,
                                win.SWP_NOACTIVATE | win.SWP_NOZORDER)
            region = None
            if top or bottom:
                region = win._api().gdi32.CreateRectRgn(0, top, r-x, b-y-bottom)
            if not self.u.SetWindowRgn(control, region, False) and region:
                win._api().gdi32.DeleteObject(region)
            self.u.ShowWindow(control, 8)  # SW_SHOWNA
            self.u.InvalidateRect(control, None, True)
            if name in streams and streams[name].following:
                self.bottom(name)
        self.visible = locations
        if s.log in locations:
            self.render(s.log, streams[s.log])
        for name in locations.keys() & {"detail", *CHANNELS}:
            handle = self.handles[name]
            count = self.u.SendMessageW(handle, 0xBA, 0, 0)  # EM_GETLINECOUNT
            # Hide the disabled system scrollbar on short logs and details.
            height = locations[name][3] - locations[name][1]
            self.u.ShowScrollBar(handle, 1, count * round(21*self.scale) > height)

    def render(self, key, stream):
        old_rev, old_drop = self.shown.get(key, (0, 0))
        if stream.revision == old_rev:
            return
        control = self.handles[key]
        send = self.u.SendMessageW
        first = send(control, EM_GETFIRSTVISIBLELINE, 0, 0)
        start, end = wt.DWORD(), wt.DWORD()
        send(control, EM_GETSEL, ct.addressof(start), ct.addressof(end))
        dropped = stream.dropped_chars - old_drop
        self.changing = True
        send(control, WM_SETREDRAW, 0, 0)
        try:
            if old_rev and not dropped:
                # Batch a burst into a single edit, even on a busy backend.
                rows = list(stream.rows)[old_rev-stream.revision:]
                added = ct.create_unicode_buffer("\r\n" + "\r\n".join(rows))
                send(control, EM_SETSEL, 0x7FFFFFFF, 0x7FFFFFFF)
                send(control, EM_REPLACESEL, 0, ct.addressof(added))
            else:
                if dropped and first:
                    first = max(0, first - send(control, 0xC9, dropped, 0))  # EM_LINEFROMCHAR
                self.u.SetWindowTextW(control, stream.text)
            send(control, EM_SETSEL, max(0, start.value-dropped), max(0, end.value-dropped))
            if stream.following:
                self.bottom(key)
            else:
                send(control, EM_LINESCROLL, 0, first-send(control, EM_GETFIRSTVISIBLELINE, 0, 0))
            self.shown[key] = stream.revision, stream.dropped_chars
        finally:
            send(control, WM_SETREDRAW, 1, 0)
            self.changing = False
            self.u.InvalidateRect(control, None, True)

    def bottom(self, key):
        self.u.SendMessageW(self.handles[key], EM_LINESCROLL, 0, MAX_CHARS)

    def remaining(self, key):
        info = ScrollInfo(ct.sizeof(ScrollInfo), 7)
        if not self.u.GetScrollInfo(self.handles[key], 1, ct.byref(info)):
            return 0
        return max(0, info.maximum+1-info.page-info.position)*21

    def close(self):
        if self.brush:
            win._api().gdi32.DeleteObject(self.brush)
            self.brush = None
