"""Byte-for-byte checks of the cursor alpha mask using synthetic images only."""

import random
import unittest

from PIL import Image

from agent_nexus.vnc import _cursor_mask


def _rgba(width, height, samples):
    alpha = Image.new("L", (width, height))
    alpha.putdata(samples)
    image = Image.new("RGBA", (width, height), (17, 88, 251, 0))
    image.putalpha(alpha)
    return image


def _legacy_mask(image):
    """Reference: threshold and pack each pixel as the old cursor path did."""
    width, height = image.size
    stride = (width + 7) // 8
    packed = bytearray(stride * height)
    alpha = image.getchannel("A").point(lambda a: 255 if a >= 128 else 0).convert("1")
    data = alpha.load()
    for y in range(height):
        for x in range(width):
            if data[x, y]:
                packed[y * stride + x // 8] |= 0x80 >> (x % 8)
    return bytes(packed)


class CursorMaskTests(unittest.TestCase):
    def assertMask(self, image, expected=None):
        width, height = image.size
        stride = (width + 7) // 8
        packed = _cursor_mask(image)
        self.assertEqual(packed, _legacy_mask(image))
        self.assertEqual(len(packed), stride * height)
        if expected is not None:
            self.assertEqual(packed, expected)
        if width % 8:
            padding = (1 << (8 - width % 8)) - 1
            self.assertTrue(all(byte & padding == 0 for byte in packed[stride - 1 :: stride]))

    def test_threshold_bit_order_and_row_restart(self):
        self.assertMask(
            _rgba(9, 2, [
                128, 127, 255, 0, 0, 0, 0, 127, 255,
                127, 128, 0, 127, 0, 0, 0, 255, 127,
            ]),
            bytes.fromhex("a0 80 41 00"),
        )

    def test_transparent_and_opaque_rows(self):
        self.assertMask(_rgba(13, 3, [0] * 39), bytes.fromhex("00 00") * 3)
        self.assertMask(_rgba(13, 3, [255] * 39), bytes.fromhex("ff f8") * 3)

    def test_width_boundaries_match_old_packing(self):
        rng = random.Random(120)
        for width in (*range(1, 34), 63, 64, 65, 127, 128, 129, 255, 256, 257):
            for height in (1, 2, 7):
                with self.subTest(width=width, height=height):
                    samples = [rng.randrange(256) for _ in range(width * height)]
                    self.assertMask(_rgba(width, height, samples))
