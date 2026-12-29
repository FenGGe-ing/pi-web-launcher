"""Small GDI+ shape layer over a reusable, opaque GDI back buffer.

Coordinates are logical pixels. Text is drawn directly at monitor resolution
with grayscale antialiasing. No desktop sampling, animation loop or external assets.
"""
from __future__ import annotations

import ctypes as ct
from contextlib import contextmanager
from ctypes import byref, c_float as F, c_void_p as Ptr, wintypes as wt
from functools import lru_cache
from math import exp
from typing import NamedTuple

from . import ui_native as win


class Box(NamedTuple):
    x: float
    y: float
    w: float
    h: float

    def inset(self, dx, dy=None):
        dy = dx if dy is None else dy
        return Box(self.x + dx, self.y + dy, self.w - 2 * dx, self.h - 2 * dy)

    def pixels(self, scale):
        x, y, w, h = self
        return (round(x * scale), round(y * scale),
                round((x + w) * scale), round((y + h) * scale))

    def contains(self, x, y):
        return self.x <= x < self.x + self.w and self.y <= y < self.y + self.h

    def intersects(self, other):
        return (self.x < other.x + other.w and other.x < self.x + self.w
                and self.y < other.y + other.h and other.y < self.y + self.h)


def bgr(rgb):
    return ((rgb & 255) << 16) | (rgb & 0xFF00) | (rgb >> 16)


def argb(rgb, alpha=255):
    return (alpha << 24) | rgb


class _Startup(ct.Structure):
    _fields_ = [("version", ct.c_uint), ("callback", Ptr),
                ("no_thread", ct.c_int), ("no_codecs", ct.c_int)]


@lru_cache(maxsize=1)
def _gdiplus():
    # GDI+ shares one process-lifetime token, like the registered window class.
    dll = ct.WinDLL("gdiplus")
    token = Ptr()
    if dll.GdiplusStartup(byref(token), byref(_Startup(1, None, 0, 1)), None):
        raise OSError("GDI+ initialization failed")
    dll.token = token
    return dll


# Built-in Windows 10+ Segoe MDL2 Assets glyphs, drawn as vectors at native DPI.
ICONS = {
    "service": 0xE774, "updates": 0xE895, "logs": 0xE9D5, "settings": 0xE713,
    "theme": 0xE708, "light": 0xE706, "dark": 0xE708, "check": 0xE73E,
    "web": 0xE8A7, "copy": 0xE8C8, "chevron": 0xE76C, "info": 0xE946,
    "play": 0xE768, "stop": 0xE71A, "error": 0xEA39, "refresh": 0xE72C,
    "pause": 0xE769, "bottom": 0xE74B, "close": 0xE8BB, "maximize": 0xE922,
    "restore": 0xE923, "minimize": 0xE921, "device": 0xE7F8, "link": 0xE71B,
    "package": 0xE7B8, "edit": 0xE70F, "terminal": 0xE756, "clock": 0xE823,
    "warning": 0xE7BA, "disconnect": 0xE8CD, "network": 0xE968, "next": 0xE72A,
}


@lru_cache(maxsize=2)
def _light_map(dark):
    """Low frequency lighting only. Interpolation happens in native code."""
    w, h = 46, 32
    pixels = (ct.c_uint32 * (w * h))()
    if dark:
        base, cool, warm, sky = (15, 20, 33), (11, 35, 57), (44, 23, 25), (17, 24, 43)
    else:
        base, cool, warm, sky = (238, 243, 251), (-50, -17, 6), (18, -9, -24), (-25, -10, 4)
    for i in range(w * h):
        x, y = i % w / (w - 1), i // w / (h - 1)
        a = exp(-((x - .05) ** 2 * 5 + (y - .94) ** 2 * 4))
        b = exp(-((x - .93) ** 2 * 7 + (y - .03) ** 2 * 9))
        c = exp(-((x - .08) ** 2 * 7 + (y - .05) ** 2 * 6))
        r, g, blue = (min(255, round(v + a * p + b * q + c * t))
                      for v, p, q, t in zip(base, cool, warm, sky))
        pixels[i] = 0xFF000000 | r << 16 | g << 8 | blue
    return w, h, pixels


