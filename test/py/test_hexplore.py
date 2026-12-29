"""Tests for the laptop side of the hex explorer.

Run: python3 -m unittest discover -s test/py
The demo walk is written to /tmp/hexplore_demo.hpgl; render it with
python3 src/hpgl_preview.py /tmp/hexplore_demo.hpgl demo.png
"""
import math
import os
import socket
import sys
import threading
import time
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "src"))

import hexplore  # noqa: E402
from hexplore import DOWN, LEFT, RIGHT, UP, Config, Game, Layout  # noqa: E402
from plotter_link import PlotterLink, PlotterTimeout  # noqa: E402
from hid_gamepad import KNOWN_PADS, report_fire, report_key, report_view  # noqa: E402


class RecordingPen:
    def __init__(self):
        self.cmds = []
        self.syncs = 0

    def send(self, hpgl):
        self.cmds.append(hpgl)

    def sync(self):
        self.syncs += 1

    def all(self):
        return "".join(self.cmds)


A4 = dict(xmin=0, ymin=0, xmax=10870, ymax=7600)  # OH; of the xHain 7550A
STOP = (hexplore.BLOCKED, hexplore.HURT, hexplore.LOST, hexplore.WON, hexplore.FIGHT)


def new_game(seed=1, **kw):
    pen = RecordingPen()
    g = Game(Config(seed=seed, **A4, **kw), pen, clock=lambda: 0)
    g.start()
    return g, pen


def toward(g, cell):
    """Unit vector from the player to a cell's center, and the distance."""
    cx, cy = g.cell_center(cell)
    d = math.dist(g.player, (cx, cy))
    if d == 0:
        return (0, 0), 0
    return ((cx - g.player[0]) / d, (cy - g.player[1]) / d), d


def walk_to(g, target, expect_ok=True, fight=True, aim=None):
    """Walk the player cell by cell to `target`, beating monsters on the way.
    Returns the last step result."""
    r = hexplore.IDLE
    for cell in g.maze.route(g.cell, target)[1:]:
        if fight and cell in g.monsters_alive:
            assert g.can_fight(), g.messages[-1:]
            assert g.strike(*g.cell_center(cell)) == hexplore.HIT
        for _ in range(40):
            v, d = (aim or toward)(g, cell)
            if d <= 0.6 * g.cfg.step:
                break
            r = g.step(v)
            if r in STOP:
                break
        g.step(None)
        if r in (hexplore.BLOCKED, hexplore.HURT, hexplore.LOST, hexplore.FIGHT):
            if expect_ok:
                raise AssertionError(f"{r} on the way to {cell}: {g.messages[-1:]}")
            return r
        if r == hexplore.WON:
            return r
    return r


def cell_of(g, item):
    return next(c for c, i in g.maze.items.items() if i == item)


def before_gate(g):
    """The cell on the way just before the monster that blocks it."""
    return g.maze.path[g.maze.path.index(g.maze.gate) - 1]


def play_through(g, aim=None):
    """Solve the game the intended way."""
    walk_to(g, cell_of(g, hexplore.KEY_O), fight=False, aim=aim)
    walk_to(g, cell_of(g, hexplore.SWORD), fight=False, aim=aim)  # reachable without a fight
    walk_to(g, cell_of(g, hexplore.KEY_T), aim=aim)
    return walk_to(g, g.maze.chest, aim=aim)


def all_walls(g):
    m = g.maze
    return {hexplore.edge(c, hexplore.neighbor(c, i)) for c in m.cells for i in range(6)} - m.open - set(m.doors)


