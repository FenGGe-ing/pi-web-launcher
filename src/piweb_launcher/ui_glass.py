"""Static, application-local light and frost for the original GDI surfaces.

No desktop capture or compositor is involved. A window owns its pattern
brushes until its DPI changes. Text, strokes and EDITs are painted separately.
"""

from __future__ import annotations

import ctypes
import math
import random
import struct
from ctypes import wintypes


# The same lights cross all three planes. (x, y, spread x/y, skew, intensity)
# is expressed relative to the client, so moving and repainting cannot move
# reflections. The lower lights take their tint from PiWeb's green buttons.
_DAYLIGHT = (
    (.13, -.09, .255, .36, -.44, 54),
    (.32, -.05, .100, .37, -.44, 22),
    (1.02, .22, .20, .31, -.44, 33),
)
_REFLECTED = (
    (-.045, .67, .185, .205, -.40, 56),
    (.99, 1.065, .23, .145, -.40, 46),
    (.49, .39, .24, .23, -.40, 12),
)


def _ramp(gain):
    return bytes(round(i * gain / 255) for i in range(256))


_GAINS = tuple(_ramp(i) for i in range(80))


def _diffuse(width, height, lights, blur, transmission):
    """Spread each light in two separable passes, with a wider kernel at depth."""
    rows = [0] * height
    for x, y, sx, sy, shear, intensity in lights:
        rx, ry = math.hypot(sx, blur), math.hypot(sy, blur)
        peak = intensity * sx * sy / (rx * ry)
        profile = bytes(
            round(255 * math.exp(-.5 * ((i / width - 1 - x) / rx) ** 2))
            for i in range(3 * width)
        )
        for j in range(height):
            dy = j / height - y
            gain = round(peak * math.exp(-.5 * (dy / ry) ** 2) * transmission[j])
            if gain:
                start = width - round(width * shear * dy)
                # The sum of peak intensities is < 255. Each byte is an
                # independent pixel, so a packed row adds without carries.
                band = profile[start:start + width].translate(_GAINS[gain])
                rows[j] += int.from_bytes(band, "little")
    return b"".join(row.to_bytes(width, "little") for row in rows)


def _rim(width, height, left, top):
    # A shallow highlight falls off just inside the existing GDI outlines.
    size = max(3, round(height / 70))
    sheen = bytes(round(16 * math.exp(-4 * i / size)) for i in range(size))
    edge = bytearray(width)
    edge[left:left + size] = sheen
    edge[width - left - size:width - left] = sheen[::-1]
    values = bytearray(width * height)
    for i, gain in enumerate(sheen):
        start = (top + i) * width
        values[start:start + width] = bytes([gain]) * width
    return int.from_bytes(values, "little") + int.from_bytes(edge * height, "little")


def _ease(y, start, end):
    t = min(1., max(0., (y - start) / (end - start)))
    return t * t * (3 - 2 * t)


def _texture(width, height, base, depth, grain):
    blur = (.035, .085, .125)[depth]
    transmission = (1., .66, .47)[depth]
    # The lower portions of the two panes carry the original dim captions.
    # Increase absorption gradually across their full width, never per glyph.
    falloff = [1.] * height
    if depth == 2:
        falloff = [1 - .84 * _ease(j / height, .285, .42) for j in range(height)]
    if depth == 1:
        shade = bytes(round(5 * _ease(j / height, .46, .70)) for j in range(height))
        grain -= int.from_bytes(b"".join(bytes([n]) * width for n in shade), "little")
    white = _diffuse(width, height, _DAYLIGHT, blur, falloff)
    green = _diffuse(width, height, _REFLECTED, blur, falloff)
    pixels = bytearray(4 * width * height)
    for channel, daylight, reflection in ((0, .84, .28), (1, .93, .82), (2, 1., .63)):
        ambient = base[channel] - 5
        neutral = bytes(min(255, ambient + round(i * transmission * daylight)) for i in range(256))
        tint = bytes(round(i * transmission * reflection) for i in range(256))
        values = (int.from_bytes(white.translate(neutral), "little")
                  + int.from_bytes(green.translate(tint), "little") + grain)
        pixels[2 - channel::4] = values.to_bytes(width * height, "little")
    header = struct.pack("<IiiHHIIiiII", 40, width, -height, 1, 32, 0, 0, 0, 0, 0, 0)
    return header + pixels


class Glass:
    """Fall back to the window's original fills if GDI cannot allocate a brush."""

    def __init__(self, gdi, width, height, colors):
        self.brushes = {}
        self.gdi = gdi
        if width < 64 or height < 64 or width * height > 2_000_000:
            return
        try:
            create = gdi.CreateDIBPatternBrushPt
            create.argtypes = (ctypes.c_void_p, wintypes.UINT)
            create.restype = wintypes.HBRUSH
            noise = random.Random(560360).randbytes(width * height)
            grain = int.from_bytes(noise.translate(_GAINS[4]), "little")
            for depth, base in enumerate(colors):
                lighting = grain
                if depth:
                    x, y = ((18, 18), (32, 78))[depth - 1]
                    lighting += _rim(width, height, round(width*x/560), round(height*y/360))
                brush = create(_texture(width, height, base, depth, lighting), 0)
                if not brush:
                    self.close()
                    return
                self.brushes[base] = brush
        except (AttributeError, MemoryError, OSError):
            self.close()

    def close(self):
        for brush in self.brushes.values():
            self.gdi.DeleteObject(brush)
        self.brushes.clear()
