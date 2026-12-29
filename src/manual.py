"""The instruction sheet for the hex explorer game, plotted in English.

plot_manual(pen, area) draws one page with the essentials only: six lines,
each a symbol and a short sentence. `pen` is any object with send(hpgl);
`area` is the plot area (x1, y1, x2, y2) in plotter units, as the plotter
reports it with OH;.

Text uses the plotter's own characters (LB). SI sets their size for this page
only; it is not stored in the plotter.
"""
import hexplore
from hexplore import KEY_O, SWORD, iround

TITLE = "HEX EXPLORER"

# one line each, in the order a player needs them
RULES = [
    "Move the pen with the stick.",
    "A key opens the door with the same shape.",
    "The sword beats monsters. Walk into them.",
    "Fight: aim and press 4 to hit.",
    "Monsters and 5 misses cost a heart.",
    "Find the chest to win.",
]

CM = 400  # plotter units per cm


def stick(x, y, s):
    """The analogue stick: a round knob with an arrowhead in each direction."""
    out = [hexplore.polygon("o", x, y, 0.7 * s)]
    for dx, dy in ((0, 1), (0, -1), (1, 0), (-1, 0)):
        tip = (x + dx * 2.2 * s, y + dy * 2.2 * s)
        base = (x + dx * 1.1 * s, y + dy * 1.1 * s)
        px, py = -dy * 0.6 * s, dx * 0.6 * s
        out.append([(base[0] + px, base[1] + py), tip, (base[0] - px, base[1] - py)])
    return out


def cross(x, y, r):
    return [[(x - r, y - r), (x + r, y + r)], [(x - r, y + r), (x + r, y - r)]]


def symbols(x, s):
    """The drawing for each rule, around (x, 0)."""
    return [
        stick(x, 0, 0.9 * s),
        hexplore.item_strokes(KEY_O, x - 330, 0, s) + hexplore.door((x + 300, -260), (x + 300, 260), "o"),
        hexplore.item_strokes(SWORD, x - 330, 0, 1.4 * s) + hexplore.monster(x + 250, 0, 1.3 * s),
        hexplore.monster(x, 0, 1.3 * s) + cross(x - 420, 150, 30) + cross(x + 440, -60, 30) + cross(x + 330, 230, 30),
        [st for i in (-1, 0, 1) for st in hexplore.heart(x + i * 330, 0, 120)] + cross(x + 330, 0, 150),
        hexplore.chest(x, 0, 1.4 * s),
    ]


def plot_manual(pen, area):
    x1, y1, x2, y2 = area
    left, top = x1 + 400, y2 - 450

    def text(x, y, height_cm, line):
        """One line with its baseline at (x, y). LB ends at ETX, the HPGL default."""
        pen.send(f"SI{height_cm * 2 / 3:.3f},{height_cm:.3f};PU{iround(x)},{iround(y)};LB{line}\x03;")

    def draw(strokes, dy):
        for pts in strokes:
            (px, py), rest = pts[0], pts[1:]
            coords = ",".join(f"{iround(a)},{iround(b + dy)}" for a, b in rest)
            pen.send(f"PU{iround(px)},{iround(py + dy)};PD{coords};PU;")

    pen.send("SP1;")
    text(left, top - 1.0 * CM, 1.0, TITLE)
    rule_y = top - 1.45 * CM
    draw([[(left, 0), (x2 - 400, 0)]], rule_y)

    height = 0.42  # cm, text of the rules
    step = (rule_y - (y1 + 350)) / len(RULES)
    pictures = symbols(left + 700, 150)
    for n, (line, picture) in enumerate(zip(RULES, pictures)):
        y = rule_y - (n + 0.5) * step
        draw(picture, y)
        text(left + 1700, y - height * CM / 2, height, line)
    pen.send("SI;PU;")  # back to the default character size
