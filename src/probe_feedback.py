#!/usr/bin/env python3
"""Test what feedback the plotter gives over the WiFi port (1337).

Runs a fixed series of tests and writes a full report (raw bytes with
timestamps plus a summary) to the terminal and to a file, by default
/tmp/plotter_probe_<time>.txt. Works offline; needs only the plotter's WiFi.

The pen stays up the whole time: the tests only move the carriage.

usage:
  probe_feedback.py                      # plotter AP at 192.168.4.1
  probe_feedback.py --host harryplotter  # station mode
  probe_feedback.py --quick              # skip the slow movement tests
"""
import argparse
import datetime
import socket
import sys
import time

ESC = "\x1b"

# (command, meaning) - asked one by one, each should produce one reply line
QUERIES = [
    ("OI;", "model"),
    ("OO;", "options"),
    ("OH;", "hard-clip limits x1,y1,x2,y2"),
    ("OP;", "P1/P2 x1,y1,x2,y2"),
    ("OF;", "plotter units per mm"),
    ("OA;", "actual position x,y,pen"),
    ("OC;", "commanded position x,y,pen"),
    ("OS;", "status byte"),
    ("OE;", "error number"),
    (ESC + ".A", "ESC.A identification"),
    (ESC + ".B", "ESC.B free I/O buffer bytes"),
    (ESC + ".L", "ESC.L I/O buffer size when empty"),
    (ESC + ".E", "ESC.E extended error"),
    (ESC + ".O", "ESC.O extended status"),
]


class Report:
    def __init__(self, path):
        self.path = path
        self.lines = []

    def __call__(self, text=""):
        print(text)
        self.lines.append(text)
        sys.stdout.flush()

    def save(self):
        with open(self.path, "w") as f:
            f.write("\n".join(self.lines) + "\n")


class Link:
    """Port 1337 connection. Splits incoming bytes into 'OK' acks and reply lines."""

    def __init__(self, host, port, log):
        self.log = log
        self.sock = socket.create_connection((host, port), timeout=5)
        self.sock.settimeout(0.05)
        self.buf = b""
        self.raw = []  # (time, bytes) of everything received since last send

    def _read(self):
        try:
            data = self.sock.recv(1024)
        except socket.timeout:
            return True
        if not data:
            return False
        self.raw.append((time.time(), data))
        self.buf += data
        return True

    def _events(self, t0):
        """Pop complete events from the buffer."""
        out = []
        while self.buf:
            if self.buf.startswith(b"OK"):
                out.append(("OK", None))
                self.buf = self.buf[2:]
            elif b"\r" in self.buf:
                line, self.buf = self.buf.split(b"\r", 1)
                if self.buf.startswith(b"\n"):
                    self.buf = self.buf[1:]
                out.append(("LINE", line))
            else:
                break
        return out

    def exchange(self, cmd, want_lines, timeout, label=""):
        """Send cmd, wait until want_lines reply lines arrived and acks stopped, or timeout.
        Returns dict with ok times, lines with times, raw bytes, leftover."""
        self.raw = []
        t0 = time.time()
        self.sock.sendall(cmd.encode("latin-1"))
        oks, lines = [], []
        alive = True
        last_event = t0
        while time.time() - t0 < timeout:
            alive = self._read()
            for kind, val in self._events(t0):
                now = time.time() - t0
                last_event = time.time()
                if kind == "OK":
                    oks.append(now)
                else:
                    lines.append((now, val))
            if not alive:
                break
            # done when we have the replies and at least one ack, and things went quiet
            if len(lines) >= want_lines and oks and time.time() - last_event > 0.3:
                break
        res = {
            "cmd": cmd, "oks": oks, "lines": lines, "alive": alive,
            "raw": [(t - t0, d) for t, d in self.raw], "leftover": self.buf,
            "elapsed": time.time() - t0,
        }
        self._print(res, label)
        return res

    def _print(self, r, label):
        log = self.log
        log(f">>> {label}  sent {r['cmd']!r}")
        for t, d in r["raw"]:
            log(f"      raw {t:7.3f}s  {d!r}")
        if not r["raw"]:
            log("      (nothing came back)")
        log(f"      acks: {len(r['oks'])} at {', '.join(f'{t:.3f}s' for t in r['oks']) or '-'}")
        for t, line in r["lines"]:
            log(f"      reply {t:7.3f}s  {line.decode('latin-1')!r}")
        if r["leftover"]:
            log(f"      unparsed leftover: {r['leftover']!r}")
        if not r["alive"]:
            log("      CONNECTION CLOSED by plotter")
        log()

    def close(self):
        self.sock.close()


