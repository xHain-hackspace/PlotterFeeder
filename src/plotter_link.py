"""Connection to the PlotterFeeder's WiFi port (1337).

What the firmware does on that port (measured with probe_feedback.py on the
HP 7550A):
  - everything sent is passed to the plotter as-is;
  - after each piece it read (up to 254 bytes) it answers "OK". That only means
    "handed to the plotter", not "drawn";
  - replies to output instructions (OA;, OH;, OS;, ESC.B ...) come back as
    lines ending in '\\r';
  - OA; is answered only after everything sent before it has been executed,
    so it works as a sync point;
  - several queries in one go lose replies: ask one, wait, then the next.

Flow control needs nothing extra: while the plotter's buffer is full the ESP32
stops reading, and TCP holds the sender back.

Only plotting and query instructions are meant to go through here, plus ESC.O
(status, read-only). Do not send configuration instructions (ESC.@, ESC.T, ...).

With the cover open (or no paper, or VIEW) the plotter holds all HPGL, including
queries like OA;, but still answers ESC.O at once. hello() and sync() use that
to tell the user what is wrong.
"""
import select
import socket
import time

DEFAULT_PORT = 1337
ESC = "\x1b"

# ESC.O extended status bits (HP 7550A manual, chapter 14)
STATUS_BUFFER_EMPTY = 8


def status_problems(st):
    """Human-readable reasons why the plotter does not process HPGL, from ESC.O."""
    out = []
    if st & 64:
        out.append("cover is open, close it")
    if st & 32:
        out.append("no paper loaded")
    elif st & 16:
        out.append("in VIEW state, press VIEW on the plotter")
    if st & 1024:
        out.append("servo error, switch the plotter off and on")
    return out


class PlotterTimeout(Exception):
    pass


class PlotterLink:
    def __init__(self, host, port=DEFAULT_PORT, connect_timeout=5.0):
        self.sock = socket.create_connection((host, port), timeout=connect_timeout)
        self.sock.settimeout(None)  # sendall may block for a long time: that is the flow control
        self.buf = b""
        self.lines = []
        self.acks = 0

    # --- receiving
    def _read(self, timeout):
        """Read what is there, waiting at most `timeout` seconds. Parses acks and lines."""
        ready, _, _ = select.select([self.sock], [], [], timeout)
        if not ready:
            return
        data = self.sock.recv(4096)
        if not data:
            raise ConnectionError("plotter closed the connection")
        self.buf += data
        while self.buf:
            if self.buf.startswith(b"OK"):
                self.acks += 1
                self.buf = self.buf[2:]
            elif b"\r" in self.buf:
                line, self.buf = self.buf.split(b"\r", 1)
                if self.buf.startswith(b"\n"):
                    self.buf = self.buf[1:]
                self.lines.append(line.decode("latin-1"))
            else:
                break  # incomplete: wait for more

    def poll(self):
        """Consume whatever has arrived without waiting."""
        self._read(0)

    # --- API
    def send(self, hpgl):
        """Queue HPGL for the plotter. Returns once the data is on its way."""
        self.sock.sendall(hpgl.encode("ascii"))
        self.poll()

    def query(self, cmd, timeout=3.0):
        """Send one output instruction and return its reply line (without '\\r')."""
        self.poll()
        self.lines.clear()
        self.send(cmd)
        deadline = time.time() + timeout
        while not self.lines:
            left = deadline - time.time()
            if left <= 0:
                raise PlotterTimeout(
                    f"no reply to {cmd!r} within {timeout:.0f}s "
                    f"(acks so far: {self.acks}, unparsed: {self.buf!r})")
            self._read(min(left, 0.2))
        return self.lines.pop(0)

    def _send_status_query(self):
        self.send(ESC + ".O")  # answered immediately, even while HPGL processing is held

    def status(self, timeout=2.0):
        """Extended status word (ESC.O). Answered at once, also when the cover is open."""
        return int(self.query(ESC + ".O", timeout))

    def sync(self, timeout=600.0, check_every=5.0, on_wait=print):
        """Block until the plotter has executed everything sent so far. Returns 'x,y,pen'.
        While waiting, checks the status now and then and reports problems (cover open ...)."""
        self.poll()
        self.lines.clear()
        self.send("OA;")
        deadline = time.time() + timeout
        next_check = time.time() + check_every
        last_msg = None
        while True:
            # OA replies are "x,y,pen"; ESC.O replies a single number
            while self.lines:
                line = self.lines.pop(0)
                if line.count(",") == 2:
                    return line
                if line.isdigit():
                    msg = "; ".join(status_problems(int(line)))
                    if msg and msg != last_msg:
                        on_wait(f"  plotter waits: {msg}")
                    last_msg = msg or last_msg
            if time.time() > deadline:
                raise PlotterTimeout(f"plotter did not finish within {timeout:.0f}s")
            if time.time() > next_check:
                self._send_status_query()
                next_check = time.time() + check_every
            self._read(0.2)

    def hello(self, on_wait=print):
        """Right after connecting: wait until the plotter processes HPGL, drop replies
        to queries left over from earlier sessions, return its model (OI;)."""
        time.sleep(0.5)
        ready_twice, last_msg = 0, None
        while ready_twice < 2:
            try:
                st = self.status()
            except (PlotterTimeout, ValueError):  # ValueError: a leftover reply got in between
                continue
            problems = status_problems(st)
            if not problems and st & STATUS_BUFFER_EMPTY:
                ready_twice += 1
            else:
                ready_twice = 0
                msg = "; ".join(problems) or f"working off data from before (status {st})"
                if msg != last_msg:
                    on_wait(f"  plotter not ready: {msg}")
                    last_msg = msg
            time.sleep(0.3)
        time.sleep(0.5)  # leftover replies
        self.poll()
        self.lines.clear()
        return self.query("OI;")

    def hard_clip(self):
        """Plot area (x1, y1, x2, y2) in plotter units."""
        return tuple(int(v) for v in self.query("OH;").split(","))

    def close(self):
        self.sock.close()