class HexMath(unittest.TestCase):
    def test_pixel_hex_roundtrip(self):
        l = Layout(450, 5350, 3750)
        for q in range(-6, 7):
            for r in range(-6, 7):
                self.assertEqual(l.hex_at(*l.center((q, r))), (q, r))

    def test_neighbors_share_edges(self):
        l = Layout(450, 0, 0)
        h = (2, -1)
        for i in range(6):
            n = hexplore.neighbor(h, i)
            o = (i + 3) % 6
            a, b = l.corner(h, i), l.corner(h, (i + 1) % 6)
            c, d = l.corner(n, o), l.corner(n, (o + 1) % 6)
            for u, v in ((a, d), (b, c)):
                self.assertAlmostEqual(u[0], v[0], delta=0.5)
                self.assertAlmostEqual(u[1], v[1], delta=0.5)

    def test_iround_is_half_away_from_zero(self):
        self.assertEqual([hexplore.iround(v) for v in (0.5, 1.5, 2.5, -0.5, -2.5)], [1, 2, 3, -1, -3])


class MazeGeneration(unittest.TestCase):
    def test_perfect_maze_with_everything_in_it(self):
        g, _ = new_game(5)
        m = g.maze
        self.assertGreater(len(m.cells), 40)
        self.assertEqual(len(m.open), len(m.cells) - 1)  # spanning tree
        self.assertEqual(m.reach(set(), set()), m.cells)
        self.assertEqual(len(m.monsters), 2)
        self.assertEqual(sorted(m.items.values()), sorted([hexplore.KEY_O, hexplore.KEY_T, hexplore.SWORD]))

    def test_monsters_keep_apart_and_away_from_doors_and_start(self):
        for seed in range(30):
            m = new_game(seed)[0].maze
            door_cells = {c for e in m.doors for c in e}
            for a in m.monsters:
                self.assertNotIn(a, door_cells)
                self.assertGreaterEqual(m.dist[a], 3)
                for b in m.monsters:
                    self.assertTrue(a == b or b not in m.grid_neighbors(a))

    def test_solvable_for_many_seeds_and_page_sizes(self):
        import random
        rng = random.Random(1)
        seeds = list(range(300)) + [rng.getrandbits(32) for _ in range(300)]
        for seed in seeds:
            self.assertTrue(new_game(seed)[0].maze.solvable(), f"seed {seed}")
        for area in (dict(xmin=0, ymin=0, xmax=10700, ymax=7500), dict(xmin=0, ymin=0, xmax=16000, ymax=10800)):
            for seed in range(40):
                g = Game(Config(seed=seed, **area), RecordingPen(), clock=lambda: 0)
                self.assertTrue(g.maze.solvable(), f"seed {seed} {area}")

    def test_solver_notices_an_unsolvable_maze(self):
        m = new_game(3)[0].maze
        self.assertTrue(m.solvable())
        key_cell = next(c for c, i in m.items.items() if i == hexplore.KEY_T)
        del m.items[key_cell]  # the key for the last door is gone
        self.assertFalse(m.solvable())
        m.items[key_cell] = hexplore.KEY_T
        sword_cell = next(c for c, i in m.items.items() if i == hexplore.SWORD)
        del m.items[sword_cell]
        m.items[m.chest] = hexplore.SWORD  # the sword lies behind the monster
        self.assertFalse(m.solvable())

    def test_playable_with_the_eight_gamepad_directions(self):
        """Every passage can be walked with d-pad directions only (no free angles)."""
        def toward8(g, cell):
            v, d = toward(g, cell)
            return max(hexplore.DIR_VEC, key=lambda n: hexplore.DIR_VEC[n][0] * v[0] + hexplore.DIR_VEC[n][1] * v[1]), d

        for seed in range(100):
            g, _ = new_game(seed)
            self.assertEqual(play_through(g, toward8), hexplore.WON, f"seed {seed}")

    def test_every_seed_is_solvable_in_order(self):
        for seed in range(150):
            g, _ = new_game(seed)
            self.assertEqual(play_through(g), hexplore.WON, f"seed {seed}")
            self.assertEqual(g.hearts, 3)

    def test_same_seed_same_drawing_other_seed_differs(self):
        def drawing(seed):
            g, pen = new_game(seed)
            play_through(g)
            return pen.all()

        self.assertEqual(drawing(7), drawing(7))
        self.assertNotEqual(drawing(7), drawing(8))

    def test_fits_the_page(self):
        import re
        for seed in (3, 11):
            g, pen = new_game(seed)
            play_through(g)
            for cell in g.maze.cells - g.revealed:
                g._reveal(cell)
            drawing = re.sub(r"SI[^;]*;|LB[^\x03]*\x03", "", pen.all())  # text sizes are not coordinates
            for x, y in re.findall(r"(-?\d+),(-?\d+)", drawing):
                self.assertTrue(100 <= int(x) <= 10770 and 100 <= int(y) <= 7500, (x, y))


