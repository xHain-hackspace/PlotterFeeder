"""Read simple USB gamepads directly over HID (hidapi), without SDL/pygame.

Needed on macOS, where SDL (pygame) does not list some cheap gamepads at all
even though the system sees them.

Report layout per known pad, found by recording reports while pressing
directions (see --list in explorer_client.py):

  07b5:0312 "USB Game Controllers": 6 bytes
    byte 0, 1  left stick x, y as signed bytes, rest 0, up = negative
    byte 4     low nibble: d-pad, 0 = released, 1 = up, then clockwise
               (2 up-right, 3 right, ... 7 left, 8 up-left);
               high nibble: the four face buttons. 0x80 is taken to be
               button 4 (fire) and 0x40 button 3 (overview), the usual order
               on these pads (0x10 = button 1). Check with --list.
    byte 5     more buttons (not used)

Install: .venv/bin/pip install hidapi
"""

import math

# (vendor id, product id) -> report layout
KNOWN_PADS = {
    (0x07B5, 0x0312): {"x": 0, "y": 1, "hat": 4, "buttons": (4, 0x80), "view": (4, 0x40)},
}

DEADZONE = 64  # of 128: stick must be pushed about half way

# d-pad value -> key(s); two letters = diagonal
HAT_KEYS = {1: "w", 2: "wd", 3: "d", 4: "sd", 5: "s", 6: "sa", 7: "a", 8: "wa"}
# stick: eight sectors of 45 degrees, counter-clockwise from "right"
STICK_KEYS = ["d", "wd", "w", "wa", "a", "sa", "s", "sd"]


def signed(b):
    return b - 256 if b > 127 else b


def report_key(report, layout):
    """Direction of one HID report: 'w'/'a'/'s'/'d', a diagonal like 'wd', or 'x'.
    D-pad wins over the stick."""
    if not report:
        return "x"
    hat = report[layout["hat"]] & 0x0F
    if hat in HAT_KEYS:
        return HAT_KEYS[hat]
    x, y = signed(report[layout["x"]]), signed(report[layout["y"]])
    if max(abs(x), abs(y)) < DEADZONE:
        return "x"
    angle = math.degrees(math.atan2(-y, x))  # stick y: up = negative
    return STICK_KEYS[int(((angle + 22.5) % 360) // 45)]


def report_fire(report, layout):
    """True while one of the buttons is held."""
    index, mask = layout["buttons"]
    return bool(report) and bool(report[index] & mask)


def report_view(report, layout):
    """True while one of the overview buttons is held."""
    index, mask = layout["view"]
    return bool(report) and bool(report[index] & mask)


def find_pad():
    """(vendor, product, name) of the first connected known pad, or None."""
    try:
        import hid
    except ImportError:
        return None
    for d in hid.enumerate():
        key = (d["vendor_id"], d["product_id"])
        if key in KNOWN_PADS:
            return key[0], key[1], d.get("product_string") or "gamepad"
    return None


class HidPad:
    def __init__(self, vendor, product):
        import hid

        self.layout = KNOWN_PADS[(vendor, product)]
        self.dev = hid.device()
        self.dev.open(vendor, product)
        self.dev.set_nonblocking(True)
        self.report = []  # the pad only reports changes, so keep the last state

    def read(self):
        """Newest report (list of ints); consumes everything queued."""
        while True:
            r = self.dev.read(64)
            if not r:
                return self.report
            self.report = r

    def key(self):
        return report_key(self.read(), self.layout)

    def fire(self):
        return report_fire(self.read(), self.layout)

    def view(self):
        return report_view(self.read(), self.layout)

    def close(self):
        self.dev.close()
