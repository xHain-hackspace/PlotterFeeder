"""Hex explorer: a maze game where the raised pen is the player.

The paper holds a maze of hexagonal cells: each edge between two hexagons is
either a wall or a passage. The maze is generated completely from the seed at
the start, but drawn piece by piece: entering a hexagon draws its walls (fog
of war). Nothing is ever erased, so every change of state adds ink (strike
through, cross out).

In the maze, in the order the player needs them:
  key O   opens door O
  sword   needed to fight the monsters; one of them blocks the way
  key T   (triangle) opens door T
  chest   the goal

Items, the chest and monsters are drawn as soon as the player stands in a
neighboring hexagon, walls or not. Walking into a monster
costs a heart, as long as the player has no sword. With the sword, walking
into the monster starts the fight (the fire button next to it does too): the
pen jumps to random spots around the monster (like the arrow in the dart game)
and the player has to press the button while it is on the monster. Each miss
leaves a small cross where the strike went; every fifth miss costs a heart.

The strip at the bottom of the page holds the inventory (left), the hearts,
up to three hint texts (locked door, monster, fight; each plotted the first
time it applies) and the final message.

Coordinates are plotter units with y pointing up (HPGL convention). Hexagons
are pointy-top in axial coordinates (q, r); neighbor direction i lies at angle
60*i degrees and edge i (corner i to corner i+1) faces neighbor i.
No I/O here: output goes to a `pen` object with send(hpgl) and sync().
"""
import math
import random
import time
from collections import deque
from dataclasses import dataclass

SQRT3 = math.sqrt(3)
D = math.sqrt(0.5)

UP, DOWN, LEFT, RIGHT = "up", "down", "left", "right"
UP_LEFT, UP_RIGHT, DOWN_LEFT, DOWN_RIGHT = "up_left", "up_right", "down_left", "down_right"
DIR_VEC = {UP: (0, 1), DOWN: (0, -1), LEFT: (-1, 0), RIGHT: (1, 0),
           UP_LEFT: (-D, D), UP_RIGHT: (D, D), DOWN_LEFT: (-D, -D), DOWN_RIGHT: (D, -D)}

# step() results
IDLE, MOVED, BLOCKED, NEW_TILE, HURT, WON, LOST = "idle", "moved", "blocked", "new_tile", "hurt", "won", "lost"
FIGHT = "fight"  # the player walked into a monster with the sword: the client runs the fight
# strike() results
HIT, MISS = "hit", "miss"

KEY_O, KEY_T, SWORD = "key_o", "key_t", "sword"
ITEM_NAMES = {KEY_O: "key O", KEY_T: "key T (triangle)", SWORD: "sword"}

# Hints plotted next to the hearts, each at most once per game, in this order from the top.
HINTS = {
    "door": "Locked door - find key",
    "monster": "Monster - find sword to fight",
    "fight": "Fight - aim and press 4 to hit",
}
HINT_SIZE = (0.14, 0.2)  # character width, height in cm

HEX_DIRS = [(1, 0), (0, 1), (-1, 1), (-1, 0), (0, -1), (1, -1)]


def iround(v):
    """Round half away from zero (like C's lround), not Python's banker's rounding."""
    return int(math.floor(abs(v) + 0.5)) * (1 if v >= 0 else -1)


def edge(a, b):
    """Key for the border between two neighboring cells."""
    return (a, b) if a < b else (b, a)


def neighbor(h, i):
    return (h[0] + HEX_DIRS[i][0], h[1] + HEX_DIRS[i][1])


def rotate(v, degrees):
    a = math.radians(degrees)
    return (v[0] * math.cos(a) - v[1] * math.sin(a), v[0] * math.sin(a) + v[1] * math.cos(a))


