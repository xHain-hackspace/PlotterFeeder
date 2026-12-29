"""Tests for the connection to the plotter and for game after game, against an
imitated ESP32 and plotter (fake_plotter.py) that lose the connection in all kinds of places.
"""
import contextlib
import io
import os
import random
import re
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
SRC = os.path.join(HERE, "..", "..", "src")
sys.path[:0] = [HERE, SRC]

import explorer_client as ec  # noqa: E402
import hexplore  # noqa: E402
import manual  # noqa: E402
import plotter_link  # noqa: E402
from fake_plotter import FakeESP, FakePlotter  # noqa: E402
from plotter_link import AREA_REPLY, EventLog, PlotterLink, status_problems  # noqa: E402
from test_hexplore import A4, RecordingPen, play_through  # noqa: E402

FAST = dict(silent_after=0.4, check_every=0.1, reply_timeout=0.3, poll_every=0.01, connect_timeout=1.0, retry_pause=0.02, remind_every=0.5,
            status_pause=0.05, page_timeout=1.0)


class Hang(Exception):
    pass


class LinkTest(unittest.TestCase):
    def setUp(self):
        self.msgs, self.logged = [], []
        for name, value in FAST.items():
            p = mock.patch.object(PlotterLink, name, value)
            p.start()
            self.addCleanup(p.stop)
        self.deadline = time.time() + 40
        self.addCleanup(FakeESP.close_all)

    def idle(self):
        if time.time() > self.deadline:
            raise Hang("still waiting: " + " | ".join(self.msgs[-5:]))

    def link(self, esp, **kw):
        kw.setdefault("idle", self.idle)
        link = PlotterLink("127.0.0.1", esp.port, on_wait=self.msgs.append,
                           log=lambda text, error=None: self.logged.append(text), **kw)
        self.addCleanup(link.close)
        return link

    def pen(self, esp):
        """The game's pen on a link that is ready to draw."""
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            pen = ec.PlotterPen("127.0.0.1", esp.port, idle=self.idle,
                                log=lambda text, error=None: self.logged.append(text))
            self.assertEqual(pen.area(), (0, 0, 10870, 7600))
        self.addCleanup(pen.close)
        return pen

    def said(self, text):
        self.assertTrue(any(text in m for m in self.msgs), self.msgs)


