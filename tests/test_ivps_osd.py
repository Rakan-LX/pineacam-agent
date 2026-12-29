"""Synthetic checks of the readback probe. No camera is opened."""

import unittest

from tests import probe_ivps_osd as probe

try:
    import numpy as np
except ImportError:
    np = None


@unittest.skipIf(np is None, "NumPy is required to check OSD sample masks")
class OsdReadbackTest(unittest.TestCase):
    def test_read_tiles_and_detect_a_scaled_watermark_on_either_side(self):
        rows = {char: array for array, char in probe._LETTERS.items()}
        for text, width, x in (("2026-12-26 09:08:07", 480, 24), ("30.0 FPS", 224, 1672)):
            with self.subTest(text=text):
                tile = np.full((48, width), 24, np.uint8)
                start = (width - len(text) * 24 + 4) // 2
                for i, char in enumerate(text):
                    mask = np.array(rows[char])[:, None] & [16, 8, 4, 2, 1]
                    left = start + 24 * i
                    block = tile[10:38, left:left + 20]
                    block[np.repeat(np.repeat(mask, 4, 0), 4, 1) > 0] = 225
                self.assertEqual(probe._read(tile, len(text)), text)
                clean = np.full((360, 640), 100, np.uint8)
                self.assertFalse(probe._jpeg_matches(clean, x, width, tile))
                area = np.full((48, 1920), 100, np.uint8)
                area[:, x:x + width] = tile
                clean[8:24] = area.reshape(16, 3, 640, 3).mean(axis=(1, 3))
                self.assertTrue(probe._jpeg_matches(clean, x, width, tile))
