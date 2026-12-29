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
  - a query that arrives while the plotter still sends the reply to another one is
    ignored, and the plotter shows I/O error 10 ("invalid output request").

One query at a time: ESC.O is answered at once, OA; when the pen gets there, which can
be the same moment. So to wait for a drawing, ask ESC.O until the plotter's buffer is
empty, and only then OA;, which is now answered quickly. ESC.O and OA; are never on their
way together, except when OA; stays unanswered for reply_timeout (cover opened just then).

Damaged data: TCP delivers everything unchanged, but the serial line to the plotter has no
such protection. After each drawing the plotter is asked for its errors (ESC.E for the
line, OE; for HPGL). If something arrived damaged, the drawing is sent again.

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
(status), ESC.E (errors), ESC.J and ESC.K (abort what is pending). Do not send configuration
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
MARK = 400  # while only moving: ask for a confirmation in passing when this much is unconfirmed

ASK_STATUS, ASK_ERROR, ASK_POSITION = ESC + ".O", ESC + ".E", "OA;"
LINE_DAMAGED = {11, 12, 13, 14, 15, 16, 18}  # ESC.E: what was sent did not arrive as it was. 10, 17: replies only
HPGL_DAMAGED = {1, 2, 3}  # OE;: unknown instruction, wrong number of parameters, bad parameters

# ESC.O extended status bits (HP 7550A manual, chapter 14)
STATUS_PAGE_USED = 2  # a pen was down on this page
STATUS_PAGE_LOADED = 4  # a page was loaded since the last ESC.O
STATUS_BUFFER_EMPTY = 8

NUMBER = r"-?\d+(?:\.\d+)?"
STATUS_REPLY = re.compile(r"\d+")
POSITION_REPLY = re.compile(rf"{NUMBER},{NUMBER},[01]")  # OA;
AREA_REPLY = re.compile(rf"{NUMBER}(?:,{NUMBER}){{3}}")  # OH;
ERROR_REPLY = re.compile(r"\d\d?")  # ESC.E and OE;
MODEL_REPLY = re.compile(r"[^,]*[A-Za-z][^,]*")  # OI;
PEN_CHOICE = re.compile(r"(?:PU;)?SP(\d*);")
PEN_MOVE = re.compile(r"PU(-?\d+,-?\d+);")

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


class Stuck(LinkDown):
    """The connection works, but the plotter has to be cleared and set up again (resync)."""