class Link(LinkTest):
    def test_replies_sync_and_acks(self):
        esp = FakeESP(FakePlotter(times={"OA": 0.2}))
        link = self.link(esp)
        self.assertEqual(link.hello(), "7550A")
        self.assertEqual(link.hard_clip(), (0, 0, 10870, 7600))
        link.send("PU100,100;")
        t = time.time()
        self.assertEqual(link.sync(), "1,2,0")
        self.assertGreaterEqual(time.time() - t, 0.15)
        self.assertGreaterEqual(link.acks, 3)
        self.assertEqual(esp.connections, 1)

    def test_status_problems(self):
        self.assertEqual(status_problems(15), [])
        self.assertEqual(status_problems(65), ["cover is open, close it"])
        self.assertIn("no paper loaded", status_problems(33))

    def test_slow_reset_is_waited_for(self):
        esp = FakeESP(FakePlotter(times={"IN": 1.5}))
        link = self.link(esp)
        link.hello()
        link.reset()
        self.assertEqual(link.hard_clip(), (0, 0, 10870, 7600))
        self.assertEqual(esp.connections, 1)

    def test_other_replies_are_not_taken_for_the_plot_area(self):
        esp = FakeESP()
        link = self.link(esp)
        link.hello()
        for late in (b"7550A\r", b"15\r", b"1,2,0\r"):
            esp.plotter.reply(late)
        self.assertEqual(link.hard_clip(), (0, 0, 10870, 7600))

    def test_cover_and_paper_are_no_lost_connection(self):
        plotter = FakePlotter()
        plotter.cover_open = True
        esp = FakeESP(plotter)
        link = self.link(esp)
        threading.Timer(1.5, setattr, (plotter, "cover_open", False)).start()
        self.assertEqual(link.hello(), "7550A")  # waited for longer than silent_after
        self.said("cover is open")
        plotter.no_paper = True
        threading.Timer(1.5, plotter.load_paper).start()
        link.send("PU1,1;")
        link.sync()
        self.said("no paper loaded")
        self.assertEqual((esp.connections, self.logged), (1, []))

    def test_more_than_the_plotter_can_hold_with_the_cover_open(self):
        """The plotter's buffer never fills up, so ESC.O gets through and tells the reason."""
        plotter = FakePlotter()
        esp = FakeESP(plotter)
        link = self.link(esp)
        link.hello()
        plotter.cover_open = True
        threading.Timer(1.5, setattr, (plotter, "cover_open", False)).start()
        cmds = [f"PU{i},0;PD{i},100;PU;" for i in range(300)]
        for c in cmds:
            link.send(c)
        link.sync()
        self.said("cover is open")
        self.assertLess(plotter.peak, 1024 - 80)
        self.assertEqual(plotter.pages[0], "".join(cmds).split(";")[:-1])
        self.assertEqual((esp.connections, self.logged), (1, []))

    def test_long_drawing_is_no_lost_connection(self):
        plotter = FakePlotter(times={"PD": 1.5})
        esp = FakeESP(plotter)
        link = self.link(esp)
        link.hello()
        link.send("PU0,0;PD5000,5000;PU;")
        link.sync()
        self.assertEqual((esp.connections, self.logged), (1, []))

    def test_a_lost_reply_is_asked_for_again(self):
        esp = FakeESP()
        link = self.link(esp)
        link.hello()
        esp.plotter.lose_replies = 1
        link.send("PU1,1;PD2,2;PU;")
        link.sync()
        self.assertEqual(esp.connections, 1)
        self.assertIn("PD2,2", esp.plotter.pages[0])

    def test_plotter_without_answer_is_reported(self):
        esp = FakeESP()
        esp.plotter.dead = True
        threading.Timer(1.5, setattr, (esp.plotter, "dead", False)).start()
        link = self.link(esp)
        link.hello()
        self.said("the plotter does not")

    def test_cut_off_label_of_an_earlier_client(self):
        esp = FakeESP()
        esp.plotter.feed(b"PU1,1;LBhalf a la")
        link = self.link(esp)
        self.assertEqual(link.hello(), "7550A")
        self.assertEqual([c for c in esp.plotter.executed if c.startswith("LB")], [])