class GameRules(unittest.TestCase):
    def test_start_reveals_one_cell_and_parks_pen(self):
        g, pen = new_game()
        self.assertEqual(g.revealed, {(0, 0)})
        self.assertEqual(pen.syncs, 1)
        self.assertEqual(pen.cmds[0], "SP1;")
        x, y = g.cell_center(g.maze.start)
        self.assertEqual(pen.cmds[-1], f"PU{hexplore.iround(x)},{hexplore.iround(y)};")

    def test_random_walk_never_crosses_a_wall(self):
        import random
        for seed in range(8):
            g, _ = new_game(seed)
            rng = random.Random(seed)
            dirs = list(hexplore.DIR_VEC)
            cell = g.cell
            for _ in range(600):
                d = rng.choice(dirs)
                for _ in range(rng.randrange(1, 12)):
                    g.step(d)
                    now = g.cell
                    if now != cell:
                        e = hexplore.edge(cell, now)
                        self.assertIn(e, g.maze.open, f"seed {seed}: {cell} -> {now}")
                        self.assertTrue(e not in g.maze.doors or e in g.doors_open, "through a locked door")
                        self.assertNotIn(now, g.monsters_alive)
                        cell = now
                g.step(None)
                if g.over:
                    break
            self.assertGreater(len(g.revealed), 3, f"seed {seed}: the player got around")

    def test_sliding_along_slanted_walls(self):
        """Holding one direction gets the player out of the start cell if any way leads there."""
        g, _ = new_game(1)
        moved = set()
        for d in (UP, DOWN, LEFT, RIGHT):
            g.player = g.cell_center(g.maze.start)
            for _ in range(12):
                g.step(d)
            moved.add(g.cell)
        self.assertGreater(len(moved - {g.maze.start}), 0)

    def test_every_wall_is_drawn_exactly_once(self):
        import re
        g, pen = new_game(2)
        for cell in g.maze.cells - g.revealed:
            g._reveal(cell)
        self.assertEqual(g.walls_drawn, all_walls(g))
        seen = set()
        for cmd in pen.cmds:
            nums = [int(n) for n in re.findall(r"-?\d+", cmd)] if "PD" in cmd else []
            pts = list(zip(nums[0::2], nums[1::2]))
            for a, b in zip(pts, pts[1:]):
                if abs(math.dist(a, b) - g.cfg.tile_size) < 3:  # a whole hex edge
                    seg = (min(a, b), max(a, b))
                    self.assertNotIn(seg, seen)
                    seen.add(seg)
        self.assertEqual(len(seen), len(g.walls_drawn))

    def test_door_needs_its_key(self):
        g, _ = new_game(4)
        door = next(e for e, k in g.maze.doors.items() if k == hexplore.KEY_O)
        far = max(door, key=lambda c: g.maze.dist[c])
        self.assertEqual(walk_to(g, far, expect_ok=False), hexplore.BLOCKED)
        self.assertIn("locked door", g.messages[-1])
        self.assertEqual(sum("locked door" in m for m in g.messages), 1)  # said once, not every tick
        self.assertIn(door, g.doors_drawn)
        walk_to(g, cell_of(g, hexplore.KEY_O))
        self.assertEqual(g.inventory, [hexplore.KEY_O])
        walk_to(g, far)
        self.assertIn(door, g.doors_open)

    def at_the_gate(self, seed=4, sword=False):
        g, pen = new_game(seed)
        walk_to(g, cell_of(g, hexplore.KEY_O))
        if sword:
            walk_to(g, cell_of(g, hexplore.SWORD))
        walk_to(g, before_gate(g))
        if not sword and hexplore.SWORD in g.inventory:  # picked up on the way in this maze
            g.inventory.remove(hexplore.SWORD)
        return g, pen

    def push(self, g, n):
        out = []
        for _ in range(n):
            out.append(g.step(toward(g, g.maze.gate)[0]))
        return out

    def test_things_show_up_from_the_cell_next_door_even_through_walls(self):
        """A cell can have all its walls drawn from outside; what is in it must not stay hidden."""
        for seed in range(40):
            g, _ = new_game(seed)
            special = set(g.maze.items) | {g.maze.chest}
            walled = [(c, n) for c in special for n in g.maze.grid_neighbors(c)
                      if hexplore.edge(c, n) not in g.maze.open]
            if not walled:
                continue
            thing, next_door = walled[0]
            g._reveal(next_door)  # the player stands behind a wall of the thing's cell
            self.assertIn(thing, g.things_drawn, f"seed {seed}")
            self.assertNotIn(thing, g.revealed)

    def test_each_thing_is_drawn_once(self):
        g, pen = new_game(6)
        for cell in sorted(g.maze.cells - g.revealed):
            g._reveal(cell)
        self.assertEqual(g.things_drawn, set(g.maze.items) | {g.maze.chest})
        self.assertEqual(g.monsters_drawn, set(g.maze.monsters))
        lock = [c for c in pen.cmds if c.count(",") == 3 and "PD" in c]  # two-point strokes
        cx, cy = g.cell_center(g.maze.chest)
        lid = f"PU{hexplore.iround(cx - 0.28 * g.u)},{hexplore.iround(cy)};"
        self.assertEqual(sum(c.startswith(lid) for c in pen.cmds), 1)

    def test_monster_is_drawn_when_the_player_gets_next_to_it(self):
        g, pen = new_game(4)
        self.assertNotIn(g.maze.gate, g.monsters_drawn)
        walk_to(g, cell_of(g, hexplore.KEY_O))
        walk_to(g, before_gate(g))
        self.assertIn(g.maze.gate, g.monsters_drawn)

    def test_a_monster_that_is_not_drawn_does_not_hurt(self):
        g, _ = self.at_the_gate()
        g.monsters_drawn.clear()  # should never happen; the game must still be fair
        results = self.push(g, 30)
        self.assertNotIn(hexplore.HURT, results)
        self.assertEqual(g.hearts, 3)
        self.assertIn(g.maze.gate, g.monsters_drawn)
        g.step(None)
        self.assertIn(hexplore.HURT, self.push(g, 5))  # now it is visible and bites

    def test_walking_into_the_monster_costs_one_heart_per_push(self):
        g, _ = self.at_the_gate()
        results = self.push(g, 30)
        self.assertEqual(results.count(hexplore.HURT), 1)
        self.assertEqual(g.hearts, 2)
        self.assertEqual(g.cell, before_gate(g))
        g.step(None)
        self.assertEqual(self.push(g, 5).count(hexplore.HURT), 1)
        g.step(None)
        self.assertEqual(self.push(g, 1), [hexplore.LOST])
        self.assertEqual(g.step(UP), hexplore.LOST)
        self.assertEqual(g.hearts, 0)

    def test_walking_into_the_monster_with_the_sword_starts_the_fight(self):
        g, _ = self.at_the_gate(sword=True)
        results = self.push(g, 30)
        self.assertEqual(results.count(hexplore.FIGHT), 1)  # once per push
        self.assertNotIn(hexplore.HURT, results)
        self.assertEqual(g.hearts, 3)
        self.assertEqual(g.target, g.maze.gate)
        self.assertEqual(g.strike(*g.cell_center(g.maze.gate)), hexplore.HIT)
        g.step(None)
        self.assertNotIn(hexplore.FIGHT, self.push(g, 5))  # the way is free

    def test_a_miss_leaves_a_small_cross_where_the_strike_went(self):
        g, pen = self.at_the_gate(sword=True)
        self.assertTrue(g.can_fight())
        mx, my = g.cell_center(g.maze.gate)
        x, y = hexplore.iround(mx + g.cfg.tile_size), hexplore.iround(my + 100)
        n, syncs = len(pen.cmds), pen.syncs
        self.assertEqual(g.strike(x, y), hexplore.MISS)
        mark = "".join(pen.cmds[n:])
        self.assertEqual(mark.count("PD"), 2)
        import re
        for px, py in re.findall(r"(-?\d+),(-?\d+)", mark):
            self.assertLess(math.dist((int(px), int(py)), (x, y)), 60)
        self.assertEqual(pen.syncs, syncs + 1)
        n = len(pen.cmds)
        self.assertEqual(g.strike(mx, my), hexplore.HIT)
        self.assertGreater(len(pen.cmds), n)

    def test_fight_needs_sword_and_single_miss_costs_nothing(self):
        g, _ = new_game(4)
        self.assertFalse(g.can_fight())  # no monster near
        g, _ = self.at_the_gate()
        if hexplore.SWORD in g.inventory:  # picked up on the way in this maze
            g.inventory.remove(hexplore.SWORD)
        self.assertFalse(g.can_fight())
        self.assertIn("need a sword", g.messages[-1])
        g, _ = self.at_the_gate(sword=True)
        self.assertTrue(g.can_fight())
        self.assertEqual(g.target, g.maze.gate)
        mx, my = g.cell_center(g.maze.gate)
        r = g.cfg.tile_size
        pts = [g.fight_point() for _ in range(400)]
        self.assertTrue(all(abs(x - mx) <= 1.1 * r and abs(y - my) <= 1.1 * r for x, y in pts))
        hits = sum(math.dist(p, (mx, my)) <= 0.45 * r for p in pts)
        self.assertTrue(25 < hits < 85, hits)  # about one spot in eight is a chance
        self.assertEqual(g.strike(mx + 0.4 * r, my + 0.4 * r), hexplore.MISS)  # 0.57 radii away
        self.assertIn(g.maze.gate, g.monsters_alive)
        self.assertEqual(g.hearts, 3)
        self.assertEqual(g.strike(mx + 0.2 * r, my - 0.2 * r), hexplore.HIT)
        self.assertNotIn(g.maze.gate, g.monsters_alive)
        walk_to(g, g.maze.gate)  # the way is free now

    def test_every_fifth_miss_costs_a_heart(self):
        g, _ = self.at_the_gate(sword=True)
        self.assertTrue(g.can_fight())
        mx, my = g.cell_center(g.maze.gate)
        results = [g.strike(mx + g.cfg.tile_size, my) for _ in range(15)]
        self.assertEqual(results[:5], [hexplore.MISS] * 4 + [hexplore.HURT])
        self.assertEqual(results[9], hexplore.HURT)
        self.assertEqual(results[14], hexplore.LOST)
        self.assertEqual(g.hearts, 0)
        self.assertIn(g.maze.gate, g.monsters_alive)

    def test_win_writes_the_result(self):
        g, pen = new_game(9)
        self.assertEqual(play_through(g), hexplore.WON)
        self.assertIn("LBTREASURE FOUND 0:00  seed 9\x03;", pen.all())
        self.assertEqual(g.step(UP), hexplore.WON)  # the game is over

    def test_only_plot_instructions(self):
        """The game must never send configuration instructions (ESC ...)."""
        g, pen = new_game(3)
        play_through(g)
        self.assertNotIn("\x1b", pen.all())
        for cmd in pen.all().split(";"):
            self.assertIn(cmd[:2], ("", "SP", "PU", "PD", "LB", "SI"), cmd)

    def test_hints_are_plotted_once_when_they_first_apply(self):
        g, pen = new_game(4)
        self.assertNotIn("LB", pen.all())
        door = next(e for e, k in g.maze.doors.items() if k == hexplore.KEY_O)
        far = max(door, key=lambda c: g.maze.dist[c])
        walk_to(g, far, expect_ok=False)  # bump into the locked door
        self.assertEqual(pen.all().count("LBLocked door - find key\x03"), 1)
        walk_to(g, far, expect_ok=False)
        self.assertEqual(pen.all().count("LBLocked door"), 1)
        walk_to(g, cell_of(g, hexplore.KEY_O), fight=False)
        walk_to(g, cell_of(g, hexplore.SWORD), fight=False)
        walk_to(g, before_gate(g))
        self.assertNotIn("LBFight", pen.all())
        self.push(g, 30)  # walking into the monster with the sword
        self.assertEqual(pen.all().count("LBFight - aim and press 4 to hit\x03"), 1)
        self.assertTrue(g.can_fight())
        self.assertEqual(pen.all().count("LBFight"), 1)
        # every hint sets its size and resets it, and they do not overlap
        import re
        ys = [int(y) for y in re.findall(r"SI0\.14,0\.2;PU\d+,(\d+);LB[^\x03]+\x03;SI;", pen.all())]
        self.assertEqual(len(ys), len(g.hints_shown))
        self.assertEqual(len(set(ys)), len(ys))

    def test_monster_hint_only_without_the_sword(self):
        for seed in range(30):
            g, pen = new_game(seed)
            play_through(g)
            had_sword_at_first_sight = "LBMonster" not in pen.all()
            self.assertEqual("monster" in g.hints_shown, not had_sword_at_first_sight)
            self.assertLessEqual(pen.all().count("LBMonster - find sword to fight\x03"), 1)
            self.assertNotIn("LBLocked", pen.all())  # the bot never runs into a locked door

    def test_no_hints_when_switched_off(self):
        g, pen = new_game(4, hints=False)
        play_through(g)
        self.assertEqual(pen.all().count("LB"), 1)  # only the result

    def test_write_demo(self):
        """Full playthrough and the whole maze, for a look with hpgl_preview.py."""
        g, pen = new_game(1)
        play_through(g)
        with open("/tmp/hexplore_demo.hpgl", "w") as f:
            f.write(pen.all())
        for cell in g.maze.cells - g.revealed:
            g._reveal(cell)
        g._show_monsters(g.maze.monsters)
        with open("/tmp/hexplore_full.hpgl", "w") as f:
            f.write(pen.all())


