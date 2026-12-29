#!/usr/bin/env python3
"""Hex explorer: a maze game on the plotter, played with a gamepad or the keyboard.

Find the keys, open the doors, get the sword, beat the monster, reach the
chest. The maze is drawn hexagon by hexagon as you explore it. When a game is
over the page is ejected and the next game starts by itself on the new page with
a new maze (with --no-eject: after a button press).

The game runs here on the laptop (game logic in hexplore.py). The plotter only
gets HPGL over the PlotterFeeder's WiFi port 1337; after drawing, the client
waits for the plotter (OA;) before the player can move on. If the connection
breaks, it connects again and the same game goes on (see plotter_link.py).

Controls: stick or d-pad / w a s d = move, button 4 / f or space = strike (and
start the next game with --no-eject), button 3 / v held = overview (the pen moves
out of the way), q or Ctrl-C = quit. If something seems to hang: unplug the gamepad and
plug it in again (keyboard: r). That checks the plotter and sets it up again. Walking into a monster with the sword starts
the fight: press the button while the pen is on the monster.

usage:
  explorer_client.py                       # gamepad, game after game
  explorer_client.py --keyboard            # keyboard in the terminal
  explorer_client.py --once                # stop after one game
  explorer_client.py --host harryplotter   # plotter in station mode
  explorer_client.py --seed 42             # first game with this maze
  explorer_client.py --keyboard --dry-run /tmp/walk.hpgl   # no plotter, write HPGL to a file
  explorer_client.py --list                # show gamepad input, no network
  explorer_client.py --manual              # plot the instruction sheet
Works on macOS and Linux. Gamepad: pygame (or pygame-ce), or hidapi for the pads
known to hid_gamepad.py. See the README for setup. Render a dry run with hpgl_preview.py.
"""
import argparse
import os
import random
import select
import sys
import time

import hexplore
import hid_gamepad
import manual
from plotter_link import EventLog, PlotterLink, describe

TICK = 0.06  # seconds per movement step while a direction is held
DEADZONE = 0.5  # stick must be pushed this far to count
KEY_HOLD = 0.3  # keyboard: a key press counts as held this long
FIRE_BUTTON, VIEW_BUTTON = 3, 2  # pygame button numbers of button 4 (strike) and button 3 (overview)
LOG_FILE = os.path.join("~", "hex_explorer.log")  # lost connections and errors, with date and time
FIGHT_TICK = 0.7  # seconds the pen stays on each spot while fighting (dart game: 0.25)

KEY_DIRS = {"w": hexplore.UP, "s": hexplore.DOWN, "a": hexplore.LEFT, "d": hexplore.RIGHT,
            "wd": hexplore.UP_RIGHT, "wa": hexplore.UP_LEFT, "sd": hexplore.DOWN_RIGHT, "sa": hexplore.DOWN_LEFT}


# --- input

def open_gamepad(index):
    os.environ.setdefault("SDL_JOYSTICK_ALLOW_BACKGROUND_EVENTS", "1")
    os.environ.setdefault("PYGAME_HIDE_SUPPORT_PROMPT", "1")
    import pygame

    pygame.init()
    pygame.joystick.init()
    # on macOS gamepads can show up only after a few event pumps
    for _ in range(20):
        if pygame.joystick.get_count() > index:
            break
        pygame.event.pump()
        time.sleep(0.05)
    if pygame.joystick.get_count() <= index:
        sys.exit("No gamepad found. Is it plugged in? Try --list, or play with --keyboard.")
    pad = pygame.joystick.Joystick(index)
    pad.init()
    print(f"Gamepad: {pad.get_name()} ({pad.get_numaxes()} axes, "
          f"{pad.get_numhats()} hats, {pad.get_numbuttons()} buttons)")
    return pygame, pad