class PlotterErrors(LinkTest):
    def test_queries_never_overlap(self):
        """Drawings of all lengths, also as long as the time between two checks."""
        plotter = FakePlotter()
        link = self.link(FakeESP(plotter))
        link.hello()
        for i in range(60):
            plotter.times["PD"] = 0.005 * i
            link.send(f"PU1,1;PD{i},2;PU;")
            link.sync()
        for i in range(400):
            link.send(f"PU{i},{i};")
            time.sleep(0.004)
        link.sync()
        self.assertEqual((plotter.io_errors, self.logged), ([], []))

    def test_moves_are_confirmed_in_passing(self):
        link = self.link(FakeESP())
        link.hello()
        with mock.patch.object(link, "_drain", lambda: self.fail("the player had to wait")):
            for i in range(300):
                link.send(f"PU{i},{i};")
                time.sleep(0.01)

    def damaged_once(self, cmd, damaged):
        """What is on the page if `cmd` arrives as `damaged` the first time."""
        plotter = FakePlotter()
        link = self.link(FakeESP(plotter))
        link.hello()
        link.send("SP1;")
        link.sync()
        todo = [1]

        def garble(data):
            if cmd in data and todo:
                todo.pop()
                return data.replace(cmd, damaged)
            return data
        plotter.garble = garble
        link.send("PU5,5;PD66,66;PU;")
        link.sync()
        self.assertEqual(todo, [])
        self.assertIn("PD66,66", plotter.pages[0])
        return link

    def test_damaged_line_is_drawn_again(self):
        self.damaged_once(b"PD66", b"PD\x7f6")
        self.said("drawing it again")
        self.assertIn("I/O error 15, HPGL error 1", self.logged[0])

    def test_damaged_query_is_asked_again(self):
        self.damaged_once(b"OA;", b"\x7fA;")

    def test_an_error_that_stays_does_not_stop_the_game(self):
        plotter = FakePlotter()
        link = self.link(FakeESP(plotter))
        link.hello()
        plotter.garble = lambda data: data.replace(b"PD66", b"PD\x7f6")
        link.send("PU5,5;PD66,66;PU;")
        link.sync()
        self.said("still reports errors")

    def test_reply_error_alone_draws_nothing_twice(self):
        plotter = FakePlotter()
        link = self.link(FakeESP(plotter))
        link.hello()
        plotter.io_error = 10  # e.g. from the buttons on the ESP32
        link.send("PU5,5;PD6,6;PU;")
        link.sync()
        self.assertEqual(plotter.pages[0].count("PD6,6"), 1)

    def test_resync_ends_a_hanging_wait(self):
        plotter = FakePlotter()
        link = self.link(FakeESP(plotter))
        link.hello()
        link.send("SP1;PU7,7;")
        link.sync()
        plotter.lose_replies = 1
        link.reply_timeout = 60  # it would wait this long
        threading.Timer(0.3, link.request_resync).start()
        t = time.time()
        link.send("PU5,5;PD6,6;PU;")
        link.sync()
        self.assertLess(time.time() - t, 3)
        self.assertEqual(plotter.pages[0][-6:], ["PU", "SP1", "PU7,7", "PU5,5", "PD6,6", "PU"])

    def test_resync_brings_back_pen_and_position(self):
        plotter = FakePlotter()
        link = self.link(FakeESP(plotter))
        link.hello()
        link.send("SP1;PU7,7;")
        link.sync()
        self.assertFalse(link.attend())
        plotter.feed(b"PU9,9;SP2;LBnoise")  # not from us
        plotter.hpgl_error = 1
        link.request_resync()
        self.assertTrue(link.attend())
        self.assertEqual(plotter.pages[0][-3:], ["PU", "SP1", "PU7,7"])
        self.assertEqual(plotter.hpgl_error, 0)


