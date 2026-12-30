"""Glass regression tests require neither an HWND nor a desktop capture."""
import struct
import unittest
from unittest.mock import Mock

from piweb_launcher import ui
from piweb_launcher.ui_glass import Glass


class CompactWindowTests(unittest.TestCase):
    def test_original_geometry_and_hits_at_each_scale(self):
        w = ui.ModernPiWebWindow.__new__(ui.ModernPiWebWindow)
        self.assertEqual(w._base_hits, {
            "minimize": (472, 14, 24, 25), "close": (506, 14, 24, 25),
            "service": (32, 78, 496, 92), "custom": (92, 244, 52, 24),
            "web": (32, 284, 98, 41), "auto_update": (146, 284, 104, 41),
            "log": (266, 284, 132, 41), "exit": (414, 284, 92, 41),
        })
        for dpi, size in ((96, (521, 335)), (120, (651, 418)), (144, (781, 502))):
            w._dpi = dpi
            self.assertEqual((w._scale(ui.WINDOW_WIDTH), w._scale(ui.WINDOW_HEIGHT)), size)
            for name, rect in w._base_hits.items():
                x, y, width, height = map(w._scale, rect)
                self.assertEqual(w._hit_test(x, y), name)
                self.assertEqual(w._hit_test(x+width-1, y+height-1), name)
                self.assertNotEqual(w._hit_test(x+width, y+height), name)

    def test_frost_is_static_and_protects_dim_labels(self):
        gdi = Mock()
        glass = Glass(gdi, 521, 335, (ui.COLOR_BG, ui.COLOR_FRAME, ui.COLOR_CARD))
        self.addCleanup(glass.close)
        layers = [call.args[0] for call in gdi.CreateDIBPatternBrushPt.call_args_list]
        self.assertEqual(len(set(layers)), 3)
        for dib in layers:
            self.assertEqual(struct.unpack_from("<IiiHH", dib), (40, 521, -335, 1, 32))
            self.assertEqual(len(dib), 40 + 521*335*4)
        self.assertGreater(max(layers[0][41::4])-min(layers[0][41::4]), 30)
        for plane, x1, x2, y, original in (
            (1, 32, 144, 335, ui.COLOR_FRAME),
            (1, 373, 500, 256, ui.COLOR_FRAME),
            (2, 92, 268, 155, ui.COLOR_CARD),
        ):
            # Compare the background under the three low-contrast captions
            # against their solid 2.1.1 fills, independent of font rasterization.
            start = 40 + 4*(round(y*.93)*521 + round(x1*.93))
            row = layers[plane][start:start+4*round((x2-x1)*.93)]
            brightness = sum(.072*b + .715*g + .213*r
                             for b, g, r, _ in struct.iter_unpack("BBBB", row))
            self.assertLessEqual(brightness / (len(row)//4), original[0])
        again = Glass(gdi, 521, 335, (ui.COLOR_BG, ui.COLOR_FRAME, ui.COLOR_CARD))
        self.addCleanup(again.close)
        self.assertEqual(layers, [call.args[0] for call in gdi.CreateDIBPatternBrushPt.call_args_list[3:]])

    def test_partial_allocation_falls_back_to_solid_and_releases_brush_once(self):
        gdi = Mock()
        gdi.CreateDIBPatternBrushPt.side_effect = [101, None]
        glass = Glass(gdi, 140, 90, (ui.COLOR_BG, ui.COLOR_FRAME, ui.COLOR_CARD))
        self.assertFalse(glass.brushes)
        glass.close()
        gdi.DeleteObject.assert_called_once_with(101)
