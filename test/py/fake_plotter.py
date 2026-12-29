"""An imitated plotter behind an imitated ESP32, for the connection tests.

FakePlotter takes bytes like the HP 7550A: HPGL goes through a 1024 byte buffer
and is executed one after the other, ESC. instructions are handled at once. It
keeps what was drawn on each page. Its replies take time on the serial line, and an
output request that comes in meanwhile is ignored and sets I/O error 10, as the manual
says (chapter 13 and ESC.E in chapter 14). FakeESP is the port 1337 loop of the firmware:
one client at a time, "OK" per piece, waits while the plotter's buffer is full.
Both keep running when the connection breaks, like the real ones.
"""
import re
import select
import socket
import struct
import threading
import time

BUFFER = 1024
BLOCK = 80  # the plotter holds the ESP32 back when less than this is free


class FakePlotter:
    def __init__(self, times=None):
        self.times = {"IN": 0.0, "PG": 0.0, "OA": 0.0}  # how long instructions take
        self.times.update(times or {})
        self.lock = threading.RLock()
        self.buffer = b""
        self.partial = b""  # the instruction being received, may never be completed
        self.escape = b""
        self.busy = False
        self.cover_open = False
        self.tray = 1000  # sheets left
        self.no_paper = False
        self.running = True
        self.early_reply = False  # OA; is answered while the page is still being changed
        self.dead = False  # switched off: takes everything, answers nothing
        self.loaded, self.dirty = True, False
        self.lose_replies = 0  # so many OA; stay unanswered
        self.pages = [[]]  # executed drawing instructions per page
        self.executed = []  # everything, over all pages
        self.escapes = []
        self.peak = 0
        self.char_time = 0.001  # seconds per character of a reply, 9600 baud
        self.sending_until = 0.0
        self.io_error, self.hpgl_error = 0, 0  # answers to ESC.E and OE;
        self.io_errors = []  # all that happened
        self.garble = None  # garble(data) returns what arrives over the serial line, DEL for a damaged byte
        self.reply = lambda data: None
        threading.Thread(target=self._execute, daemon=True).start()

    # --- receiving
    def space(self):
        with self.lock:
            return BUFFER - len(self.buffer) - len(self.partial)

    def _io_fault(self, number):
        self.io_error = number
        self.io_errors.append(number)

    def answer(self, data):
        """Send a reply, unless the one before is still on the line."""
        with self.lock:
            now = time.monotonic()
            if now < self.sending_until:
                self._io_fault(10)
                return
            self.sending_until = now + len(data) * self.char_time
        threading.Timer(len(data) * self.char_time, self.reply, (data,)).start()

    def feed(self, data):
        if self.dead:
            return
        if self.garble:
            data = self.garble(data)
            if b"\x7f" in data:
                self._io_fault(15)
        with self.lock:
            for b in data:
                c = bytes([b])
                if self.escape or c == b"\x1b":
                    self.escape += c
                    if len(self.escape) == 3:
                        esc, self.escape = self.escape, b""
                        self._device_control(esc[2:])
                    continue
                self.partial += c
                self.peak = max(self.peak, len(self.buffer) + len(self.partial))
                in_label = b"LB" == re.sub(rb"^[\x03;]*", b"", self.partial)[:2]
                if c == (b"\x03" if in_label else b";"):
                    self.buffer += self.partial
                    self.partial = b""

    def _device_control(self, what):
        self.escapes.append(what.decode())
        if what == b"K":
            self.buffer = self.partial = b""
        elif what == b"O":
            st = 1 + 2 * self.dirty + 4 * self.loaded + 8 * (not self.buffer)
            st += 32 * self.no_paper + 64 * self.cover_open
            self.loaded = False
            self.answer(b"%d\r" % st)
        elif what == b"E":
            number, self.io_error = self.io_error, 0
            self.answer(b"%d\r" % number)

    # --- executing
    def _execute(self):
        while self.running:
            with self.lock:
                held = self.cover_open or self.no_paper
                m = None if held else re.match(rb"[;\x03]*(LB[^\x03]*\x03|[^;\x03][^;]*;)", self.buffer)
                if m:
                    self.buffer = self.buffer[m.end():]
                    self.busy = True
            if not m:
                time.sleep(0.0005)
                continue
            self._do(m.group(1).decode("latin-1").rstrip(";\x03"))
            self.busy = False

    def _do(self, cmd):
        self.executed.append(cmd)
        name = cmd[:2]
        if "\x7f" in cmd:
            self.hpgl_error = 1
            return
        if name == "PG" and self.early_reply:
            threading.Timer(self.times["PG"], self._change_page).start()
            return
        if self.times.get(name):
            time.sleep(self.times[name])
        if name == "OA":
            if self.lose_replies > 0:
                self.lose_replies -= 1
            else:
                self.answer(b"1,2,0\r")
        elif name == "OH":
            self.answer(b"0,0,10870,7600\r")
        elif name == "OI":
            self.answer(b"7550A\r")
        elif name == "OE":
            number, self.hpgl_error = self.hpgl_error, 0
            self.answer(b"%d\r" % number)
        elif name == "PG":
            self._change_page()
        elif name not in ("IN", ""):
            self.pages[-1].append(cmd)
            if name in ("PD", "LB"):
                self.dirty = True

    def _change_page(self):
        with self.lock:
            if not self.dirty:  # PG; does nothing on a clean page
                return
            self.pages.append([])
            if self.tray:
                self.tray -= 1
                self.loaded, self.dirty = True, False
            else:
                self.no_paper = True

    def load_paper(self):
        with self.lock:
            self.loaded, self.dirty, self.no_paper = True, False, False

    def settle(self, timeout=5.0):
        """Wait until everything received has been executed."""
        end = time.time() + timeout
        while time.time() < end:
            with self.lock:
                if not self.buffer and not self.busy:
                    return
            time.sleep(0.002)