@dataclass
class Layout:
    size: float  # center-to-corner radius = edge length
    ox: float  # position of hex (0, 0)
    oy: float

    def center(self, h):
        q, r = h
        return (self.ox + self.size * (SQRT3 * q + SQRT3 / 2 * r), self.oy + self.size * 1.5 * r)

    def corner(self, h, i):
        cx, cy = self.center(h)
        a = math.radians(60 * i - 30)
        return (cx + self.size * math.cos(a), cy + self.size * math.sin(a))

    def hex_at(self, x, y):
        x = (x - self.ox) / self.size
        y = (y - self.oy) / self.size
        return hex_round(SQRT3 / 3 * x - y / 3, 2 / 3 * y)


def hex_round(fq, fr):
    fs = -fq - fr
    q, r, s = iround(fq), iround(fr), iround(fs)
    dq, dr, ds = abs(q - fq), abs(r - fr), abs(s - fs)
    if dq > dr and dq > ds:
        q = -r - s
    elif dr > ds:
        r = -q - s
    return (q, r)


# --- configuration

@dataclass
class Config:
    seed: int = 1
    # usable plot area in plotter units (the plotter's hard-clip limits, OH;)
    xmin: float = 0
    ymin: float = 0
    xmax: float = 10700
    ymax: float = 7500
    tile_size: float = 675  # hex radius = edge length, 675 pu = 17 mm
    margin: int = 150  # keep everything this far from the paper edge
    strip: int = 800  # height of the inventory strip at the bottom
    step: float = 100  # distance per movement tick, 100 pu = 2.5 mm
    pad: float = 80  # the player keeps this distance from walls
    hearts: int = 3
    monsters: int = 2  # one blocks the way to the chest, the others guard side branches
    misses_per_heart: int = 5  # this many missed strikes cost a heart
    fight_spread: float = 1.1  # while fighting the pen jumps this many hex radii around the monster
    hit_radius: float = 0.45  # a strike hits within this many hex radii of the monster's center
    branching: float = 0.3  # 0 = long winding corridors, 1 = many short dead ends
    hints: bool = True  # plot the three hint texts when they first apply


# --- maze generation