class Manual(unittest.TestCase):
    def sheet(self):
        import manual
        pen = RecordingPen()
        manual.plot_manual(pen, (0, 0, 10870, 7600))
        return manual, pen.all()

    def test_all_rules_and_symbols_are_on_the_page(self):
        import re
        manual, hpgl = self.sheet()
        text = " ".join(re.findall(r"LB([^\x03]*)\x03", hpgl))
        for rule in manual.RULES:
            for word in rule.split():
                self.assertIn(word, text)
        self.assertIn(manual.TITLE, text)
        self.assertEqual(len(manual.RULES), 6)  # the essentials only
        self.assertEqual(hpgl.count("LB"), 7)  # title and one line per rule
        self.assertGreater(hpgl.count("PD"), 30)  # the symbols
        for x, y in re.findall(r"(?:PU|PD|,)(-?\d+),(-?\d+)", re.sub(r"LB[^\x03]*\x03", "", hpgl)):
            self.assertTrue(200 <= int(x) <= 10670 and 200 <= int(y) <= 7400, (x, y))

    def test_text_fits_its_column_and_has_no_semicolon(self):
        import re
        _, hpgl = self.sheet()
        pitch = 0
        x = 0
        for cmd in re.split(r";(?![^\x03]*\x03)", hpgl):
            if cmd.startswith("SI") and len(cmd) > 2:
                pitch = float(cmd[2:].split(",")[0]) * 1.5 * 400
            elif cmd.startswith("PU") and "," in cmd:
                x = int(cmd[2:].split(",")[0])
            elif cmd.startswith("LB"):
                line = cmd[2:].rstrip("\x03")
                self.assertNotIn(";", line)
                self.assertLessEqual(x + len(line) * pitch, 10870 - 250, line)

    def test_only_plot_instructions_and_default_size_restored(self):
        import re
        _, hpgl = self.sheet()
        self.assertNotIn("\x1b", hpgl)
        for cmd in re.sub(r"LB[^\x03]*\x03", "LB", hpgl).split(";"):
            self.assertIn(cmd[:2], ("", "SP", "PU", "PD", "LB", "SI"), cmd)
        self.assertTrue(hpgl.endswith("SI;PU;"))