class FakeESP:
    """cut(data, plotter, esp) is asked for each piece read: None = pass it on, a number =
    pass on so many bytes, then reset the connection like a restarting ESP32."""

    running = []  # for close_all()

    def __init__(self, plotter=None, cut=None, port=0):
        FakeESP.running.append(self)
        self.plotter = plotter or FakePlotter()
        self.cut = cut
        self.mute = False  # serves nobody any more, connections stay open
        self.connections = 0  # served
        self.received = b""
        self.drop = threading.Event()  # set: reset the current connection now
        self.stopped = False
        self.srv = None
        self.port = port
        self.start()

    def start(self):
        self.srv = socket.socket()
        self.srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.srv.bind(("127.0.0.1", self.port))
        self.srv.listen(4)
        self.port = self.srv.getsockname()[1]
        self.stopped = False
        self.thread = threading.Thread(target=self._run, args=(self.srv,), daemon=True)
        self.thread.start()

    def stop(self):
        """Switched off: nobody listens on the port."""
        self.stopped = True
        self.thread.join(3)

    @classmethod
    def close_all(cls):
        for esp in cls.running:
            esp.stopped = True
            esp.plotter.running = False
        cls.running.clear()

    @staticmethod
    def _reset(c):
        c.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
        c.close()

    def _run(self, srv):
        while not self.stopped:
            if self.mute or not select.select([srv], [], [], 0.01)[0]:
                time.sleep(0.001)
                continue
            c, _ = srv.accept()
            c.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            try:
                self._serve(c)
            except OSError:
                pass
            self.plotter.reply = lambda data: None
            self._reset(c)
        srv.close()

    def _serve(self, c):
        self.connections += 1
        self.drop.clear()
        out = threading.Lock()

        def write(data):
            with out:
                try:
                    if not self.mute:
                        c.sendall(data)
                except OSError:
                    pass

        self.plotter.reply = write
        while not self.stopped and not self.drop.is_set():
            if self.mute or not select.select([c], [], [], 0.005)[0]:
                if self.mute:
                    time.sleep(0.005)
                continue
            data = c.recv(254)
            if not data:
                return
            self.received += data
            keep = self.cut(data, self.plotter, self) if self.cut else None
            if keep is not None:
                self.plotter.feed(data[:keep])
                return
            for i in range(0, len(data), 70):
                while self.plotter.space() < BLOCK and not self.stopped:
                    time.sleep(0.001)
                self.plotter.feed(data[i:i + 70])
            write(b"OK")