class Maze:
    """A perfect maze (exactly one way between any two cells) over a set of
    hexagons, plus where doors, items, monsters and chest are.
    Pure function of (seed, cells, start)."""

    def __init__(self, seed, cells, start, branching=0.3, monsters=2):
        self.cells = set(cells)
        self.start = start
        rng = random.Random(seed)
        for _ in range(50):
            if self._generate(rng, branching, monsters) and self.solvable():
                return
        raise ValueError("no playable maze found; is the page too small?")

    def _generate(self, rng, branching, n_monsters):
        # growing tree: mostly continue from the newest cell, sometimes from a random one
        self.open = set()  # edges without a wall
        seen = {self.start}
        active = [self.start]
        while active:
            i = len(active) - 1 if rng.random() >= branching else rng.randrange(len(active))
            c = active[i]
            options = [n for n in self.grid_neighbors(c) if n not in seen]
            if not options:
                active.pop(i)
                continue
            n = rng.choice(options)
            self.open.add(edge(c, n))
            seen.add(n)
            active.append(n)
        if len(seen) != len(self.cells):
            return False  # the cell set is not connected

        dist, parent = self._bfs(self.start)
        self.dist = dist
        self.chest = max(dist, key=lambda c: (dist[c], c))
        path = [self.chest]
        while path[-1] != self.start:
            path.append(parent[path[-1]])
        path.reverse()
        self.path = path  # the one way from start to chest

        n = len(path) - 1
        i1, im, i2 = int(0.3 * n), int(0.55 * n), int(0.8 * n)
        if not (0 < i1 and i1 + 1 < im < i2 and i2 + 1 <= n):
            return False
        door_o, door_t = edge(path[i1], path[i1 + 1]), edge(path[i2], path[i2 + 1])
        self.doors = {door_o: KEY_O, door_t: KEY_T}  # edge -> key that opens it
        door_cells = set(door_o) | set(door_t)

        # monsters: one on the way, the others in front of side branches. None next to a
        # door or to another monster, none on the first stretch (the sword has to be found first).
        self.gate = path[im]
        self.monsters = [self.gate]
        early = set(path[:i1 + 2])
        candidates = sorted(c for c in self.cells
                            if dist[c] >= 3 and c not in early and c not in door_cells and c != self.chest
                            and len(self.neighbors(c)) >= 2)
        rng.shuffle(candidates)
        for c in candidates:
            if len(self.monsters) >= n_monsters:
                break
            if all(c != m and c not in self.grid_neighbors(m) for m in self.monsters):
                self.monsters.append(c)

        # what is reachable at each stage of the game
        everyone = set(self.monsters)
        s0 = self.reach({door_o, door_t}, everyone)  # with nothing
        s1 = self.reach({door_t}, everyone)  # with key O
        s2 = self.reach({door_t}, set())  # monsters beaten
        self.items = {}  # cell -> item
        try:
            self._place(KEY_O, s0, s0)
            self._place(SWORD, s1 - s0, s1)
            self._place(KEY_T, s2 - s1, s2)
        except ValueError:
            return False
        return True

    def solvable(self):
        """Play the maze by its rules: collect what can be reached, open doors with
        their keys, beat monsters once the sword is there. True if that gets to the chest.
        The placement above is built to guarantee this; this check does not rely on it."""
        have, beaten = set(), set()
        while True:
            locked = {e for e, key in self.doors.items() if key not in have}
            reach = self.reach(locked, set(self.monsters) - beaten)
            if self.chest in reach:
                return True
            found = {item for c, item in self.items.items() if c in reach} - have
            fought = set()
            if SWORD in have | found:
                fought = {m for m in set(self.monsters) - beaten
                          if any(n in reach and edge(m, n) not in locked for n in self.neighbors(m))}
            if not found and not fought:
                return False
            have |= found
            beaten |= fought

    def grid_neighbors(self, c):
        return [n for n in (neighbor(c, i) for i in range(6)) if n in self.cells]

    def neighbors(self, c):
        """Cells connected to c by a passage (doors count as passages)."""
        return [n for n in self.grid_neighbors(c) if edge(c, n) in self.open]

    def _bfs(self, start, blocked_edges=frozenset(), blocked_cells=frozenset()):
        dist, parent = {start: 0}, {}
        todo = deque([start])
        while todo:
            c = todo.popleft()
            for n in self.neighbors(c):
                if n in dist or n in blocked_cells or edge(c, n) in blocked_edges:
                    continue
                dist[n] = dist[c] + 1
                parent[n] = c
                todo.append(n)
        return dist, parent

    def reach(self, blocked_edges, blocked_cells):
        return set(self._bfs(self.start, blocked_edges, blocked_cells)[0])

    def route(self, a, b):
        """Cells from a to b (the maze has exactly one way)."""
        _, parent = self._bfs(a)
        out = [b]
        while out[-1] != a:
            out.append(parent[out[-1]])
        return out[::-1]

    def _place(self, item, preferred, allowed):
        """Put an item into a far-away dead end, if possible off the main path."""
        taken = set(self.items) | set(self.monsters) | {self.start, self.chest}
        on_path = set(self.path)
        for cells in (
            [c for c in preferred if c not in on_path and len(self.neighbors(c)) == 1],
            [c for c in preferred if c not in on_path],
            list(preferred),
            list(allowed),
        ):
            cells = [c for c in cells if c not in taken]
            if cells:
                self.items[max(cells, key=lambda c: (self.dist[c], c))] = item
                return
        raise ValueError(f"no place for {item}")


# --- game