def gamepad_key(pygame, pad):
    """Current direction: 'w'/'a'/'s'/'d', a diagonal like 'wd', or 'x'.
    D-pad wins over the stick."""
    pygame.event.pump()
    hx = hy = 0
    if pad.get_numhats() > 0:
        hx, hy = pad.get_hat(0)  # hat y: +1 = up
    if hx == 0 and hy == 0 and pad.get_numaxes() >= 2:
        # many simple pads report the d-pad as axes 0/1; also the left stick
        ax, ay = pad.get_axis(0), -pad.get_axis(1)  # axis y: -1 = up
        hx = (ax >= DEADZONE) - (ax <= -DEADZONE)
        hy = (ay >= DEADZONE) - (ay <= -DEADZONE)
    return (("w" if hy > 0 else "s" if hy < 0 else "") + ("d" if hx > 0 else "a" if hx < 0 else "")) or "x"


def with_fire(direction, fire, view=lambda: False):
    """Combine direction, fire button and overview button into one key function:
    'f' once per fire press, 'v' while the overview button is held, else the direction."""
    held = [False]

    def get_key():
        now = fire()
        pressed, held[0] = now and not held[0], now
        if pressed:
            return "f"
        return "v" if view() else direction()

    return get_key


def after_release(get_key):
    """Ignore what is still held from before, until everything has been let go once."""
    released = [False]

    def fresh_key():
        key = get_key()
        if not released[0] and key != "q":
            released[0] = key == "x"
            return "x"
        return key

    return fresh_key


def open_hid_pad(quiet=False):
    """A pad known to hid_gamepad.py, or None (not connected, hidapi missing, no permission)."""
    found = hid_gamepad.find_pad()
    if not found:
        return None
    vendor, product, name = found
    try:
        pad = hid_gamepad.HidPad(vendor, product)
    except OSError as e:
        if not quiet:
            print(f"Gamepad {name} found over HID but it cannot be opened ({e}). "
                  "On Linux this needs a udev rule, see the README.")
        return None
    print(f"Gamepad (HID): {name} ({vendor:04x}:{product:04x})")
    pad.key()  # flush queued reports
    return pad


def pygame_pad_available(index):
    try:
        os.environ.setdefault("PYGAME_HIDE_SUPPORT_PROMPT", "1")
        import pygame
    except ImportError:
        return False
    pygame.init()
    pygame.joystick.init()
    for _ in range(20):
        if pygame.joystick.get_count() > index:
            return True
        pygame.event.pump()
        time.sleep(0.05)
    return False


class PygamePad:
    """A gamepad over pygame that can be unplugged and plugged in again."""

    def __init__(self, index):
        self.pygame, self.pad = open_gamepad(index)
        self.pygame.event.get()  # forget that the pads present at the start were "added"
        self.added = None  # device index of a pad that was plugged in after ours was lost

    def refresh(self):
        """Take in the current state. True while the pad is connected."""
        pygame = self.pygame
        for e in pygame.event.get():
            if e.type == pygame.JOYDEVICEREMOVED and self.pad and e.instance_id == self.pad.get_instance_id():
                self.pad = None  # pygame's object stays dead, also when the pad comes back
            elif e.type == pygame.JOYDEVICEADDED and self.pad is None:
                self.added = e.device_index
        if self.pad is None and self.added is not None:
            try:
                self.pad = pygame.joystick.Joystick(self.added)
                self.added = None
            except pygame.error:
                pass  # not ready yet, try again next time
        return self.pad is not None

    def key(self):
        return gamepad_key(self.pygame, self.pad)

    def _button(self, number):  # pygame counts from 0
        return self.pad.get_numbuttons() > number and bool(self.pad.get_button(number))

    def fire(self):
        return self._button(FIRE_BUTTON)

    def view(self):
        return self._button(VIEW_BUTTON)


