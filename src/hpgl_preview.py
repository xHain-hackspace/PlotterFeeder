#!/usr/bin/env python3
"""Render simple HPGL (PU/PD/PA with absolute coordinates) to a PNG.

Pen-down strokes are drawn black, pen-up travel thin grey, the final pen
position (the player) as a red dot. Needs Pillow.

usage: hpgl_preview.py input.hpgl output.png
"""
import re
import sys

from PIL import Image, ImageDraw

W, H = 10870, 7600  # plot area in plotter units (HP 7550A, A4)
SCALE = 0.1


def main():
    src, dst = sys.argv[1], sys.argv[2]
    data = open(src).read()
    img = Image.new("RGB", (int(W * SCALE), int(H * SCALE)), "white")
    draw = ImageDraw.Draw(img)

    def px(x, y):
        return (x * SCALE, (H - y) * SCALE)

    pos, down = (0, 0), False
    for cmd in data.split(";"):
        cmd = cmd.strip()
        m = re.match(r"(PU|PD|PA)(.*)", cmd)
        if not m:
            continue
        op, args = m.groups()
        if op == "PU":
            down = False
        elif op == "PD":
            down = True
        nums = [float(n) for n in re.findall(r"-?\d+(?:\.\d+)?", args)]
        for x, y in zip(nums[0::2], nums[1::2]):
            if down:
                draw.line([px(*pos), px(x, y)], fill="black", width=2)
            else:
                draw.line([px(*pos), px(x, y)], fill=(225, 225, 225), width=1)
            pos = (x, y)
    x, y = px(*pos)
    draw.ellipse([x - 6, y - 6, x + 6, y + 6], fill="red")
    img.save(dst)


if __name__ == "__main__":
    main()