class HidPadReports(unittest.TestCase):
    """Reports recorded from the 07b5:0312 pad while pressing directions."""

    L = KNOWN_PADS[(0x07B5, 0x0312)]

    def test_dpad(self):
        for report, key in [([0, 0, 0, 0, 1, 0], "w"), ([0, 0, 0, 0, 5, 0], "s"), ([0, 0, 0, 0, 7, 0], "a"),
                            ([0, 0, 0, 0, 3, 0], "d"), ([0, 0, 0, 0, 6, 0], "sa"), ([0, 0, 0, 0, 2, 0], "wd"),
                            ([0, 0, 0, 0, 0, 0], "x")]:
            self.assertEqual(report_key(report, self.L), key, report)

    def test_stick(self):
        for report, key in [([0, 128, 0, 0, 0, 0], "w"), ([0, 127, 0, 0, 0, 0], "s"), ([128, 0, 0, 0, 0, 0], "a"),
                            ([127, 0, 0, 0, 0, 0], "d"), ([16, 0, 0, 0, 0, 0], "x"), ([249, 0, 0, 0, 0, 0], "x"),
                            ([100, 156, 0, 0, 0, 0], "wd"), ([156, 100, 0, 0, 0, 0], "sa")]:
            self.assertEqual(report_key(report, self.L), key, report)

    def test_buttons_alone_do_not_move(self):
        for report in ([0, 0, 0, 0, 64, 0], [0, 0, 0, 0, 128, 0], [0, 0, 0, 0, 16, 0], [0, 0, 0, 0, 0, 64], []):
            self.assertEqual(report_key(report, self.L), "x", report)

    def test_only_button_4_fires(self):
        self.assertTrue(report_fire([0, 0, 0, 0, 128, 0], self.L))
        self.assertTrue(report_fire([0, 0, 0, 0, 128 + 5, 0], self.L))  # with the d-pad held
        for report in ([0, 0, 0, 0, 16, 0], [0, 0, 0, 0, 32, 0], [0, 0, 0, 0, 64, 0], [0, 0, 0, 0, 5, 0],
                       [0, 128, 0, 0, 0, 64], [0, 0, 0, 0, 0, 0], []):
            self.assertFalse(report_fire(report, self.L), report)