class ReplugHidPad:
    """A pad known to hid_gamepad.py that can be unplugged and plugged in again."""
    search_every = 1.0

    def __init__(self, pad):
        self.pad = pad
        self.next_search = 0.0

    def refresh(self):
        if self.pad:
            try:
                self.pad.read()
            except (OSError, ValueError):  # unplugged
                self.pad.close()
                self.pad = None
        elif time.time() >= self.next_search:
            self.next_search = time.time() + self.search_every
            self.pad = open_hid_pad(quiet=True)
        return self.pad is not None

    def key(self):
        return hid_gamepad.report_key(self.pad.report, self.pad.layout)

    def fire(self):
        return hid_gamepad.report_fire(self.pad.report, self.pad.layout)

    def view(self):
        return hid_gamepad.report_view(self.pad.report, self.pad.layout)


class PadInput:
    """The gamepad for the game. get_key() returns a direction ('w', 'wd', ... 'x'), or 'f' when
    the fire button gets pressed. Without a pad it returns 'x' until one is plugged in again;
    then on_replug() is called. watch() only looks after that, for use while the plotter is busy."""

    def __init__(self, pad, on_replug=lambda: None):
        self.pad, self.on_replug = pad, on_replug
        self.connected = True
        self._key = with_fire(pad.key, pad.fire, pad.view)

    def watch(self):
        was, self.connected = self.connected, self.pad.refresh()
        if was and not self.connected:
            print("\nThe gamepad is gone. Plug it in again, the game goes on then.", flush=True)
        elif self.connected and not was:
            print("\nThe gamepad is back. Checking the plotter, too.", flush=True)
            self.on_replug()
        return self.connected

    def get_key(self):
        return self._key() if self.watch() else "x"


def open_pad_input(index, on_replug=lambda: None):
    """The gamepad as (get_key, watch), see PadInput.

    macOS: SDL (pygame) does not list some simple pads at all, so the pads known to
    hid_gamepad.py are read over HID first. Linux: the kernel's joystick driver handles
    them and pygame needs no extra permissions, so pygame goes first and HID is the fallback."""
    hid_first = sys.platform == "darwin"
    pad = open_hid_pad() if hid_first else None
    if pad is None and (hid_first or pygame_pad_available(index)):
        pad = PygamePad(index)
    else:
        pad = pad or open_hid_pad()
        if pad is None:
            sys.exit("No gamepad found. Is it plugged in? Try --list, or play with --keyboard.")
        pad = ReplugHidPad(pad)
    pad_input = PadInput(pad, on_replug)
    return pad_input.get_key, pad_input.watch


def list_hid_pad(vendor, product, name):
    pad = hid_gamepad.HidPad(vendor, product)
    print(f"Gamepad (HID): {name} ({vendor:04x}:{product:04x})")
    print("Move the d-pad/stick and press buttons, Ctrl-C to stop.")
    last_r, last_d = None, None
    try:
        while True:
            r = pad.read()
            if r != last_r:
                print("report:", r)
                last_r = r
            d = (hid_gamepad.report_key(r, pad.layout), hid_gamepad.report_fire(r, pad.layout))
            if d != last_d:
                print("direction:", d[0], "+ fire" if d[1] else "")
                last_d = d
            time.sleep(0.01)
    except KeyboardInterrupt:
        pass


def list_gamepads(index):
    found = hid_gamepad.find_pad()
    if found and (sys.platform == "darwin" or not pygame_pad_available(index)):
        list_hid_pad(*found)
        return
    pygame, pad = open_gamepad(index)
    print("Move the d-pad/stick and press buttons, Ctrl-C to stop.")
    last = None
    try:
        while True:
            for e in pygame.event.get():
                if e.type == pygame.JOYAXISMOTION and abs(e.value) < 0.2:
                    continue
                if e.type in (pygame.JOYAXISMOTION, pygame.JOYHATMOTION, pygame.JOYBUTTONDOWN):
                    print(pygame.event.event_name(e.type), e.dict)
            d = gamepad_key(pygame, pad)
            if d != last:
                print("direction:", d)
                last = d
            time.sleep(0.01)
    except KeyboardInterrupt:
        pass