class LostConnection(LinkTest):
    def reconnects(self, prepare, after=None, drawn=("PU5,5", "PD6,6", "PU")):
        """A line is drawn although `prepare(esp, link)` ends the connection."""
        esp = FakeESP()
        link = self.link(esp)
        link.hello()
        link.send("SP1;")
        link.sync()
        before = esp.connections
        prepare(esp, link)
        link.send("PU5,5;PD6,6;PU;")
        link.sync()
        page = esp.plotter.pages[0]
        self.assertEqual(tuple(page[-len(drawn):]), drawn)
        self.assertGreater(esp.connections, before)
        self.assertTrue(self.logged[0].startswith("connection lost"), self.logged)
        self.said("Connection to the plotter lost")
        self.said("Connected again")
        self.assertNotIn("PG", esp.plotter.executed)
        self.assertNotIn("IN", esp.plotter.executed)
        self.assertIn("SP1", page)
        return esp, link

    def test_reset_while_idle(self):
        def prepare(esp, link):
            esp.drop.set()
            time.sleep(0.1)
        self.reconnects(prepare)

    def test_broken_pipe_on_send(self):
        def prepare(esp, link):
            esp.mute = True  # so that the send is the first to notice
            time.sleep(0.1)
            link.conn.sock.shutdown(socket.SHUT_WR)

            def restart():
                esp.drop.set()
                esp.mute = False
            threading.Timer(0.2, restart).start()
        self.reconnects(prepare)
        self.assertIn("BrokenPipeError", self.logged[0])

    def test_silent_connection(self):
        def prepare(esp, link):
            esp.mute = True

            def restart():
                esp.drop.set()
                esp.mute = False
            threading.Timer(1.5, restart).start()
        t = time.time()
        self.reconnects(prepare)
        self.assertIn("no answer from the ESP32", self.logged[0])
        self.said("press its reset button")
        self.assertLess(time.time() - t, 8)

    def test_restart_takes_a_while(self):
        def prepare(esp, link):
            esp.stop()
            threading.Timer(1.2, esp.start).start()
        self.reconnects(prepare)
        self.said("cannot reach")
        self.said("press button 2")

    def test_while_waiting_for_the_pen(self):
        plotter = FakePlotter(times={"PD": 0.4})
        esp = FakeESP(plotter)
        link = self.link(esp)
        link.hello()
        link.send("SP1;PU5,5;PD6,6;PU;")
        threading.Timer(0.2, esp.drop.set).start()
        link.sync()
        self.assertGreaterEqual(esp.connections, 2)
        self.assertIn("PD6,6", plotter.pages[0])
        self.assertEqual(link.journal, [])

    def test_cut_off_label_and_line(self):
        """Half a label does not swallow what follows; half a number does not draw a wrong line."""
        for whole, part in (("SI0.2,0.3;PU1,1;LBhello world\x03;SI;", b"hello"), ("PU1,1;PD1200,3400;PU;", b"PD1200,34")):
            with self.subTest(part):
                cuts = [part]

                def cut(data, plotter, esp):
                    if cuts and cuts[0] in data:
                        return data.index(cuts[0]) + len(cuts.pop())
                esp = FakeESP(cut=cut)
                link = self.link(esp)
                link.hello()
                link.send("SP1;")
                link.sync()
                link.send(whole)
                link.sync()
                self.assertEqual(esp.connections, 2)
                expected = [c.rstrip("\x03") for c in whole.split(";")[:-1]]
                page = [c for c in esp.plotter.pages[0] if c != "SP1"]
                self.assertEqual(page[-len(expected):], expected)
                self.assertEqual(set(page), set(expected) | {"PU"})

    def test_unconfirmed_data_stays_small_while_walking(self):
        esp = FakeESP()
        link = self.link(esp)
        link.hello()
        for i in range(500):
            link.send(f"PU{i},{i};")
            self.assertLessEqual(sum(map(len, link.journal)), plotter_link.WINDOW)

    def test_ctrl_c_without_connection(self):
        esp = FakeESP()
        link = self.link(esp)
        link.hello()
        esp.stop()

        def ctrl_c():
            if link.conn is None:
                raise KeyboardInterrupt
        link.idle = ctrl_c
        with self.assertRaises(KeyboardInterrupt):
            link.send("PU1,1;")
            link.sync()
        t = time.time()
        self.assertFalse(link.leave("PU;SP0;"))
        self.assertLess(time.time() - t, 0.5)

    def test_leave_does_not_wait_for_the_plotter(self):
        esp = FakeESP()
        link = self.link(esp)
        link.hello()
        esp.plotter.cover_open = True
        t = time.time()
        self.assertTrue(link.leave("PU;SP0;"))
        self.assertLess(time.time() - t, 1)
        link.close()
        esp.plotter.cover_open = False
        time.sleep(0.05)
        self.assertEqual(esp.plotter.executed[-1], "SP0")