class Buffer:
    def __init__(self):
        self.dc = self.bitmap = self.original = None
        self.size = None
        self.fonts = {}
        self.faces, self.formats = {}, {}

    def ensure(self, hdc, width, height):
        if self.size == (width, height):
            return
        self.release()
        g = win._api().gdi32
        self.dc = g.CreateCompatibleDC(hdc)
        self.bitmap = g.CreateCompatibleBitmap(hdc, width, height)
        if not self.dc or not self.bitmap:
            self.release()
            raise ct.WinError()
        self.original = g.SelectObject(self.dc, self.bitmap)
        self.size = width, height

    def font(self, face, px, weight=400):
        key = (face, px, weight)
        if key not in self.fonts:
            self.fonts[key] = win._api().gdi32.CreateFontW(
                -px, 0, 0, 0, weight, 0, 0, 0, 1, 0, 0, 4, 0, face)
        return self.fonts[key]

    def release(self):
        g = win._api().gdi32
        if self.dc:
            if self.original:
                g.SelectObject(self.dc, self.original)
            g.DeleteDC(self.dc)
        if self.bitmap:
            g.DeleteObject(self.bitmap)
        self.size = self.dc = self.bitmap = self.original = None

    def close(self):
        self.release()
        for font in self.fonts.values():
            win._api().gdi32.DeleteObject(font)
        self.fonts.clear()
        for font in self.faces.values():
            _gdiplus().GdipDeleteFont(font)
        for fmt in self.formats.values():
            _gdiplus().GdipDeleteStringFormat(fmt)
        self.faces.clear()
        self.formats.clear()

    def face(self, face, px, bold):
        key = (face, px, bold)
        if key not in self.faces:
            p, family, font = _gdiplus(), Ptr(), Ptr()
            if p.GdipCreateFontFamilyFromName(face, None, byref(family)):
                return None
            try:
                if p.GdipCreateFont(family, F(px), int(bold), 2, byref(font)):
                    return None
            finally:
                p.GdipDeleteFontFamily(family)
            self.faces[key] = font
        return self.faces[key]

    def format(self, align):
        if align not in self.formats:
            p, fmt = _gdiplus(), Ptr()
            p.GdipCreateStringFormat(0x1000, 0, byref(fmt))  # NoWrap
            p.GdipSetStringFormatAlign(fmt, align)
            p.GdipSetStringFormatLineAlign(fmt, 1)
            p.GdipSetStringFormatTrimming(fmt, 3)
            self.formats[align] = fmt
        return self.formats[align]