class Overview(unittest.TestCase):
    def test_only_button_3_shows_the_overview(self):
        layout = KNOWN_PADS[(0x07B5, 0x0312)]
        self.assertTrue(report_view([0, 0, 0, 0, 64, 0], layout))
        for report in ([0, 0, 0, 0, 16, 0], [0, 0, 0, 0, 32, 0], [0, 0, 0, 0, 128, 0], [0, 0, 0, 0, 0, 1],
                       [0, 128, 0, 0, 0, 64], [0, 0, 0, 0, 0, 0], []):
            self.assertFalse(report_view(report, layout), report)

    def test_pen_leaves_while_held_and_comes_back(self):
        import explorer_client as ec
        ec.TICK = 0
        pen = RecordingPen()
        cfg = Config(seed=4, **A4)
        keys = iter(["x", "v", "v", "v", "x", "q"])
        ec.play_one(cfg, pen, lambda: next(keys, "q"), lambda: None)
        moves = [c for c in pen.cmds if c.startswith("PU") and "PD" not in c and c != "PU;"]
        game = Game(cfg, RecordingPen())
        home = "PU%d,%d;" % tuple(hexplore.iround(v) for v in game.cell_center((0, 0)))
        away = "PU%d,%d;" % tuple(hexplore.iround(v) for v in game.overview_point())
        self.assertEqual(moves[-2:], [away, home])  # out once, not once per tick, then back
        self.assertEqual(pen.cmds.count(away), 1)