class Game:
    def __init__(self, cfg, pen, clock=time.time):
        self.cfg, self.pen, self.clock = cfg, pen, clock
        self.u = 1.1 * cfg.tile_size  # unit for symbol sizes
        # maze area: the page without margin and inventory strip
        ax0, ax1 = cfg.xmin + cfg.margin, cfg.xmax - cfg.margin
        ay0, ay1 = cfg.ymin + cfg.margin + cfg.strip, cfg.ymax - cfg.margin
        self.layout = Layout(cfg.tile_size, (ax0 + ax1) / 2, (ay0 + ay1) / 2)
        cells = []
        span = int(max(ax1 - ax0, ay1 - ay0) / cfg.tile_size) + 2
        for q in range(-span, span + 1):
            for r in range(-span, span + 1):
                corners = [self.layout.corner((q, r), i) for i in range(6)]
                if all(ax0 <= x <= ax1 and ay0 <= y <= ay1 for x, y in corners):
                    cells.append((q, r))
        self.maze = Maze(cfg.seed, cells, (0, 0), cfg.branching, cfg.monsters)

        self.player = self.cell_center(self.maze.start)
        self.revealed = set()  # cells the player has been in
        self.walls_drawn = set()  # edges
        self.doors_drawn = set()
        self.doors_open = set()
        self.items_left = dict(self.maze.items)  # still lying in the maze
        self.inventory = []  # items in pick-up order = inventory slots
        self.hearts = cfg.hearts
        self.monsters_alive = set(self.maze.monsters)
        self.monsters_drawn = set()
        self.things_drawn = set()  # cells whose item or chest is on the paper
        self.hints_shown = set()
        self.target = None  # the monster being fought
        self.misses = 0  # missed strikes since the last heart lost this way
        self.fight_rng = random.Random()  # not part of the world: every fight is different
        self.over = None  # WON or LOST
        self.messages = []  # for the player; the client prints and clears them
        self._bumped = None  # what we ran into; cleared when the direction is released
        self.t0 = None

        # inventory strip
        self.box = (ax0, cfg.ymin + cfg.margin, ax0 + 4 * 650, cfg.ymin + cfg.margin + cfg.strip - 150)
        self.heart_x0 = self.box[2] + 450
        self.text_x = self.heart_x0 + cfg.hearts * 450 + 200
        self.strip_y = (self.box[1] + self.box[3]) / 2

    # --- geometry
    def cell_center(self, cell):
        return self.layout.center(cell)

    def cell_at(self, x, y):
        return self.layout.hex_at(x, y)

    @property
    def cell(self):
        return self.cell_at(*self.player)

    def passable(self, a, b):
        """Is there a way from cell a to its neighbor b right now (ignoring monsters)?"""
        e = edge(a, b)
        return e in self.maze.open and (e not in self.maze.doors or e in self.doors_open)

    def say(self, text):
        self.messages.append(text)

    # --- game flow
    def start(self):
        self.t0 = self.clock()
        self.pen.send("SP1;")
        x1, y1, x2, y2 = self.box
        self._polyline([(x1, y1), (x2, y1), (x2, y2), (x1, y2), (x1, y1)])
        for i in range(self.cfg.hearts):
            self._strokes(heart(self.heart_x0 + i * 450, self.strip_y, 130))
        self._reveal(self.cell)
        self._move_pen()
        self.pen.sync()

    def _obstacle(self, v):
        """What stops a step along unit vector v: None, 'wall', ('door', edge) or
        ('monster', cell). The player keeps `pad` away from walls, so look that far ahead."""
        x, y = self.player
        here = self.cell
        for reach in (self.cfg.step, self.cfg.step + self.cfg.pad):
            c = self.cell_at(x + v[0] * reach, y + v[1] * reach)
            if c == here:
                continue
            e = edge(here, c)
            if e not in self.maze.open:
                return "wall"
            if e in self.maze.doors and e not in self.doors_open:
                return ("door", e)
            if c in self.monsters_alive:
                return ("monster", c)
        return None

    def step(self, direction):
        """One movement tick. `direction` is a name (UP, DOWN_LEFT ...) or a unit
        vector. Returns IDLE, MOVED, BLOCKED, NEW_TILE, HURT, FIGHT, WON or LOST."""
        if self.over:
            return self.over
        v = DIR_VEC.get(direction) if isinstance(direction, str) else direction
        if v is None:
            self._bumped = None
            return IDLE

        drew = False
        obstacle = self._obstacle(v)
        if obstacle and obstacle != "wall":
            kind, what = obstacle
            if kind == "door":
                key = self.maze.doors[what]
                if key not in self.inventory:
                    if self._bumped != what:
                        self.say(f"A locked door. You need the {ITEM_NAMES[key]}.")
                        if self._hint("door"):
                            self._move_pen()
                            self.pen.sync()
                    self._bumped = what
                    return BLOCKED
                self._open_door(what)
                self.pen.sync()
                drew = True
                obstacle = self._obstacle(v)
            if obstacle and obstacle[0] == "monster":
                if self._show_monsters([obstacle[1]]):  # never hurt by a monster that is not drawn
                    self._move_pen()
                    self.pen.sync()
                    self._bumped = "monster"
                    return BLOCKED
                if self._bumped == "monster":
                    return BLOCKED  # one heart or one fight per push, not per tick
                self._bumped = "monster"
                if SWORD in self.inventory:
                    self.target = obstacle[1]
                    self._fight_hint()
                    return FIGHT
                return self._lose_heart("The monster bites! Find a sword to fight it.")
        if obstacle == "wall":
            # slide along slanted walls instead of sticking to them
            for turn in (45, -45):
                w = rotate(v, turn)
                if self._obstacle(w) is None:
                    v, obstacle = w, None
                    break
        if obstacle:
            return BLOCKED

        before = self.cell
        self.player = (self.player[0] + v[0] * self.cfg.step, self.player[1] + v[1] * self.cfg.step)
        now = self.cell
        result = MOVED
        if now != before and now not in self.revealed:
            self._reveal(now)
            result, drew = NEW_TILE, True
        if now in self.items_left:
            self._pick_up(now)
            drew = True
        if now == self.maze.chest:
            self._win()
            return WON
        self._move_pen()
        if drew:
            self.pen.sync()
        return result

    # --- fight
    def monster_in_reach(self):
        """A living monster in a cell next to the player with a way to it, or None."""
        here = self.cell
        for m in sorted(self.monsters_alive):
            if m in self.maze.grid_neighbors(here) and self.passable(here, m):
                return m
        return None

    def can_fight(self):
        """Check and explain. The client starts the fight only if this is True."""
        self.target = None if self.over else self.monster_in_reach()
        if self.target is None:
            return False
        if SWORD not in self.inventory:
            self.say("You need a sword to fight the monster.")
            return False
        self._fight_hint()
        return True

    def _fight_hint(self):
        if self._hint("fight"):
            self.pen.sync()  # the fight starts when the text is on the paper

    def fight_point(self):
        """Next pen position while fighting: a random spot around the monster,
        like the arrow in the dart game."""
        mx, my = self.cell_center(self.target)
        spread = self.cfg.fight_spread * self.cfg.tile_size
        return (mx + self.fight_rng.uniform(-spread, spread), my + self.fight_rng.uniform(-spread, spread))

    def strike(self, x, y):
        """The player hits the button while the pen is at (x, y). Returns HIT or MISS;
        every misses_per_heart-th miss costs a heart and returns HURT or LOST."""
        mx, my = self.cell_center(self.target)
        if math.dist((x, y), (mx, my)) > self.cfg.hit_radius * self.cfg.tile_size:
            m = 0.045 * self.u  # a small cross where the strike went, like the arrows in the dart game
            self._strokes([[(x - m, y - m), (x + m, y + m)], [(x - m, y + m), (x + m, y - m)]])
            self.pen.sync()
            self.misses += 1
            if self.misses < self.cfg.misses_per_heart:
                self.say(f"Missed! ({self.misses}/{self.cfg.misses_per_heart})")
                return MISS
            self.misses = 0
            return self._lose_heart(f"Missed {self.cfg.misses_per_heart} times, the monster strikes back!")
        self.monsters_alive.discard(self.target)
        r = 0.34 * self.u
        self._strokes([[(mx - r, my - r), (mx + r, my + r)], [(mx - r, my + r), (mx + r, my - r)]])
        left = len(self.monsters_alive)
        self.say("The monster is beaten!" + (f" ({left} more somewhere)" if left else ""))
        self._move_pen()
        self.pen.sync()
        return HIT

    def overview_point(self):
        """Where the pen goes to get out of the way, so the whole page can be seen:
        the corner the firmware's dart game uses to show its text."""
        return (self.cfg.xmin + 100, self.cfg.ymax - 600)

    def return_pen(self):
        """Back to the player position, e.g. after the overview."""
        self._move_pen()

    def end_fight(self):
        """Back to the player position after a fight without a hit."""
        self._move_pen()

    # --- state changes (each one adds ink)
    def _open_door(self, e):
        key = self.maze.doors[e]
        self.doors_open.add(e)
        (x1, y1), (x2, y2) = self.cell_center(e[0]), self.cell_center(e[1])
        r = 0.3 * self.u  # a stroke through the door, along the way
        mx, my = (x1 + x2) / 2, (y1 + y2) / 2
        d = math.dist((x1, y1), (x2, y2))
        ux, uy = (x2 - x1) / d, (y2 - y1) / d
        self._polyline([(mx - ux * r, my - uy * r), (mx + ux * r, my + uy * r)])
        sx, sy = self._slot(self.inventory.index(key))
        self._polyline([(sx - 220, sy - 220), (sx + 220, sy + 220)])  # key is used up
        self._show_monsters(e)
        self._move_pen()
        self.say(f"The {ITEM_NAMES[key]} opens the door.")

    def _pick_up(self, cell):
        item = self.items_left.pop(cell)
        x, y = self.cell_center(cell)
        s = 0.3 * self.u
        self._polyline([(x - s, y - s), (x + s, y + s)])  # taken
        self.inventory.append(item)
        sx, sy = self._slot(len(self.inventory) - 1)
        self._strokes(item_strokes(item, sx, sy, 160))
        self.say(f"You found the {ITEM_NAMES[item]}.")

    def _lose_heart(self, how="The monster bites!"):
        self.hearts -= 1
        x = self.heart_x0 + self.hearts * 450
        self._strokes([[(x - 150, self.strip_y - 150), (x + 150, self.strip_y + 150)],
                       [(x - 150, self.strip_y + 150), (x + 150, self.strip_y - 150)]])
        if self.hearts > 0:
            self.say(f"{how} {self.hearts} heart{'s' if self.hearts > 1 else ''} left.")
            self._move_pen()
            self.pen.sync()
            return HURT
        self.over = LOST
        self.say("The monster got you. Game over.")
        self._text(f"GAME OVER  seed {self.cfg.seed}")
        self._move_pen()
        self.pen.sync()
        return LOST

    def _win(self):
        self.over = WON
        x, y = self.cell_center(self.maze.chest)
        s = 0.28 * self.u  # open lid
        self._polyline([(x - s, y + 0.5 * s), (x - 0.6 * s, y + 1.2 * s), (x + 1.2 * s, y + 1.2 * s), (x + s, y + 0.5 * s)])
        secs = int(self.clock() - self.t0)
        self.say(f"You found the treasure in {secs // 60}:{secs % 60:02d}!")
        self._text(f"TREASURE FOUND {secs // 60}:{secs % 60:02d}  seed {self.cfg.seed}")
        self._move_pen()
        self.pen.sync()

    # --- drawing
    def _slot(self, i):
        return (self.box[0] + 325 + i * 650, self.strip_y)

    def _show_monsters(self, cells):
        """Draw the living monsters in these cells that are not drawn yet. True if any."""
        new = [c for c in cells if c in self.monsters_alive and c not in self.monsters_drawn]
        for c in new:
            self.monsters_drawn.add(c)
            self._strokes(monster(*self.cell_center(c), 0.3 * self.u))
        if new and SWORD not in self.inventory:
            self._hint("monster")
        return bool(new)

    def _reveal(self, cell):
        """Draw a cell: its walls and doors, and what lies in it and in the cells around it."""
        self.revealed.add(cell)
        strokes = []
        wall = []  # is edge i a wall that still has to be drawn?
        for i in range(6):
            e = edge(cell, neighbor(cell, i))
            if e in self.maze.doors:
                wall.append(False)
                if e not in self.doors_drawn:
                    self.doors_drawn.add(e)
                    strokes += self._door_strokes(cell, i)
            else:
                wall.append(e not in self.maze.open and e not in self.walls_drawn)
                if wall[-1]:
                    self.walls_drawn.add(e)
        # join consecutive edges into one stroke
        if all(wall):
            strokes.append([self.layout.corner(cell, i % 6) for i in range(7)])
        else:
            for i in range(6):
                if not wall[i] or wall[(i + 5) % 6]:
                    continue  # not the start of a run of edges
                pts = [self.layout.corner(cell, i)]
                j = i
                while wall[j % 6]:
                    pts.append(self.layout.corner(cell, (j + 1) % 6))
                    j += 1
                strokes.append(pts)
        self._strokes(strokes, optimize=True)
        # What lies in this cell and in all six around it shows up now, walls or not.
        # Otherwise a cell whose walls were all drawn from outside looks empty.
        around = [cell] + self.maze.grid_neighbors(cell)
        self._show_things(around)
        self._show_monsters(around)

    def _show_things(self, cells):
        """Draw the items and the chest in these cells, if not drawn yet."""
        for c in cells:
            if c in self.things_drawn:
                continue
            x, y = self.cell_center(c)
            if c in self.items_left:
                self.things_drawn.add(c)
                self._strokes(item_strokes(self.items_left[c], x, y, 0.22 * self.u))
            elif c == self.maze.chest:
                self.things_drawn.add(c)
                self._strokes(chest(x, y, 0.28 * self.u))

    def _door_strokes(self, cell, i):
        """The door on edge i of a cell."""
        a, b = self.layout.corner(cell, i), self.layout.corner(cell, (i + 1) % 6)
        shape = "o" if self.maze.doors[edge(cell, neighbor(cell, i))] == KEY_O else "t"
        return door(a, b, shape)

    def _strokes(self, strokes, optimize=False):
        """Draw polylines; with optimize, in an order that keeps pen-up travel short."""
        if optimize:
            todo, pos, ordered = list(strokes), self.player, []
            while todo:
                def cost(s):
                    return min(math.dist(pos, s[0]), math.dist(pos, s[-1]))
                s = min(todo, key=cost)
                todo.remove(s)
                # only open strokes may be drawn backwards
                if s[0] != s[-1] and math.dist(pos, s[-1]) < math.dist(pos, s[0]):
                    s = s[::-1]
                ordered.append(s)
                pos = s[-1]
            strokes = ordered
        for s in strokes:
            self._polyline(s)

    def _polyline(self, pts):
        (x0, y0), rest = pts[0], pts[1:]
        coords = ",".join(f"{iround(x)},{iround(y)}" for x, y in rest)
        self.pen.send(f"PU{iround(x0)},{iround(y0)};PD{coords};PU;")

    def _text(self, text):
        """The result, in the bottom line of the strip under the hints."""
        # LB ends at ETX (the HPGL default label terminator)
        self.pen.send(f"PU{iround(self.text_x)},{iround(self.box[1] + 20)};LB{text}\x03;")

    def _hint(self, name):
        """Plot a hint text next to the hearts the first time it applies. True if plotted.
        SI sets the character size for this text only; it is not stored in the plotter."""
        if not self.cfg.hints or name in self.hints_shown:
            return False
        self.hints_shown.add(name)
        y = self.box[3] - 120 - list(HINTS).index(name) * 160
        self.pen.send(f"SI{HINT_SIZE[0]},{HINT_SIZE[1]};PU{iround(self.text_x)},{iround(y)};LB{HINTS[name]}\x03;SI;")
        return True

    def _move_pen(self):
        x, y = self.player
        self.pen.send(f"PU{iround(x)},{iround(y)};")


