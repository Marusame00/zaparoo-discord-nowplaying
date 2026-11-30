#!/usr/bin/env python3
"""
Generates the tray icons at runtime as .ico files, with no third-party imaging
library. Two states: green "on" (play glyph) and grey "off" (pause glyph).
"""

import os
import struct

SIZES = (16, 32, 48)
SUPERSAMPLE = 4

ON_COLOR = (0x3B, 0xA5, 0x5C)
OFF_COLOR = (0x74, 0x7F, 0x8D)
GLYPH_COLOR = (0xFF, 0xFF, 0xFF)


def _in_rounded_square(x, y, radius):
    if x < 0.0 or x > 1.0 or y < 0.0 or y > 1.0:
        return False
    cx = min(max(x, radius), 1.0 - radius)
    cy = min(max(y, radius), 1.0 - radius)
    dx = x - cx
    dy = y - cy
    return dx * dx + dy * dy <= radius * radius


def _in_triangle(x, y):
    ax, ay = 0.38, 0.27
    bx, by = 0.38, 0.73
    cx, cy = 0.73, 0.50
    d1 = (x - bx) * (ay - by) - (ax - bx) * (y - by)
    d2 = (x - cx) * (by - cy) - (bx - cx) * (y - cy)
    d3 = (x - ax) * (cy - ay) - (cx - ax) * (y - ay)
    has_neg = d1 < 0 or d2 < 0 or d3 < 0
    has_pos = d1 > 0 or d2 > 0 or d3 > 0
    return not (has_neg and has_pos)


def _in_pause(x, y):
    if 0.36 <= x <= 0.46 and 0.28 <= y <= 0.72:
        return True
    return 0.54 <= x <= 0.64 and 0.28 <= y <= 0.72


def _render(size, on):
    badge = ON_COLOR if on else OFF_COLOR
    glyph = _in_triangle if on else _in_pause
    radius = 0.22
    step = 1.0 / (size * SUPERSAMPLE)
    samples = SUPERSAMPLE * SUPERSAMPLE
    pixels = []

    for py in range(size):
        row = []
        for px in range(size):
            acc_a = 0.0
            acc_r = acc_g = acc_b = 0.0
            for sy in range(SUPERSAMPLE):
                for sx in range(SUPERSAMPLE):
                    x = (px * SUPERSAMPLE + sx + 0.5) * step
                    y = (py * SUPERSAMPLE + sy + 0.5) * step
                    if not _in_rounded_square(x, y, radius):
                        continue
                    if glyph(x, y):
                        r, g, b = GLYPH_COLOR
                    else:
                        r, g, b = badge
                    acc_a += 1.0
                    acc_r += r
                    acc_g += g
                    acc_b += b
            if acc_a == 0.0:
                row.append((0, 0, 0, 0))
            else:
                alpha = acc_a / samples
                row.append(
                    (
                        int(round(acc_r / acc_a)),
                        int(round(acc_g / acc_a)),
                        int(round(acc_b / acc_a)),
                        int(round(alpha * 255)),
                    )
                )
        pixels.append(row)
    return pixels


def _ico_image(pixels, size):
    header = struct.pack(
        "<IiiHHIIiiII",
        40,          # biSize
        size,        # biWidth
        size * 2,    # biHeight (XOR + AND mask)
        1,           # biPlanes
        32,          # biBitCount
        0,           # biCompression
        0,           # biSizeImage
        0, 0, 0, 0,
    )
    xor = bytearray()
    for y in range(size - 1, -1, -1):
        for x in range(size):
            r, g, b, a = pixels[y][x]
            xor += bytes((b, g, r, a))
    mask_row = ((size + 31) // 32) * 4
    and_mask = bytes(mask_row * size)
    return header + bytes(xor) + and_mask


def make_ico(on):
    images = []
    for size in SIZES:
        images.append((size, _ico_image(_render(size, on), size)))

    out = bytearray(struct.pack("<HHH", 0, 1, len(images)))
    offset = 6 + 16 * len(images)
    for size, data in images:
        out += struct.pack(
            "<BBBBHHII",
            size if size < 256 else 0,
            size if size < 256 else 0,
            0, 0, 1, 32, len(data), offset,
        )
        offset += len(data)
    for _, data in images:
        out += data
    return bytes(out)


def write_icons(directory):
    """Write on.ico and off.ico into `directory`; return their paths."""
    paths = {}
    for name, on in (("on", True), ("off", False)):
        path = os.path.join(directory, "%s.ico" % name)
        with open(path, "wb") as f:
            f.write(make_ico(on))
        paths[name] = path
    return paths


if __name__ == "__main__":
    here = os.path.dirname(os.path.abspath(__file__))
    for key, path in write_icons(here).items():
        print(key, path, os.path.getsize(path), "bytes")