class Keyboard:
    """w/a/s/d from the terminal. Terminals only report presses, so a press
    counts as held for KEY_HOLD seconds; key repeat keeps it going."""

    def __init__(self):
        import termios
        import tty

        self.termios = termios
        self.fd = sys.stdin.fileno()
        self.saved = termios.tcgetattr(self.fd)
        tty.setcbreak(self.fd)
        self.key, self.until = "x", 0.0
        self.on_resync = lambda: None  # called when r is pressed

    def restore(self):
        self.termios.tcsetattr(self.fd, self.termios.TCSADRAIN, self.saved)

    def flush(self):
        """Forget keys pressed while the plotter was busy."""
        self.termios.tcflush(self.fd, self.termios.TCIFLUSH)
        self.key = "x"

    def key_now(self):
        while select.select([self.fd], [], [], 0)[0]:
            # not sys.stdin.read(): that hides further keys from select() in its own buffer
            ch = os.read(self.fd, 1).decode("latin-1").lower()
            if not ch:  # the terminal is gone
                return "q"
            if ch in "wasdv":  # v = overview, held like a direction
                self.key, self.until = ch, time.time() + KEY_HOLD
            elif ch == "q":
                return "q"
            elif ch == "r":
                self.on_resync()
            elif ch in "f ":
                self.key = "x"
                return "f"
            else:
                self.key = "x"
        return self.key if time.time() < self.until else "x"

    def quit_on_q(self):
        """While waiting for the plotter: q works like Ctrl-C."""
        if self.key_now() == "q":
            raise KeyboardInterrupt


# --- output

class FilePen:
    """--dry-run: write the HPGL to a file instead of a plotter."""

    def __init__(self, path):
        self.f = open(path, "w")
        self.path = path

    def area(self):
        return None  # keep the default page

    def send(self, hpgl):
        self.f.write(hpgl)
        self.f.flush()

    def sync(self):
        pass

    def request_resync(self):
        pass

    def attend(self):
        pass

    def finish(self, eject, wait=True):
        self.send("PU;SP0;" + ("PG;" if eject else ""))

    def leave(self):
        self.finish(eject=False)

    def close(self):
        self.f.close()


class PlotterPen:
    """The plotter for the game. Lost connections are dealt with in here: a call returns
    when it is done, however long that takes."""

    def __init__(self, host, port, log=None, idle=None, on_resume=None):
        print(f"Connecting to {host}:{port} ...")
        self.mid_line = False  # "plotter drawing ..." is still without its end
        self.link = PlotterLink(host, port, on_wait=self._say, log=log, idle=idle, on_resume=on_resume)

    def _say(self, text):
        print(("\n" if self.mid_line and not text.startswith("\n") else "") + text, flush=True)
        self.mid_line = False

    def area(self):
        """Wait for a page, reset the plotter to its defaults and return the plot area."""
        self._say(f"Plotter: {self.link.hello()}")
        self.link.reset()
        return self.link.hard_clip()

    def send(self, hpgl):
        self.link.send(hpgl)

    def sync(self):
        t = time.time()
        print("  plotter drawing ...", end="", flush=True)
        self.mid_line = True
        self.link.sync()
        print(f"{'' if self.mid_line else '  plotter'} done ({time.time() - t:.1f}s)")
        self.mid_line = False

    def request_resync(self):
        self.link.request_resync()

    def attend(self):
        """Do a requested resync, if there is one: clear the plotter's input and its errors,
        take the pen, go back to where it was and repeat what was not drawn yet."""
        if self.link.attend():
            self._say("Plotter checked, it goes on.")

    def finish(self, eject, wait=True):
        """End of a game: put the pen away, wait until everything is drawn, eject the page.
        With `wait`, return when the next page is ready to be drawn on."""
        self.link.send("PU;SP0;")
        self.link.sync()
        if eject:
            self._say("Ejecting the page.")
            self.link.eject(wait)

    def leave(self):
        """The player quits: put the pen away if the plotter can be reached right now."""
        self._say("Putting the pen away.")
        if not self.link.leave("PU;SP0;"):
            self._say("No connection to the plotter. If the pen is still in the holder, put it away by hand.")

    def close(self):
        self.link.close()