# --- symbols, each a list of polylines around (x, y)

def polygon(shape, x, y, r):
    """'o' = circle (as 10-gon), 't' = triangle. Closed polyline."""
    n, rot = (10, 0) if shape == "o" else (3, math.pi / 2)
    pts = [(x + r * math.cos(rot + 2 * math.pi * i / n), y + r * math.sin(rot + 2 * math.pi * i / n)) for i in range(n)]
    return pts + [pts[0]]


def door(a, b, shape):
    """A door in the wall from a to b: two posts across the wall line with the
    door's shape between them. The shape is the one on the handle of its key."""
    size = math.dist(a, b)
    mx, my = (a[0] + b[0]) / 2, (a[1] + b[1]) / 2
    ux, uy = (b[0] - a[0]) / size, (b[1] - a[1]) / size  # along the wall
    nx, ny = -uy, ux  # across it
    gap, post = 0.30 * size, 0.11 * size
    p1, p2 = (mx - ux * gap, my - uy * gap), (mx + ux * gap, my + uy * gap)
    return [
        [a, p1],
        [(p1[0] - nx * post, p1[1] - ny * post), (p1[0] + nx * post, p1[1] + ny * post)],
        polygon(shape, mx, my, 0.14 * size),
        [(p2[0] - nx * post, p2[1] - ny * post), (p2[0] + nx * post, p2[1] + ny * post)],
        [p2, b],
    ]