def parse_ints(line):
    try:
        return [int(float(v)) for v in line.decode("latin-1").split(",")]
    except (ValueError, AttributeError):
        return None


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--host", default="192.168.4.1")
    ap.add_argument("--port", type=int, default=1337)
    ap.add_argument("--quick", action="store_true", help="skip the movement tests")
    ap.add_argument("--out", default=None, help="report file (default /tmp/plotter_probe_<time>.txt)")
    args = ap.parse_args()

    stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    log = Report(args.out or f"/tmp/plotter_probe_{stamp}.txt")
    summary = []

    def note(text):
        summary.append(text)

    log(f"PlotterFeeder feedback probe, {datetime.datetime.now().isoformat(timespec='seconds')}")
    log(f"target {args.host}:{args.port}")
    log()

    try:
        # --- connect
        t = time.time()
        try:
            link = Link(args.host, args.port, log)
        except OSError as e:
            log(f"CONNECT FAILED: {e}")
            log("Check: WiFi 'harryplotter' joined? Mac has fixed IP 192.168.4.x? ESP booted with button 2 and LEDs swiping?")
            note(f"connect failed: {e}")
            return
        local_ip = link.sock.getsockname()[0]
        log(f"connected in {time.time() - t:.2f}s, local address {local_ip}")
        time.sleep(1.0)
        link._read()
        log(f"waiting on connect: {link.buf!r}" if link.buf else "nothing waiting on connect (good)")
        link.buf = b""
        log()

        # --- 1. single queries
        log("=== 1. Queries, one at a time")
        answered = {}
        for cmd, meaning in QUERIES:
            r = link.exchange(cmd, 1, 3.0, meaning)
            answered[cmd] = r["lines"][0][1] if r["lines"] else None
            if not r["alive"]:
                note("connection closed during queries")
                return
        got = [c for c, v in answered.items() if v is not None]
        note(f"queries answered: {len(got)}/{len(QUERIES)}")
        for cmd, meaning in QUERIES:
            v = answered[cmd]
            note(f"  {cmd!r:10} {meaning:32} -> {v.decode('latin-1')!r}" if v is not None else f"  {cmd!r:10} {meaning:32} -> NO REPLY")
        if not got:
            note("=> NO FEEDBACK: plotter replies do not come back. Check firmware version and the plotter->ESP data line (RX pin 23).")

        # area for movement tests
        area = parse_ints(answered.get("OH;") or b"")
        if not area or len(area) != 4:
            area = [0, 0, 10000, 7500]
            note(f"using default area {area} (OH not usable)")
        x1, y1, x2, y2 = area
        mx, my = (x1 + x2) // 2, (y1 + y2) // 2

        # --- 2. several queries in one packet
        log("=== 2. Five OA; in one packet (are replies kept apart?)")
        r = link.exchange("OA;" * 5, 5, 4.0, "5x OA")
        note(f"5x OA in one packet -> {len(r['lines'])} replies, {len(r['oks'])} acks, leftover {r['leftover']!r}"
             + ("" if len(r["lines"]) == 5 else " => replies get lost: send one query and wait for its reply"))

        # --- 3. error reporting
        log("=== 3. Error reporting: unknown command, then OE")
        link.exchange("OE;", 1, 3.0, "clear error")
        r = link.exchange("ZZ;OE;", 1, 3.0, "unknown command ZZ then OE")
        v = r["lines"][0][1] if r["lines"] else None
        note(f"error after 'ZZ;' -> OE = {v!r} (1 = unrecognized instruction expected)")

        if not args.quick:
            # --- 4. does OA wait for the movement?
            log("=== 4. OA after a long pen-up move (does the reply wait for the move?)")
            link.exchange(f"PU;PA{x1 + 200},{y1 + 200};OA;", 1, 30.0, "go to lower left")
            r = link.exchange(f"PU;PA{x2 - 200},{y2 - 200};OA;", 1, 30.0, "diagonal to upper right")
            if r["lines"] and r["oks"]:
                ack, rep = r["oks"][0], r["lines"][0][0]
                note(f"long move: ack after {ack:.3f}s, OA reply after {rep:.3f}s, position {r['lines'][0][1]!r}")
                # pen-up moves on a 7550A are fast (~0.4 s across the page), so look at the
                # reply delay of test 5 (many moves) for the clear answer
                note(f"=> OA reply came {rep - ack:.2f}s after the ack (pen-up diagonal takes about 0.4-0.5 s)")
            else:
                note(f"long move: acks {r['oks']}, replies {r['lines']} - incomplete")

            # --- 5. long data, more than one ESP read buffer (254 bytes)
            log("=== 5. 600 bytes of pen-up moves in one packet, then OA, with ESC.B before and after")
            link.exchange(ESC + ".B", 1, 3.0, "ESC.B before")
            moves = ""
            i = 0
            while len(moves) < 600:
                x = x1 + 500 + (i % 2) * (x2 - x1 - 1000)
                moves += f"PA{x},{my + (i % 7) * 100};"
                i += 1
            r = link.exchange("PU;" + moves + "OA;", 1, 60.0, f"{i} moves + OA")
            if r["oks"]:
                note(f"600-byte send: {len(r['oks'])} acks at {[round(t, 2) for t in r['oks']]}, "
                     f"OA reply at {r['lines'][0][0]:.2f}s" if r["lines"] else
                     f"600-byte send: {len(r['oks'])} acks, NO OA reply within 60s")
            link.exchange(ESC + ".B", 1, 3.0, "ESC.B after")

            # --- 6. park
            log("=== 6. Park in the middle and check for errors")
            link.exchange(f"PU;PA{mx},{my};OA;OE;", 2, 30.0, "park + OA + OE")

        # --- 7. final status
        log("=== 7. Final status")
        r = link.exchange("OS;OE;", 2, 3.0, "OS + OE")
        note(f"final OS/OE -> {[l.decode('latin-1') for _, l in r['lines']]}")
        link.close()
    except Exception as e:  # keep the report even if something unexpected happens
        log(f"UNEXPECTED ERROR: {type(e).__name__}: {e}")
        note(f"aborted: {type(e).__name__}: {e}")
    finally:
        log("=" * 60)
        log("SUMMARY")
        for s in summary:
            log(s)
        log()
        log(f"report saved to {log.path}")
        log.save()


if __name__ == "__main__":
    main()