class FakeFeeder:
    """Imitates the firmware on port 1337: OK per read, OA; answered after a delay."""

    def __init__(self, oa_delay=0.2, cover_open_for=0.0):
        self.srv = socket.socket()
        self.srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.srv.bind(("127.0.0.1", 0))
        self.srv.listen(1)
        self.port = self.srv.getsockname()[1]
        self.received = b""
        self.oa_delay = oa_delay
        self.cover_closes_at = time.time() + cover_open_for
        threading.Thread(target=self._run, daemon=True).start()

    def _run(self):
        c, _ = self.srv.accept()
        while True:
            d = c.recv(254)
            if not d:
                break
            self.received += d
            c.sendall(b"OK")
            cover_open = time.time() < self.cover_closes_at
            if b"\x1b.O" in d:  # immediate, also with the cover open
                c.sendall(b"65\r" if cover_open else b"15\r")
                d = d.replace(b"\x1b.O", b"")
            while time.time() < self.cover_closes_at and d.strip(b";"):
                time.sleep(0.05)  # HPGL is held while the cover is open
            for cmd in d.split(b";"):
                if cmd == b"OA":
                    time.sleep(self.oa_delay)
                    c.sendall(b"1,2,0\r")
                elif cmd == b"OH":
                    c.sendall(b"0,0,10870,7600\r")
                elif cmd == b"OI":
                    c.sendall(b"7550A\r")