class Connection:
    """One TCP connection: sends text, splits what comes back into acks and lines.
    Raises LinkDown for every way a connection can end, including silence."""

    def __init__(self, host, port, connect_timeout, silent_after):
        try:
            self.sock = socket.create_connection((host, port), timeout=connect_timeout)
            self.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)  # do not hold back small packets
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
    poll_every = 0.1  # between two ESC.O while the plotter draws (the manual's advice)
    reply_timeout = 3.0  # seconds until a missing reply is looked into
    check_every = 1.0  # between two ESC.O after that
    lost_after = 2  # so many ESC.O in a row say "nothing to do" while a reply is missing: it got lost
    draw_attempts = 3  # how often something that arrives damaged is sent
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
        self.asked, self.asked_cmd = None, None  # reply pattern and text of the one query on its way
        self.checking = False  # an ESC.O is on its way because the reply to `asked` is late
        self.background = None  # what to do with the reply when nobody waits for it, see _follow_up
        self.reply = None  # the last reply to a query
        self.pen = None  # pen selected by the confirmed HPGL
        self.pen_at = None  # where the confirmed HPGL left the pen, "x,y"
        self.resync_wanted = False
        self.position = None  # last OA; reply
        self.in_use = False  # the plotter works for us: nothing in its buffer is from others
        self.last_status = None
        self.heard_at = time.monotonic()  # when the plotter itself last answered
        self.idle_count = 0
        self.page_loaded = False
        self.reported = None  # last problem shown to the user
        self._connect_until_it_works()

    # --- receiving
    def _pump(self, timeout=0.0):
        """Take in what has arrived, waiting at most `timeout` seconds."""
        for line in self.conn.read(timeout):
            self.heard_at = time.monotonic()
            if self.asked and self.asked.fullmatch(line) and not (
                    self.checking and self.asked is ERROR_REPLY and int(line) >= STATUS_BUFFER_EMPTY):
                self.reply, self.asked = line, None
                if self.asked_cmd == ASK_STATUS:
                    self._take_status(int(line))
                elif self.asked_cmd == ASK_POSITION:
                    self.position = line
            elif self.checking and STATUS_REPLY.fullmatch(line):
                self.checking = False
                self._take_status(int(line))
            # anything else is a late reply to something nobody waits for any more
        if self.background and self.asked is None:
            self._follow_up()

    def _take_status(self, st):
        self.last_status = st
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
            if hpgl == "PG;":
                self.pen_at = None
            for place in PEN_MOVE.findall(hpgl):
                self.pen_at = place
        del self.journal[:n]

    # --- asking, one query at a time
    def _put(self, cmd, pattern):
        self.asked, self.asked_cmd = pattern, cmd
        self.checking = False
        self.conn.send(cmd)

    def _ask(self, cmd, pattern):
        """Send a query and wait for the reply, for as long as the plotter has a reason."""
        self._finish()
        self._put(cmd, pattern)
        self._await()
        return self.reply

    def _finish(self):
        """Wait for the query that is still on its way, if any."""
        if self.background == "status":
            self.background = "nothing"  # no OA; after it
        self._await()

    def _await(self):
        """Until the reply is there. If it takes long, find out why: the plotter is held up
        (cover, paper), the reply got lost, or the plotter is off."""
        started = time.monotonic()
        next_check = started + self.reply_timeout
        self.idle_count, patience, repeated = 0, self.lost_after, False
        while self.asked:
            if self.resync_wanted:
                raise Stuck("a resync is wanted")
            self.idle()
            self._pump(0.05)
            now = time.monotonic()
            if not self.asked or now < next_check:
                continue
            next_check = now + self.check_every
            if now - max(started, self.heard_at) > self.reply_timeout + self.silent_after:
                self._report("the ESP32 answers but the plotter does not: is it switched on, in REMOTE "
                             "and connected?")
            if self.conn.asked_at is not None:
                continue  # not even the ESP32 has answered: it is busy, or Connection.read() gives up soon
            if self.asked_cmd.startswith(ESC):  # these are answered at once
                self.log(f"no reply to {self.asked_cmd!r}, asking again")
                next_check = now + self.reply_timeout
                self._put(self.asked_cmd, self.asked)
            elif self.idle_count < patience:
                self.checking = True
                self.conn.send(ASK_STATUS)
            elif repeated:
                raise Stuck(f"no reply to {self.asked_cmd!r} although the plotter has nothing to do")
            else:
                self.log(f"the reply to {self.asked_cmd!r} got lost, asking again")
                self._put(self.asked_cmd, self.asked)
                self.idle_count, patience, repeated = 0, 2 * patience, True  # in case it was only slow

    def _follow_up(self):
        """The reply to a query sent by _confirm_in_passing() is there."""
        what, self.background = self.background, None
        if what == "status" and self.idle_count:  # buffer empty and nothing sent since
            self.background = len(self.journal)
            self._put(ASK_POSITION, POSITION_REPLY)
        elif isinstance(what, int):
            self._confirm(what)

    def _confirm_in_passing(self):
        """While the pen only moves nobody waits for the plotter, but the moves have to be
        confirmed now and then. Damaged moves do no harm: the next one is absolute again."""
        if (self.asked is None and sum(map(len, self.journal)) >= MARK
                and all(PEN_MOVE.fullmatch(hpgl) for hpgl in self.journal)):
            self.background = "status"
            self._put(ASK_STATUS, STATUS_REPLY)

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
        self._forget_queries()
        self.resync_wanted = False  # this is one
        if self.in_use:
            self._send_again()
        else:
            self._ask_status()

    def _forget_queries(self):
        self.asked, self.checking, self.background = None, False, None

    def _clear_plotter(self):
        """Drop what the plotter has not executed, replies on their way, half received
        instructions and old errors."""
        self._forget_queries()
        self.conn.send(ESC + ".J" + ESC + ".K")
        self._ask_status()  # answered after that
        if any("LB" in hpgl for hpgl in self.journal):
            self.conn.send("\x03;")  # should ESC.K not have ended a label
        if not status_problems(self.last_status):  # else OE; would have to wait
            self._errors()

    def _errors(self):
        """(I/O error, HPGL error) since the last time; 0 = none. Asking also clears the plotter's display."""
        line = int(self._ask(ASK_ERROR, ERROR_REPLY))
        return line, int(self._ask("OE;", ERROR_REPLY))

    def _send_again(self):
        """Clear the plotter, then take the pen, go to where it was and repeat what is unconfirmed."""
        self._clear_plotter()
        text = ""
        first = self.journal[0] if self.journal else ""
        if self.pen is not None and not PEN_CHOICE.match(first) and first != "IN;":
            text += f"PU;SP{self.pen};"
            if self.pen_at and self.pen != "0":
                text += f"PU{self.pen_at};"
        text += "".join(self.journal)
        if text:
            self.conn.send(text)

    def _resync(self):
        self.resync_wanted = False
        if self.in_use:
            self._send_again()
        else:
            self._clear_plotter()

    def _steady(self, action):
        """Do something that can simply be repeated on a new connection."""
        while True:
            try:
                if self.resync_wanted:
                    self._resync()
                return action()
            except Stuck as e:
                self.log(f"setting the plotter up again: {e}; "
                         f"{sum(map(len, self.journal))} bytes unconfirmed, last status {self.last_status}")
                self.resync_wanted = True
            except LinkDown as e:
                self._connect_until_it_works(e)

    # --- API
    def send(self, hpgl):
        """Queue HPGL for the plotter. Waits only while too much is ahead of the pen."""
        self._steady(lambda: self._make_room(len(hpgl)))
        self.journal.append(hpgl)
        try:
            self.conn.send(hpgl)
            if self.background == "status":
                self.background = "nothing"  # its answer says nothing about this HPGL
            self._confirm_in_passing()
        except LinkDown as e:
            self._connect_until_it_works(e)  # sends the journal, with this at its end

    def _make_room(self, n):
        self._pump()
        if self.journal and sum(map(len, self.journal)) + n > WINDOW:
            self._drain()

    def _drain(self):
        """Wait until everything sent has been executed and make sure that it arrived undamaged."""
        for attempt in range(1, self.draw_attempts + 1):
            self._finish()
            while status_problems(self._ask_status()) or not self.last_status & STATUS_BUFFER_EMPTY:
                self._pause(self.poll_every)
            self._ask(ASK_POSITION, POSITION_REPLY)
            line, hpgl = self._errors()
            if line or hpgl:
                self.log(f"the plotter reports I/O error {line}, HPGL error {hpgl} (0 = none) after "
                         f"{''.join(self.journal)[:200]!r}")
            if not self.journal or not (line in LINE_DAMAGED or hpgl in HPGL_DAMAGED):
                break
            if attempt == self.draw_attempts:
                self.on_wait(f"  The plotter still reports errors after {attempt} attempts, going on.")
                break
            self.on_wait("  Something arrived damaged at the plotter, drawing it again.")
            self._send_again()
        self._confirm(len(self.journal))

    def sync(self):
        """Block until the plotter has executed everything sent so far. Returns 'x,y,pen'."""
        self._steady(self._drain)
        return self.position

    def request_resync(self):
        """Have the plotter set up again at the next chance. Also ends a wait that hangs. Only
        sets a flag, so it can be called from idle()."""
        self.resync_wanted = True

    def attend(self):
        """Do a requested resync now. True if there was one."""
        if not self.resync_wanted:
            return False
        self._steady(lambda: None)
        self.sync()
        return True

    def query(self, cmd, pattern):
        """Send one output instruction and return the reply line that matches."""
        if self.journal:
            self.sync()
        return self._steady(lambda: self._ask(cmd, pattern))

    def _ask_status(self):
        self._ask(ASK_STATUS, STATUS_REPLY)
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
            self.background = "nothing" if self.asked else None
            while self.asked and time.monotonic() < until - timeout / 2:  # one query at a time
                self._pump(0.1)
            self.background = None
            self._put(ASK_STATUS, STATUS_REPLY)
            while self.asked and time.monotonic() < until:
                self._pump(0.1)
        except LinkDown as e:
            self._drop(e)
            return False
        return self.asked is None

    @property
    def acks(self):
        return self.conn.acks if self.conn else 0

    def close(self):
        if self.conn:
            self.conn.close()
        self.conn = None