class WholeGame(LinkTest):
    """Played over a bad connection, the page ends up with exactly the drawing of a good one."""

    def play(self, pen, seed=4):
        game = hexplore.Game(hexplore.Config(seed=seed, **A4), pen, clock=lambda: 0)
        game.start()
        game.fight_rng.seed(1)
        self.assertEqual(play_through(game), hexplore.WON)

    @staticmethod
    def ink(cmds):
        """Lines and labels with the place they start at."""
        out, at = set(), None
        for c in cmds:
            if re.fullmatch(r"PU-?\d+,-?\d+", c):
                at = c
            elif c[:2] in ("PD", "LB"):
                out.add((at, c))
        return out

    def expected(self):
        ref = RecordingPen()
        self.play(ref)
        return self.ink([c.lstrip("\x03") for c in re.split(r"[;\x03]+", ref.all())])

    def check(self, cut, at_least, plotter=None):
        esp = FakeESP(plotter, cut)
        pen = self.pen(esp)
        with contextlib.redirect_stdout(io.StringIO()):
            self.play(pen)
            pen.finish(eject=True)
        self.assertGreaterEqual(esp.connections, at_least)
        self.assertEqual(len(esp.plotter.pages), 2)
        self.assertEqual(self.ink(esp.plotter.pages[0]), self.expected())
        self.assertEqual(self.ink(esp.plotter.pages[1]), set())
        self.assertEqual(esp.plotter.executed.count("IN"), 1)
        self.assertEqual(esp.plotter.pages[0][-1], "SP0")

    def test_good_connection(self):
        plotter = FakePlotter()
        self.check(None, 1, plotter)
        self.assertEqual((plotter.io_errors, self.logged), ([], []))

    def test_cut_at_random_places(self):
        for seed in range(4):
            with self.subTest(seed):
                rng = random.Random(seed)
                started = []

                def cut(data, plotter, esp):
                    started.append(b"SP1" in data)
                    if any(started) and rng.random() < 0.06:
                        return rng.randint(0, len(data))
                self.check(cut, 5)

    def test_damaged_at_random_places(self):
        """Everything ends up on the page. Damaged lines may be there in addition."""
        for seed in range(2):
            with self.subTest(seed):
                rng = random.Random(seed)
                plotter = FakePlotter()
                esp = FakeESP(plotter)
                pen = self.pen(esp)
                plotter.garble = lambda data: bytes(0x7f if rng.random() < 0.0015 else b for b in data)
                with contextlib.redirect_stdout(io.StringIO()):
                    self.play(pen)
                    pen.finish(eject=False)
                self.assertIn(15, plotter.io_errors)
                self.assertEqual(self.expected() - self.ink(plotter.pages[0]), set())

    def test_cut_in_every_label(self):
        seen = set()

        def cut(data, plotter, esp):
            m = re.search(rb"LB[A-Z][^\x03]{3}", data)
            if m and m.group() not in seen:
                seen.add(m.group())
                return m.end()
        self.check(cut, 3)

    def test_cut_during_the_page_change(self):
        for when in ("before", "after"):
            with self.subTest(when):
                done = []

                def cut(data, plotter, esp):
                    if b"PG;" in data and not done:
                        done.append(1)
                        return 0 if when == "before" else data.index(b"PG;") + 3
                self.check(cut, 2, FakePlotter(times={"PG": 0.3}))

    def test_fight_goes_on(self):
        esp = FakeESP()
        pen = self.pen(esp)
        cfg = hexplore.Config(seed=4, **A4)
        game = hexplore.Game(cfg, pen)
        polls = []

        def get_key():
            polls.append(1)
            if len(polls) == 5:
                esp.drop.set()
            return "f" if len(polls) > 60 else "x"
        with contextlib.redirect_stdout(io.StringIO()), mock.patch.object(ec, "FIGHT_TICK", 0.05):
            game.start()
            game.target = game.maze.monsters[0] if isinstance(game.maze.monsters, list) else sorted(game.maze.monsters)[0]
            with mock.patch.object(game, "fight_point", lambda: game.cell_center(game.target)):
                ec.fight(game, pen, get_key)
        self.assertNotIn(game.target, game.monsters_alive)
        self.assertEqual(esp.connections, 2)

    def test_manual(self):
        ref = RecordingPen()
        manual.plot_manual(ref, (0, 0, 10870, 7600))
        rng = random.Random(1)
        esp = FakeESP(cut=lambda d, p, e: rng.randint(0, len(d)) if b"P" in d and rng.random() < 0.1 else None)
        pen = self.pen(esp)
        with contextlib.redirect_stdout(io.StringIO()):
            manual.plot_manual(pen, (0, 0, 10870, 7600))
            pen.finish(eject=False)
        self.assertGreater(esp.connections, 3)
        self.assertEqual(self.ink(esp.plotter.pages[0]),
                         self.ink([c.lstrip("\x03") for c in re.split(r"[;\x03]+", ref.all())]))