class Canvas:
    """One paint pass. Brushes and pens are reused within the pass."""
    def __init__(self, buffer, scale, dirty):
        self.buffer, self.scale, self.dirty = buffer, scale, dirty
        self.dc = buffer.dc
        self.g, self.u = win._api().gdi32, win._api().user32
        self.plus, self.graphics = _gdiplus(), Ptr()
        self.brushes, self.pens = {}, {}
        if self.plus.GdipCreateFromHDC(wt.HDC(self.dc), byref(self.graphics)):
            raise OSError("GDI+ surface creation failed")
        self.plus.GdipSetSmoothingMode(self.graphics, 4)
        self.plus.GdipSetTextRenderingHint(self.graphics, 3)
        self.g.SetBkMode(self.dc, win.TRANSPARENT)

    def close(self):
        for pen in self.pens.values():
            self.plus.GdipDeletePen(pen)
        for brush in self.brushes.values():
            self.plus.GdipDeleteBrush(brush)
        self.plus.GdipDeleteGraphics(self.graphics)

    @contextmanager
    def clip(self, area):
        x, y, right, bottom = area.pixels(self.scale)
        saved = self.g.SaveDC(self.dc)
        state = ct.c_uint()
        self.plus.GdipSaveGraphics(self.graphics, byref(state))
        self.g.IntersectClipRect(self.dc, x, y, right, bottom)
        self.plus.GdipSetClipRectI(self.graphics, x, y, right-x, bottom-y, 1)
        try:
            yield
        finally:
            self.plus.GdipRestoreGraphics(self.graphics, state)
            self.g.RestoreDC(self.dc, saved)

    def _brush(self, color):
        if color not in self.brushes:
            brush = Ptr()
            self.plus.GdipCreateSolidFill(color, byref(brush))
            self.brushes[color] = brush
        return self.brushes[color]

    def _pen(self, color, width):
        key = color, width
        if key not in self.pens:
            pen = Ptr()
            self.plus.GdipCreatePen1(color, F(width), 2, byref(pen))
            self.pens[key] = pen
        return self.pens[key]

    def panel(self, box, radius, fill=None, alpha=255, edge=None, opacity=255,
              *, bottom=None, border=1):
        if box.w <= 0 or box.h <= 0 or not self.dirty.intersects(box.inset(-2)):
            return
        p, gfx = self.plus, self.graphics
        x, y, right, low = box.pixels(self.scale)
        width = max(1, round(border * self.scale))
        pad = width / 2 if edge is not None else 0
        w, h = right - x - 2 * pad, low - y - 2 * pad
        x, y = x + pad, y + pad
        d = max(0, min(w, h, 2 * radius * self.scale - 2 * pad))
        path = Ptr()
        p.GdipCreatePath(0, byref(path))
        try:
            if d:
                for a, b, angle in ((x, y, 180), (x+w-d, y, 270),
                                    (x+w-d, y+h-d, 0), (x, y+h-d, 90)):
                    p.GdipAddPathArc(path, F(a), F(b), F(d), F(d), F(angle), F(90))
                p.GdipClosePathFigure(path)
            else:
                p.GdipAddPathRectangle(path, F(x), F(y), F(w), F(h))
            if fill is not None:
                if bottom is None:
                    p.GdipFillPath(gfx, self._brush(argb(fill, alpha)), path)
                else:
                    brush = Ptr()
                    p.GdipCreateLineBrush((F*2)(x, y-1), (F*2)(x, y+h+1),
                                          argb(fill, alpha), argb(bottom, alpha),
                                          3, byref(brush))
                    p.GdipFillPath(gfx, brush, path)
                    p.GdipDeleteBrush(brush)
            if edge is not None:
                p.GdipDrawPath(gfx, self._pen(argb(edge, opacity), width), path)
        finally:
            p.GdipDeletePath(path)

    def dot(self, x, y, diameter, rgb, alpha=255):
        r = diameter / 2
        self.plus.GdipFillEllipse(self.graphics, self._brush(argb(rgb, alpha)),
                                  *(F(n*self.scale) for n in (x-r, y-r, diameter, diameter)))

    def line(self, x, y, w, h, rgb, alpha=255):
        # Integer aligned one-device-pixel rules avoid fuzzy separators.
        s = self.scale
        self.plus.GdipFillRectangleI(self.graphics, self._brush(argb(rgb, alpha)),
                                     round(x*s), round(y*s), max(1, round(w*s)), max(1, round(h*s)))

    def text(self, box, value, rgb, size=13, bold=False, align=0, face=None):
        if not value or box.w < 1 or not self.dirty.intersects(box):
            return
        value = str(value).replace("\r", " ").replace("\n", " ").replace("\t", " ")
        if not face:
            face = "Segoe UI" if value.isascii() else "Microsoft YaHei UI"
        native = self.buffer.face(face, round(size*self.scale), bold)
        if native:
            x, y, right, bottom = box.pixels(self.scale)
            rect = (F*4)(x-1, y, right-x+2, bottom-y)
            self.plus.GdipDrawString(self.graphics, value, -1, native, rect,
                                     self.buffer.format(align), self._brush(argb(rgb)))
            return
        weight = (600 if face == "Segoe UI" else 700) if bold else 400
        font = self.buffer.font(face, round(size*self.scale), weight)
        old = self.g.SelectObject(self.dc, font)
        self.g.SetTextColor(self.dc, bgr(rgb))
        rect = wt.RECT(*box.pixels(self.scale))
        flags = win.DT_SINGLELINE | win.DT_VCENTER | win.DT_END_ELLIPSIS | win.DT_NOPREFIX
        self.u.DrawTextW(self.dc, value, -1, byref(rect), flags | align)
        self.g.SelectObject(self.dc, old)

    def icon(self, box, name, color, size=16):
        self.text(box, chr(ICONS[name]), color, size, False, win.DT_CENTER, "Segoe MDL2 Assets")

    def brand(self, box):
        # Trace the project's 16px mark in assets/PiWeb.ico in logical units.
        # Keep the tiny baked-in wordmark and pixel frame on the original shell
        # icon only. The title bar already supplies its own live wordmark.
        if not self.dirty.intersects(box):
            return
        self.panel(box, 10, 0xFFFFFF, 255, 0x475569, 36)
        p, path = self.plus, Ptr()
        p.GdipCreatePath(0, byref(path))
        scale = self.scale*box.w/32
        def curve(*points):
            coords = (F((box.x if not i%2 else box.y)*self.scale+v*scale)
                      for i, v in enumerate(points))
            p.GdipAddPathBezier(path, *coords)
        try:
            curve(11, 8, 12, 2, 20, 2, 21, 8)
            curve(21, 8, 28, 6, 30, 13, 26, 16)
            curve(26, 16, 30, 20, 27, 27, 21, 24)
            curve(21, 24, 20, 30, 12, 30, 11, 24)
            curve(11, 24, 5, 27, 2, 20, 6, 16)
            curve(6, 16, 2, 13, 4, 6, 11, 8)
            p.GdipClosePathFigure(path)
            p.GdipDrawPath(self.graphics, self._pen(argb(0x334155), 1.55*scale), path)
            p.GdipResetPath(path)
            curve(9.5, 14, 10, 11, 13, 12, 22.5, 12)
            p.GdipStartPathFigure(path)
            curve(14, 12, 14, 19, 14, 20, 11.5, 21.5)
            p.GdipStartPathFigure(path)
            curve(19, 12, 19, 18, 17, 22, 22, 20.5)
            p.GdipDrawPath(self.graphics, self._pen(argb(0x0F172A), 2*scale), path)
        finally:
            p.GdipDeletePath(path)

    def background(self, dark):
        width, height = self.buffer.size
        w, h, data = _light_map(dark)
        img = Ptr()
        p = self.plus
        p.GdipCreateBitmapFromScan0(w, h, 4*w, 0x26200A, data, byref(img))
        try:
            # Overscan by two samples to exclude transparent edge interpolation.
            p.GdipSetInterpolationMode(self.graphics, 3)
            dx, dy = width // w + 2, height // h + 2
            p.GdipDrawImageRectI(self.graphics, img, -dx, -dy, width+2*dx, height+2*dy)
        finally:
            p.GdipDisposeImage(img)
        grid = 0xD3E7FF if dark else 0x456C93
        for x in range(0, int(width/self.scale), 44):
            self.line(x, 0, 0, height/self.scale, grid, 7 if dark else 9)
        for y in range(0, int(height/self.scale), 44):
            self.line(0, y, width/self.scale, 0, grid, 7 if dark else 9)