# --- game loop

def play(args):
    """Game after game until the player quits."""
    # input first, so a missing gamepad shows up before anything is plotted
    pens = []  # the open pen, once there is one

    def resync():
        for pen in pens:
            pen.request_resync()

    if args.keyboard:
        kb = Keyboard()
        kb.on_resync = resync
        read_key, flush, idle = kb.key_now, kb.flush, kb.quit_on_q
    else:
        read_key, idle = open_pad_input(args.pad, resync)
        flush, kb = (lambda: None), None

    def session(pen):
        pens.append(pen)

        def get_key():
            key = read_key()
            pen.attend()
            return key

        print("w/a/s/d = move, f or space = strike, hold v = overview, q = quit." if kb else
              "Stick or D-pad = move, button 4 = strike, hold button 3 = overview, Ctrl-C = quit.")
        seed = args.seed
        games = 0
        while True:
            cfg = hexplore.Config(seed=seed if seed is not None else random.getrandbits(32))
            seed = None  # --seed is for the first game only
            area = pen.area()
            if area:
                cfg.xmin, cfg.ymin, cfg.xmax, cfg.ymax = area
            games += 1
            print(f"\nGame {games}: seed {cfg.seed}, area {cfg.xmin:.0f},{cfg.ymin:.0f} - {cfg.xmax:.0f},{cfg.ymax:.0f}")
            over = play_one(cfg, pen, get_key, flush)
            if not over:
                pen.leave()
                return
            pen.finish(eject=not args.no_eject, wait=not args.once)
            if args.once:
                return
            if args.no_eject:  # starting by itself would draw on the old page
                print("\nPut in a new page. Press " + ("f or space" if kb else "button 4") + " for the next game, "
                      + ("q" if kb else "Ctrl-C") + " to quit.")
                flush()
                if not wait_for_start(get_key):
                    return
            else:
                print("\nThe next game starts on the new page.")

    try:
        run_with_pen(args, session, idle=idle, on_resume=flush)
    finally:
        if kb:
            kb.restore()


def run_with_pen(args, job, idle=None, on_resume=None):
    """Open the plotter (or the --dry-run file), do job(pen) and leave the plotter tidy,
    also after Ctrl-C and after an error."""
    log = EventLog(os.path.expanduser(args.log))
    pen = None
    try:
        try:
            if args.dry_run:
                print(f"Dry run, writing HPGL to {args.dry_run}")
                pen = FilePen(args.dry_run)
            else:
                print(f"Lost connections and errors are logged in {log.path}")
                pen = PlotterPen(args.host, args.port, log=log, idle=idle, on_resume=on_resume)
            job(pen)
        except KeyboardInterrupt:
            print()
            if pen:
                pen.leave()
        except Exception as e:
            log(f"stopped by an error: {describe(e)}", e)
            print(f"\nThe program stopped because of an error: {describe(e)}\nDetails are in {log.path}")
            if pen:
                pen.leave()
            sys.exit(1)
    except KeyboardInterrupt:  # pressed again while putting the pen away
        print()
    finally:
        if pen:
            pen.close()


def plot_manual(args):
    """--manual: plot the instruction sheet instead of playing."""
    def job(pen):
        area = pen.area() or (0, 0, 10870, 7600)
        print("Plotting the instructions ...")
        manual.plot_manual(pen, area)
        pen.finish(eject=not args.no_eject, wait=False)

    run_with_pen(args, job)


def wait_for_start(get_key):
    """Wait for the fire button. False if the player quits instead."""
    while True:
        key = get_key()
        if key == "f":
            return True
        if key == "q":
            return False
        time.sleep(0.02)