class Eject(LinkTest):
    def test_waits_until_the_next_page_is_there(self):
        for early in (False, True):
            with self.subTest(early_reply=early):
                plotter = FakePlotter(times={"PG": 0.8})
                plotter.early_reply = early
                link = self.link(FakeESP(plotter))
                link.hello()
                link.send("PU1,1;PD2,2;PU;")
                link.eject()
                self.assertEqual(len(plotter.pages), 2)
                self.assertFalse(plotter.dirty)

    def test_empty_tray_waits_for_paper(self):
        plotter = FakePlotter()
        plotter.tray = 0
        link = self.link(FakeESP(plotter))
        link.hello()
        link.send("PU1,1;PD2,2;PU;")
        threading.Timer(1.5, plotter.load_paper).start()
        t = time.time()
        link.eject()
        self.assertGreater(time.time() - t, 1.2)
        self.said("no paper loaded")
        self.assertEqual(plotter.executed.count("PG"), 1)

    def test_without_wait_the_page_feed_is_only_handed_on(self):
        plotter = FakePlotter(times={"PG": 2.0})
        link = self.link(FakeESP(plotter))
        link.hello()
        link.send("PU1,1;PD2,2;PU;")
        t = time.time()
        link.eject(wait=False)
        self.assertLess(time.time() - t, 1.5)


class GameAfterGame(LinkTest):
    def run_play(self, argv, results, keys=lambda: "x", esp=None):
        """ec.play() with games that draw one line. Returns the output."""
        esp = esp or FakeESP(FakePlotter(times={"PG": 0.4}))
        self.clean_at_start = []
        results = iter(results)

        def play_one(cfg, pen, get_key, flush):
            result = next(results)
            self.clean_at_start.append(not esp.plotter.dirty)
            pen.send("SP1;")
            pen.send(f"PU1,1;PD{len(self.clean_at_start)},2;PU;")
            pen.sync()
            if isinstance(result, BaseException):
                raise result
            return result

        with tempfile.TemporaryDirectory() as tmp:
            argv = ["x", "--host", "127.0.0.1", "--port", str(esp.port), "--log", os.path.join(tmp, "log")] + argv
            out = io.StringIO()
            with mock.patch.object(sys, "argv", argv), mock.patch.object(ec, "play_one", play_one), \
                    mock.patch.object(ec, "open_pad_input", lambda i, on_replug: (keys, lambda: None)), contextlib.redirect_stdout(out):
                try:
                    ec.main()
                except SystemExit as e:
                    out.write(f"exit {e.code}")
            esp.plotter.settle()
            if os.path.exists(argv[6]):
                with open(argv[6]) as f:
                    self.log_text = f.read()
        self.plotter = esp.plotter
        return out.getvalue()

    def test_next_game_starts_by_itself_on_a_new_page(self):
        def no_keys():
            self.fail("waited for a button")
        self.run_play([], [hexplore.WON, hexplore.LOST, None], no_keys)
        self.assertEqual(self.clean_at_start, [True, True, True])
        self.assertEqual([[c for c in p if c[:2] == "PD"] for p in self.plotter.pages], [["PD1,2"], ["PD2,2"], ["PD3,2"]])
        self.assertEqual(self.plotter.executed[-1], "SP0")

    def test_no_eject_waits_for_the_button(self):
        keys = iter(["x"] * 5 + ["f"])
        self.run_play(["--no-eject"], [hexplore.WON, None], lambda: next(keys))
        self.assertEqual(len(self.clean_at_start), 2)
        self.assertIsNone(next(keys, None))
        self.assertNotIn("PG", self.plotter.executed)

    def test_once(self):
        self.run_play(["--once"], [hexplore.WON])
        self.assertEqual(self.plotter.executed.count("PG"), 1)

    def test_ctrl_c_puts_the_pen_away_and_keeps_the_page(self):
        self.run_play([], [KeyboardInterrupt()])
        self.assertEqual(self.plotter.executed[-1], "SP0")
        self.assertNotIn("PG", self.plotter.executed)

    def test_an_error_is_explained_and_logged(self):
        out = self.run_play([], [OSError("gamepad gone")])
        self.assertIn("The program stopped because of an error: OSError: gamepad gone", out)
        self.assertIn("exit 1", out)
        self.assertNotIn("Traceback", out)
        self.assertIn("Traceback", self.log_text)
        self.assertRegex(self.log_text, r"^\d{4}-\d\d-\d\d \d\d:\d\d:\d\d stopped by an error")
        self.assertEqual(self.plotter.executed[-1], "SP0")

    def test_connection_lost_between_two_games(self):
        cuts = []

        def cut(data, plotter, esp):
            if b"IN;" in data and len(plotter.pages) == 2 and not cuts:
                cuts.append(1)
                return 0
        self.run_play([], [hexplore.WON, None], esp=FakeESP(cut=cut))
        self.assertEqual(cuts, [1])
        self.assertIn("connection lost", self.log_text)
        self.assertEqual(len(self.plotter.pages), 2)

    def play_one(self, keys, esp):
        """The real game loop with these keys, then q. Returns the pen moves after the start."""
        pen = self.pen(esp)
        keys = iter(keys)
        with contextlib.redirect_stdout(io.StringIO()), mock.patch.object(ec, "TICK", 0.002):
            ec.play_one(hexplore.Config(seed=4, **A4), pen, lambda: next(keys, "q"), lambda: None)
            pen.link.sync()
        page = esp.plotter.pages[0]
        last_ink = max(i for i, c in enumerate(page) if c[:2] in ("PD", "LB"))
        return [c for c in page[last_ink + 1:] if c != "PU"]

    def test_a_direction_still_held_does_not_move_the_new_game(self):
        self.assertEqual(len(self.play_one(["w"] * 3, FakeESP())), 1)  # only to the start
        self.assertEqual(len(self.play_one(["w"] * 3 + ["x"] + ["w"] * 3, FakeESP())), 4)

    def test_walking_goes_on_where_it_was_after_a_lost_connection(self):
        good = self.play_one(["x"] + ["w"] * 3, FakeESP())
        esp = FakeESP()
        keys = ["x", "w", "w", "w"]

        def broken():
            for i, key in enumerate(keys):
                if i == 2:
                    esp.drop.set()
                yield key
        self.assertEqual(self.play_one(broken(), esp)[-1], good[-1])
        self.assertGreaterEqual(esp.connections, 2)

    def test_keys_held_from_the_last_game_are_ignored(self):
        keys = iter(["f", "wd", "v", "w", "x", "w", "f"])
        get_key = ec.after_release(lambda: next(keys))
        self.assertEqual([get_key() for _ in range(7)], ["x", "x", "x", "x", "x", "w", "f"])
        self.assertEqual(ec.after_release(lambda: "q")(), "q")


