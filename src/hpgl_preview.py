#!/usr/bin/env python3
"""Render simple HPGL to a PNG: PU/PD/PA with absolute coordinates, LB text, SI text size.

Pen-down strokes are drawn black, pen-up travel thin grey (hide it with
--no-travel), the final pen position (the player) as a red dot. Text is drawn
with a monospace font at the plotter's character spacing, so it shows how much
room it takes, not the plotter's exact letter shapes. Needs Pillow.

usage: hpgl_preview.py input.hpgl output.png [--no-travel] [--scale 0.2]
"""
import argparse
import re

from PIL import Image, ImageDraw, ImageFont

W, H = 10870, 7600  # plot area in plotter units (HP 7550A, A4)
CM = 400  # plotter units per cm
DEFAULT_SIZE = (0.19, 0.27)  # default character width, height in cm on A4
FONTS = ["/System/Library/Fonts/Menlo.ttc", "/usr/share/fonts/truetype/dejavu/DejaVuSansMono.ttf",
         "/usr/share/fonts/TTF/DejaVuSansMono.ttf"]


def load_font(px):
    for path in FONTS:
        try:
            return ImageFont.truetype(path, max(6, int(px)))
        except OSError:
            pass
    return ImageFont.load_default()


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("src")
    ap.add_argument("dst")
    ap.add_argument("--no-travel", action="store_true", help="do not draw pen-up moves")
    ap.add_argument("--scale", type=float, default=0.1, help="pixels per plotter unit")
    args = ap.parse_args()
    scale = args.scale

    data = open(args.src).read()
    img = Image.new("RGB", (int(W * scale), int(H * scale)), "white")
    draw = ImageDraw.Draw(img)

    def px(x, y):
        return (x * scale, (H - y) * scale)

    pos, down = (0, 0), False
    char_w, char_h = DEFAULT_SIZE
    for cmd in data.split(";"):
        cmd = cmd.strip(" \n\r")
        if cmd.startswith("SI"):
            nums = [float(n) for n in re.findall(r"-?\d+(?:\.\d+)?", cmd)]
            char_w, char_h = nums[:2] if len(nums) >= 2 else DEFAULT_SIZE
            continue
        if cmd.startswith("LB"):
            text = cmd[2:].rstrip("\x03")
            font = load_font(char_h * CM * scale * 1.38)  # font size for this cap height
            pitch = char_w * 1.5 * CM
            for i, ch in enumerate(text):
                draw.text(px(pos[0] + i * pitch, pos[1] + char_h * CM), ch, fill="black", font=font)
            pos = (pos[0] + len(text) * pitch, pos[1])
            continue
        m = re.match(r"(PU|PD|PA)(.*)", cmd)
        if not m:
            continue
        op, rest = m.groups()
        if op == "PU":
            down = False
        elif op == "PD":
            down = True
        nums = [float(n) for n in re.findall(r"-?\d+(?:\.\d+)?", rest)]
        for x, y in zip(nums[0::2], nums[1::2]):
            if down:
                draw.line([px(*pos), px(x, y)], fill="black", width=max(2, int(12 * scale)))
            elif not args.no_travel:
                draw.line([px(*pos), px(x, y)], fill=(225, 225, 225), width=1)
            pos = (x, y)
    if not args.no_travel:
        x, y = px(*pos)
        draw.ellipse([x - 6, y - 6, x + 6, y + 6], fill="red")
    img.save(args.dst)


if __name__ == "__main__":
    main()