def item_strokes(item, x, y, s):
    if item == SWORD:
        return [
            [(x, y - s), (x, y + s)],  # grip and blade
            [(x - 0.45 * s, y - 0.45 * s), (x + 0.45 * s, y - 0.45 * s)],  # crossguard
        ]
    # key: bow in the shape of its door, shaft, two teeth
    r = 0.45 * s
    bx = x - s + r
    return [
        polygon("o" if item == KEY_O else "t", bx, y, r),
        [(bx + (r if item == KEY_O else 0.5 * r), y), (x + s, y), (x + s, y - 0.5 * s)],
        [(x + 0.55 * s, y), (x + 0.55 * s, y - 0.4 * s)],
    ]


def monster(x, y, s):
    """A ghost: round head, zigzag hem, two eyes."""
    head = [(x + s * math.cos(a), y + 0.2 * s + 0.8 * s * math.sin(a)) for a in [math.pi * i / 8 for i in range(9)]]
    hem = [(x - s, y - s), (x - 0.5 * s, y - 0.6 * s), (x, y - s), (x + 0.5 * s, y - 0.6 * s), (x + s, y - s)]
    body = head + hem + [head[0]]
    return [
        body,
        [(x - 0.35 * s, y + 0.15 * s), (x - 0.35 * s, y + 0.5 * s)],
        [(x + 0.35 * s, y + 0.15 * s), (x + 0.35 * s, y + 0.5 * s)],
    ]


def chest(x, y, s):
    return [
        [(x - s, y - 0.8 * s), (x + s, y - 0.8 * s), (x + s, y + 0.5 * s), (x - s, y + 0.5 * s), (x - s, y - 0.8 * s)],
        [(x - s, y), (x + s, y)],  # lid line
        [(x, y), (x, y - 0.35 * s)],  # lock
    ]


def heart(x, y, s):
    return [[(x, y - s), (x - s, y + 0.2 * s), (x - 0.6 * s, y + 0.9 * s), (x, y + 0.4 * s),
             (x + 0.6 * s, y + 0.9 * s), (x + s, y + 0.2 * s), (x, y - s)]]