class FakePad:
    """Stands for PygamePad and ReplugHidPad."""

    def __init__(self):
        self.there, self.fires, self.held = True, False, "w"

    def refresh(self):
        return self.there

    def key(self):
        return self.held

    def fire(self):
        return self.fires

    def view(self):
        return False


class Replug(LinkTest):
    def test_pad_input(self):
        pad, calls = FakePad(), []
        p = ec.PadInput(pad, lambda: calls.append(1))
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(p.get_key(), "w")
            pad.there = False
            self.assertEqual([p.get_key(), p.get_key()], ["x", "x"])
            self.assertEqual(calls, [])
            pad.there, pad.fires = True, True
            self.assertEqual([p.get_key(), p.get_key()], ["f", "w"])
        self.assertEqual(calls, [1])
        self.assertEqual(out.getvalue().count("gone"), 1)

    def test_pygame_pad(self):
        os.environ.setdefault("SDL_VIDEODRIVER", "dummy")
        try:
            import pygame
        except ImportError:
            self.skipTest("no pygame")
        pygame.init()

        class Joystick:
            def __init__(self, index):
                if index == 9:
                    raise pygame.error("not ready")
                self.index = index

            def get_instance_id(self):
                return 100 + self.index
        post = lambda kind, **kw: pygame.event.post(pygame.event.Event(kind, **kw))  # noqa: E731
        with mock.patch.object(ec, "open_gamepad", lambda i: (pygame, Joystick(i))), \
                mock.patch.object(pygame.joystick, "Joystick", Joystick):
            pad = ec.PygamePad(0)
            post(pygame.JOYDEVICEREMOVED, instance_id=555)  # another one
            self.assertTrue(pad.refresh())
            post(pygame.JOYDEVICEREMOVED, instance_id=100)
            self.assertFalse(pad.refresh())
            post(pygame.JOYDEVICEADDED, device_index=9)
            self.assertFalse(pad.refresh())
            post(pygame.JOYDEVICEADDED, device_index=1)
            self.assertTrue(pad.refresh())
            self.assertEqual(pad.pad.get_instance_id(), 101)

    def test_hid_pad(self):
        class Dead:
            def read(self):
                raise OSError("read error")

            def close(self):
                pass
        new = mock.Mock()
        found = [None, new]
        with mock.patch.object(ec, "open_hid_pad", lambda quiet: found.pop(0)):
            pad = ec.ReplugHidPad(Dead())
            pad.search_every = 0
            self.assertEqual([pad.refresh() for _ in range(3)], [False, False, True])
        self.assertIs(pad.pad, new)

    def test_replug_checks_the_plotter(self):
        """In the middle of a game: pull the pad, plug it in again."""
        esp = FakeESP()
        pad, polls = FakePad(), []
        pad.held = "x"

        def refresh():
            polls.append(1)
            pad.there = not 20 < len(polls) < 40
            if len(polls) > 60:
                raise KeyboardInterrupt
            return pad.there
        pad.refresh = refresh

        def open_pad(index, on_replug):
            p = ec.PadInput(pad, on_replug)
            return p.get_key, lambda: None
        out = io.StringIO()
        with mock.patch.object(ec, "open_pad_input", open_pad), mock.patch.object(ec, "TICK", 0.001), \
                contextlib.redirect_stdout(out), \
                mock.patch.object(sys, "argv", ["x", "--host", "127.0.0.1", "--port", str(esp.port), "--log", os.devnull]):
            ec.main()
        self.assertIn("The gamepad is back", out.getvalue())
        self.assertIn("Plotter checked", out.getvalue())
        self.assertEqual(esp.plotter.escapes.count("K"), 2)  # hello and the resync