def play_one(cfg, pen, get_key, flush):
    """One game. Returns hexplore.WON, hexplore.LOST, or None if the player quit."""
    game = hexplore.Game(cfg, pen)
    get_key = after_release(get_key)  # keys still held from the last game do not count

    def tell():
        for m in game.messages:
            print(">", m)
        game.messages.clear()

    try:
        game.start()
        flush()
        print("Ready. Find the keys, the sword and the treasure chest.")
        next_tick = time.time()
        viewing = False
        while not game.over:
            key = get_key()
            if key == "q":
                break
            if (key == "v") != viewing:  # overview button pressed or let go
                viewing = not viewing
                if viewing:
                    x, y = game.overview_point()
                    pen.send(f"PU{hexplore.iround(x)},{hexplore.iround(y)};")
                else:
                    game.return_pen()
                    next_tick = time.time()
            if viewing:
                time.sleep(0.02)
                continue
            if key == "f":
                if game.can_fight():
                    fight(game, pen, get_key)
                    flush()
                    next_tick = time.time()
                tell()
                continue
            r = game.step(KEY_DIRS.get(key))
            tell()
            if r == hexplore.FIGHT:  # walked into a monster with the sword
                fight(game, pen, get_key)
                tell()
            if r in (hexplore.NEW_TILE, hexplore.HURT, hexplore.FIGHT):
                flush()
                next_tick = time.time()
            # after a long wait (lost connection) go on at normal speed, do not catch up
            next_tick = max(next_tick + TICK, time.time() - TICK)
            time.sleep(max(0.0, next_tick - time.time()))
    finally:
        print(f"Seed {cfg.seed} (replay with --seed {cfg.seed}).")
    return game.over


def fight(game, pen, get_key):
    """The pen jumps around the monster; the button strikes where the pen is."""
    print("> Fight! Hit the button while the pen is on the monster. Move to step back.")
    released = False  # the direction that started the fight is still held: ignore it until let go
    while True:
        x, y = game.fight_point()
        pen.send(f"PU{hexplore.iround(x)},{hexplore.iround(y)};")
        until = time.time() + FIGHT_TICK
        while True:
            key = get_key()
            if key == "f":
                r = game.strike(x, y)
                for m in game.messages:
                    print(">", m)
                game.messages.clear()
                if r in (hexplore.HIT, hexplore.LOST):
                    return
                break  # next spot right away
            if key == "x":
                released = True
            elif key == "v":
                pass  # no overview in the middle of a fight
            elif released or key == "q":
                game.end_fight()
                print("> You step back.")
                return
            if time.time() >= until:
                break
            time.sleep(0.01)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--host", default="192.168.4.1", help="plotter address (default: AP mode IP)")
    ap.add_argument("--port", type=int, default=1337)
    ap.add_argument("--pad", type=int, default=0, help="gamepad index")
    ap.add_argument("--keyboard", action="store_true", help="use w/a/s/d in the terminal")
    ap.add_argument("--seed", type=int, help="maze seed for the first game (default: random)")
    ap.add_argument("--once", action="store_true", help="stop after one game instead of starting the next")
    ap.add_argument("--dry-run", metavar="FILE", help="no plotter: write the HPGL to FILE")
    ap.add_argument("--no-eject", action="store_true", help="keep the page in the plotter when the game ends")
    ap.add_argument("--manual", action="store_true",
                    help="plot the instruction sheet (English) instead of playing; no gamepad needed")
    ap.add_argument("--log", metavar="FILE", default=LOG_FILE,
                    help="where lost connections and errors are written (default: %(default)s)")
    ap.add_argument("--list", action="store_true", help="show gamepad input, do not connect")
    args = ap.parse_args()
    if args.list:
        list_gamepads(args.pad)
    elif args.manual:
        plot_manual(args)
    else:
        play(args)


if __name__ == "__main__":
    main()
