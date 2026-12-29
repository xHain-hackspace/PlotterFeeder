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

With the cover open (or no paper, or VIEW) the plotter holds all HPGL, including
queries like OA;, but still answers ESC.O at once. All waiting here uses that to
tell the user what is wrong, and has no time limit of its own.

Flow control: the plotter's buffer holds 1024 bytes. While it is full the ESP32
stops reading and answers nothing, not even ESC.O. So no more than WINDOW bytes
are ever sent ahead of the pen. That keeps ESC.O working, and makes silence mean
only one thing: the connection is dead.

Lost connections: PlotterLink remembers all HPGL that the plotter has not
confirmed with OA; yet. When the connection breaks it connects again, for as long
as it takes, drops what the plotter got but has not drawn (ESC.K, this also ends
an instruction or label that was cut off), takes the pen again and sends the
remembered HPGL once more. Some lines are drawn twice; none is missing. Every
string given to send() therefore has to be complete and start with its own
absolute PU position (or be a plain SP, IN, PG).

Only plotting and query instructions are meant to go through here, plus ESC.O
(status), ESC.J and ESC.K (abort what is pending). Do not send configuration
instructions (ESC.@, ESC.T, ...).
"""
import datetime
import os
import re
import select
import socket
import time
import traceback

DEFAULT_PORT = 1337
ESC = "\x1b"

WINDOW = 800  # bytes sent but not confirmed as drawn; the plotter stops the ESP32 at 944
MARK = 400  # ask for a confirmation (OA;) when this much is unconfirmed

# ESC.O extended status bits (HP 7550A manual, chapter 14)
STATUS_PAGE_USED = 2  # a pen was down on this page
STATUS_PAGE_LOADED = 4  # a page was loaded since the last ESC.O
STATUS_BUFFER_EMPTY = 8

NUMBER = r"-?\d+(?:\.\d+)?"
STATUS_REPLY = re.compile(r"\d+")
POSITION_REPLY = re.compile(rf"{NUMBER},{NUMBER},[01]")  # OA;
AREA_REPLY = re.compile(rf"{NUMBER}(?:,{NUMBER}){{3}}")  # OH;
MODEL_REPLY = re.compile(r"[^,]*[A-Za-z][^,]*")  # OI;
PEN_CHOICE = re.compile(r"(?:PU;)?SP(\d*);")

RESTART_HELP = ("if the ESP32 restarted, press button 2 on it while LEDs 1-3 are lit and check that "
                "the laptop is in its WiFi again")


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


class EventLog:
    """Appends to a text file. A game never stops because the log cannot be written."""

    def __init__(self, path):
        self.path = path

    def __call__(self, text, error=None):
        stamp = datetime.datetime.now().isoformat(sep=" ", timespec="seconds")
        lines = [f"{stamp} {text}"]
        if error is not None:
            trace = "".join(traceback.format_exception(type(error), error, error.__traceback__))
            lines += ["    " + line for line in trace.rstrip().split("\n")]
        try:
            os.makedirs(os.path.dirname(os.path.abspath(self.path)), exist_ok=True)
            with open(self.path, "a", encoding="utf-8") as f:
                f.write("\n".join(lines) + "\n")
        except OSError:
            pass


def describe(error):
    """'BrokenPipeError: [Errno 32] Broken pipe' for an exception, looking behind LinkDown."""
    if isinstance(error, LinkDown):
        if error.__cause__ is None:
            return str(error)
        error = error.__cause__
    return f"{type(error).__name__}: {error}"


class LinkDown(Exception):
    """This TCP connection is of no use any more."""


class Connection:
    """One TCP connection: sends text, splits what comes back into acks and lines.
    Raises LinkDown for every way a connection can end, including silence."""

    def __init__(self, host, port, connect_timeout, silent_after):
        try:
            self.sock = socket.create_connection((host, port), timeout=connect_timeout)
        except OSError as e:
            raise LinkDown("cannot connect") from e
        self.sock.settimeout(silent_after)  # never reached in sendall unless the connection is dead
        self.silent_after = silent_after
        self.asked_at = None  # first send that nothing has come back for
        self.buf = b""
        self.acks = 0

    def send(self, text):
        try:
            self.sock.sendall(text.encode("ascii"))
        except OSError as e:
            raise LinkDown(f"sending {text[:60]!r}") from e
        if self.asked_at is None:
            self.asked_at = time.monotonic()

    def read(self, timeout=0.0):
        """The reply lines that have arrived, waiting at most `timeout` seconds for something."""
        try:
            ready, _, _ = select.select([self.sock], [], [], timeout)
            data = self.sock.recv(4096) if ready else None
        except (OSError, ValueError) as e:
            raise LinkDown("receiving") from e
        if data is None:
            # The ESP32 acknowledges everything it reads, so silence after a send is not the plotter's
            silent = 0 if self.asked_at is None else time.monotonic() - self.asked_at
            if silent > self.silent_after:
                raise LinkDown(f"no answer from the ESP32 for {silent:.0f} s")
            return []
        if not data:
            raise LinkDown("the ESP32 closed the connection")
        self.asked_at = None
        self.buf += data
        lines = []
        while self.buf:
            if self.buf.startswith(b"OK"):
                self.acks += 1
                self.buf = self.buf[2:]
            elif b"\r" in self.buf:
                line, self.buf = self.buf.split(b"\r", 1)
                if self.buf.startswith(b"\n"):
                    self.buf = self.buf[1:]
                lines.append(line.decode("latin-1"))
            else:
                break  # incomplete: wait for more
        return lines

    def close(self):
        self.sock.close()


class PlotterLink:
    """The plotter, over as many connections as it takes.

    on_wait(text)   gets everything the user should know
    log(text, err)  gets every lost connection, see EventLog
    idle()          is called several times a second during all waiting; may raise to get out
    on_resume()     is called after a lost connection was replaced
    """
    silent_after = 10.0  # seconds without any answer until a connection counts as dead
    check_every = 3.0  # seconds between two ESC.O while waiting
    lost_after = 6  # so many ESC.O in a row say "nothing to do" while a reply is missing: it got lost
    connect_timeout = 5.0
    retry_pause = 2.0
    remind_every = 30.0  # repeat what the user can do about a lost connection
    status_pause = 0.3  # between two looks at the status
    page_timeout = 60.0  # a page change takes less than this

    def __init__(self, host, port=DEFAULT_PORT, on_wait=print, log=None, idle=None, on_resume=None):
        self.host, self.port = host, port
        self.on_wait = on_wait
        self.log = log or (lambda text, error=None: None)
        self.idle = idle or (lambda: None)
        self.on_resume = on_resume or (lambda: None)
        self.conn = None
        self.journal = []  # HPGL sent, but not confirmed as drawn
        self.mark = None  # an OA; is on its way that confirms this many journal entries
        self.pen = None  # pen selected by the confirmed HPGL
        self.position = None  # last OA; reply
        self.in_use = False  # the plotter works for us: nothing in its buffer is from others
        self.last_status = None
        self.status_seen = time.monotonic()
        self.idle_count = 0
        self.page_loaded = False
        self.reported = None  # last problem shown to the user
        self.want, self.reply = None, None  # reply pattern of the query being asked
        self._connect_until_it_works()

    # --- receiving
    def _pump(self, timeout=0.0):
        """Take in what has arrived, waiting at most `timeout` seconds."""
        for line in self.conn.read(timeout):
            if STATUS_REPLY.fullmatch(line):
                self._take_status(int(line))
            elif POSITION_REPLY.fullmatch(line):
                self.position = line
                if self.mark is not None:
                    self._confirm(self.mark)
                    self.mark = None
            elif self.want and self.want.fullmatch(line):
                self.reply = line
            # anything else is a late reply to something nobody waits for any more

    def _take_status(self, st):
        self.last_status, self.status_seen = st, time.monotonic()
        self.page_loaded |= bool(st & STATUS_PAGE_LOADED)
        problems = "; ".join(status_problems(st))
        self.idle_count = 0 if problems or not st & STATUS_BUFFER_EMPTY else self.idle_count + 1
        self._report(f"plotter waits: {problems}" if problems else None)

    def _report(self, text):
        if text and text != self.reported:
            self.on_wait(f"  {text}")
        self.reported = text

    def _confirm(self, n):
        for hpgl in self.journal[:n]:
            m = PEN_CHOICE.match(hpgl)
            if m:
                self.pen = m.group(1) or "0"
        del self.journal[:n]

    def _wait(self, done, again=None):
        """Until done(). Asks for the status now and then; that shows what holds the plotter
        up and whether the connection is alive. again() repeats a request that got lost."""
        self.idle_count, patience = 0, self.lost_after
        started = time.monotonic()
        next_check = started + self.check_every
        while not done():
            self.idle()
            self._pump(0.05)
            now = time.monotonic()
            if now - max(started, self.status_seen) > self.check_every + self.silent_after:
                self._report("the ESP32 answers but the plotter does not: is it switched on, in REMOTE "
                             "and connected?")
            if again and self.idle_count >= patience and not done():
                self.log("a reply of the plotter got lost, asking again")
                again()
                self.idle_count = 0
                patience *= 2  # in case it was only slow
            if now >= next_check:
                self.conn.send(ESC + ".O")  # answered at once, even while HPGL is held
                next_check = now + self.check_every

    def _pause(self, seconds):
        until = time.monotonic() + seconds
        while time.monotonic() < until:
            self.idle()
            self._pump(0.05)

    # --- connecting
    def _connect_until_it_works(self, lost=None):
        """Replace the connection, or make the first one. Returns with everything unconfirmed
        sent again. Never gives up; idle() or Ctrl-C get out of it."""
        started = reminded = time.monotonic()
        shown = None
        if lost is not None:
            self._drop(lost)
            self.on_wait(f"\nConnection to the plotter lost ({describe(lost)}).\n"
                         "  Nothing is lost: it goes on when the connection is back. Trying ... (Ctrl-C quits)")
        while True:
            conn = None
            try:
                self.idle()
                conn = Connection(self.host, self.port, self.connect_timeout, self.silent_after)
                self.conn = conn
                self._take_over()
                break
            except LinkDown as e:
                self.conn = None
                answered = conn is not None and conn.acks > 0
                if conn:
                    conn.close()
                if conn is None:
                    text = f"cannot reach {self.host}:{self.port} ({describe(e)}): {RESTART_HELP}"
                elif answered:
                    text = f"the connection broke again ({describe(e)})"
                else:
                    text = ("the ESP32 does not answer. It serves one connection at a time and may hang on an old "
                            "one: press its reset button, then button 2 while LEDs 1-3 are lit. Also check that "
                            "the plotter's cover is closed and paper is loaded")
                now = time.monotonic()
                if text != shown:
                    self.log(f"attempt to connect failed after {now - started:.0f} s: {text}", e)
                if text != shown or now - reminded >= self.remind_every:
                    self.on_wait(f"  [{now - started:.0f} s] {text}")
                    shown, reminded = text, now
                self._sleep(self.retry_pause)
            except BaseException:  # Ctrl-C: do not leave a half set up connection behind
                self.conn = None
                if conn:
                    conn.close()
                raise
        if lost is not None:
            self.log(f"connected again after {time.monotonic() - started:.0f} s, "
                     f"sent {len(self.journal)} instructions again")
            self.on_wait("  Connected again, it goes on.")
            self.on_resume()

    def _sleep(self, seconds):
        until = time.monotonic() + seconds
        while time.monotonic() < until:
            self.idle()
            time.sleep(0.05)

    def _drop(self, error):
        self.log(f"connection lost: {describe(error)}; while: {error}; "
                 f"{sum(map(len, self.journal))} bytes unconfirmed, last status {self.last_status}", error)
        if self.conn:
            self.conn.close()
        self.conn = None

    def _take_over(self):
        """On a new connection: wait until the ESP32 serves it, then go on where we were."""
        self.mark = None
        self._ask_status()
        if self.in_use:
            self._send_again()

    def _clear_plotter(self):
        """Drop what the plotter has not executed, replies on their way and half received instructions."""
        self.mark = None
        self.conn.send(ESC + ".J" + ESC + ".K")
        self._ask_status()  # answered after that

    def _send_again(self):
        self._clear_plotter()
        text = ""
        if any("LB" in hpgl for hpgl in self.journal):
            text += "\x03;"  # should ESC.K not have ended a label
        for hpgl in self.journal + ["PD"]:
            if PEN_CHOICE.match(hpgl) or hpgl == "IN;":
                break
            if "PD" in hpgl or "LB" in hpgl:  # draws before it selects a pen
                if self.pen is not None:
                    text += f"PU;SP{self.pen};"
                break
        text += "".join(self.journal)
        if text:
            self.conn.send(text)
        if self.journal:
            self._send_mark()

    def _steady(self, action):
        """Do something that can simply be repeated on a new connection."""
        while True:
            try:
                return action()
            except LinkDown as e:
                self._connect_until_it_works(e)

    # --- API
    def send(self, hpgl):
        """Queue HPGL for the plotter. Waits only while too much is ahead of the pen."""
        self._steady(lambda: self._make_room(len(hpgl)))
        self.journal.append(hpgl)
        try:
            self.conn.send(hpgl)
            if self.mark is None and sum(map(len, self.journal)) >= MARK:
                self._send_mark()
        except LinkDown as e:
            self._connect_until_it_works(e)  # sends the journal, with this at its end

    def _make_room(self, n):
        self._pump()
        while self.journal and sum(map(len, self.journal)) + n > WINDOW:
            self._wait_for_mark()

    def _send_mark(self):
        self.conn.send("OA;")
        self.mark = len(self.journal)

    def _wait_for_mark(self):
        if self.mark is None:
            self._send_mark()
        self._wait(lambda: self.mark is None, again=self._send_again_and_mark)

    def _send_again_and_mark(self):
        self._send_again()
        if self.mark is None:
            self._send_mark()

    def sync(self):
        """Block until the plotter has executed everything sent so far. Returns 'x,y,pen'."""
        def go():
            self._pump()
            if self.mark is not None:  # one query at a time
                self._wait_for_mark()
            self._wait_for_mark()
            return self.position
        return self._steady(go)

    def query(self, cmd, pattern):
        """Send one output instruction and return the reply line that matches."""
        def ask():
            self.reply, self.want = None, pattern
            self.conn.send(cmd)

        def go():
            ask()
            self._wait(lambda: self.reply is not None, again=ask)
            self.want = None
            return self.reply
        self.sync()
        return self._steady(go)

    def _ask_status(self):
        self.last_status = None
        self.conn.send(ESC + ".O")
        self._wait(lambda: self.last_status is not None)
        return self.last_status

    def status(self):
        """Extended status word (ESC.O). Answered at once, also when the cover is open."""
        return self._steady(self._ask_status)

    def hello(self):
        """Before a game: wait until the plotter is ready and idle, return its model."""
        def go():
            ready = 0
            while ready < 2:
                st = self._ask_status()
                if status_problems(st):
                    ready = 0
                elif st & STATUS_BUFFER_EMPTY:
                    ready += 1
                else:
                    ready = 0
                    self._report(f"plotter not ready: working off data from before (status {st})")
                self._pause(self.status_pause)
            self._clear_plotter()  # an instruction cut off by an earlier client
        self._steady(go)
        self.in_use = True
        return self.query("OI;", MODEL_REPLY)

    def reset(self):
        """IN; = defaults (absolute coordinates, pen up); changes no stored settings."""
        self.send("IN;")
        self.sync()  # can take a while

    def hard_clip(self):
        """Plot area (x1, y1, x2, y2) in plotter units."""
        return tuple(int(float(v)) for v in self.query("OH;", AREA_REPLY).split(","))

    def eject(self, wait=True):
        """Page feed. With `wait`, return only when the next page is loaded and ready."""
        self.sync()
        self.status()
        self.page_loaded = False
        while True:
            # without a parameter PG only feeds a page that was plotted on, so doing it twice is safe
            self.send("PG;")
            if not wait:
                self.status()  # answered at once: the ESP32 has passed the PG on
                return
            self.sync()
            until = time.monotonic() + self.page_timeout
            while time.monotonic() < until:
                st = self.status()
                if status_problems(st):
                    until = time.monotonic() + self.page_timeout  # the user is needed
                elif self.page_loaded or not st & STATUS_PAGE_USED:
                    return
                self._steady(lambda: self._pause(self.status_pause))
            self.on_wait("  The page was not changed. Is AUTO FEED on and paper in the tray? Trying again.")

    def leave(self, hpgl, timeout=5.0):
        """Send a last instruction and give up quickly if that does not work. For quitting:
        does not wait for the pen and never connects again. True if it was handed on."""
        if self.conn is None:
            return False
        until = time.monotonic() + timeout
        try:
            self.conn.send(hpgl)
            self._pump()
            self.last_status = None
            self.conn.send(ESC + ".O")
            while self.last_status is None and time.monotonic() < until:
                self._pump(0.1)
        except LinkDown as e:
            self._drop(e)
            return False
        return self.last_status is not None

    @property
    def acks(self):
        return self.conn.acks if self.conn else 0

    def close(self):
        if self.conn:
            self.conn.close()
        self.conn = None