class Terminal(unittest.TestCase):
    """The real program in a process of its own."""

    def start(self, port, *args, **kw):
        cmd = [sys.executable, "-u", os.path.join(SRC, "explorer_client.py"), "--host", "127.0.0.1", "--port", str(port),
               "--log", os.devnull, *args]
        p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                             preexec_fn=lambda: signal.signal(signal.SIGINT, signal.SIG_DFL), **kw)
        self.addCleanup(p.stdout.close)
        self.addCleanup(p.kill)
        return p

    @staticmethod
    def free_port():
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            return s.getsockname()[1]

    def read_until(self, p, text):
        out = b""
        while text not in out:
            c = p.stdout.read(1)
            self.assertTrue(c, out)
            out += c

    def test_ctrl_c_while_there_is_no_connection(self):
        p = self.start(self.free_port(), "--manual")
        self.read_until(p, b"press button 2")
        p.send_signal(signal.SIGINT)
        out, _ = p.communicate(timeout=5)
        self.assertEqual(p.returncode, 0)
        self.assertNotIn(b"Traceback", out)

    def test_q_while_there_is_no_connection(self):
        try:
            master, slave = os.openpty()
        except OSError as e:
            self.skipTest(f"no terminal: {e}")
        self.addCleanup(os.close, master)
        p = self.start(self.free_port(), "--keyboard", stdin=slave)
        os.close(slave)
        self.read_until(p, b"press button 2")
        os.write(master, b"wwq")
        out, _ = p.communicate(timeout=5)
        self.assertEqual(p.returncode, 0)
        self.assertNotIn(b"Traceback", out)


class Log(unittest.TestCase):
    def test_unwritable_log_does_not_stop_the_game(self):
        EventLog("/dev/null/nowhere/log")("text", OSError("x"))

    def test_area_reply(self):
        self.assertTrue(AREA_REPLY.fullmatch("0,0,10870,7600"))
        self.assertFalse(AREA_REPLY.fullmatch("1,2,0"))


if __name__ == "__main__":
    unittest.main()