class Link(unittest.TestCase):
    def test_query_sync_and_acks(self):
        fake = FakeFeeder()
        link = PlotterLink("127.0.0.1", fake.port)
        self.assertEqual(link.query("OI;"), "7550A")
        self.assertEqual(link.hard_clip(), (0, 0, 10870, 7600))
        link.send("PU100,100;")
        t = time.time()
        self.assertEqual(link.sync(), "1,2,0")
        self.assertGreaterEqual(time.time() - t, 0.15)
        self.assertGreaterEqual(link.acks, 3)
        link.close()

    def test_hello_waits_for_cover_and_reports_it(self):
        fake = FakeFeeder(cover_open_for=1.0)
        link = PlotterLink("127.0.0.1", fake.port)
        msgs = []
        self.assertEqual(link.hello(on_wait=msgs.append), "7550A")
        self.assertTrue(any("cover is open" in m for m in msgs), msgs)
        link.close()

    def test_status_problems(self):
        from plotter_link import status_problems
        self.assertEqual(status_problems(15), [])
        self.assertEqual(status_problems(65), ["cover is open, close it"])
        self.assertIn("no paper loaded", status_problems(33))

    def test_query_timeout(self):
        fake = FakeFeeder()
        link = PlotterLink("127.0.0.1", fake.port)
        with self.assertRaises(PlotterTimeout):
            link.query("OS;", timeout=0.3)  # the fake does not answer OS
        link.close()


if __name__ == "__main__":
    unittest.main()
