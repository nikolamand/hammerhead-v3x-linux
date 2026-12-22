#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Control Razer Hammerhead V3 X HyperSpeed earbuds from Linux.

No dependencies beyond Python 3.10+. The charging case is the wireless dongle:
connect it to the PC by USB, take the earbuds out, and use HyperSpeed (2.4 GHz)
mode, not Bluetooth.

The command set was worked out by other people on the Hammerhead V3 HyperSpeed
(the non-X model, USB 1532:0a61). Whether the V3 X answers to the same commands
is exactly what `probe` is for. Protocol credit:
  https://github.com/DDQW/HIDConfig
  https://github.com/abdooay/hammerhead-control

This is unofficial and not affiliated with Razer.
"""

import argparse
import fcntl
import os
import sys
import time
from pathlib import Path

RAZER = 0x1532
REPORT_ID = 0x02
FRAME = 64
CHECKSUM_AT = 62
MAX_DATA = CHECKSUM_AT - 9

STATUS = {0: "pending", 1: "busy", 2: "ok", 3: "rejected",
          4: "earbuds unreachable", 5: "not supported"}

# Read-only requests: (class, id, arguments)
GET_BATTERY = (0x07, 0x80, b"")
GET_TIMEOUT = (0x07, 0x83, b"")
GET_SLEEP = (0x07, 0x88, b"\x01")
GET_MIC = (0x18, 0x84, b"\x01\x02")
GET_DND = (0x18, 0x85, b"\x01")
GET_LINK = (0x18, 0x9A, b"\x01")

# The ten bands are assumed to be the usual octave centres:
#
#   b0   b1   b2    b3    b4    b5   b6   b7   b8   b9
#   31   62   125   250   500   1k   2k   4k   8k   16k   Hz
#
# Confirmed by ear on a V3 X, against flat, one half at a time: cutting b0-b4
# takes the bass away, and lifting b5-b9 makes it brighter. So all ten bands do
# something, whatever Razer's own app chooses to show. The exact centre of each
# band is still an assumption; only the order is proven.
#
# The first three are Razer's, with their own preset codes. Everything after is
# ours and rides on the custom code, which is the same frame "flat" uses.
#
# Genre presets are convention, not measurement: there is no published
# measurement of this model (AutoEq has five other Hammerheads, not this one),
# so these are shaped from what each kind of music leans on, plus the one thing
# reviewers agree on about these earbuds, that the top octave is a little shy.
#
# name: (preset code, ten band values in dB, what it is for)
EQ = {
    "game": (0x01, [2, 2, 3, 4, 1, -1, 2, 3, 3, 3],
             "Razer's own. Footsteps and positional cues."),
    "music": (0x02, [2, 2, -1, -1, -1, -1, 1, 3, 3, 3],
              "Razer's own. Mild bass and treble lift, mids stepped back."),
    "movie": (0x03, [3, 3, 3, -4, -4, -2, 2, 3, 3, 3],
              "Razer's own. Big bottom and top, scooped middle."),
    "flat": (0x1F, [0] * 10,
             "All ten bands at 0 dB. No colouring at all."),
    "bass": (0x1F, [4, 4, 3, 1, -1, -1, 0, 1, 2, 2],
             "Electronic and hip hop. Weight underneath, mids out of the way."),
    "rock": (0x1F, [3, 3, 1, -1, -1, 0, 2, 3, 2, 1],
             "Guitars with bite, without turning cymbals into noise."),
    "vocal": (0x1F, [-1, 0, 0, 1, 2, 3, 3, 2, 1, 1],
              "Ballads and anything carried by a singer. Voice forward."),
    "acoustic": (0x1F, [1, 2, 1, 0, 1, 2, 2, 2, 3, 2],
                 "Country, folk, unplugged. Warm but clear, strings ring."),
    "classical": (0x1F, [0, 1, 1, 0, 0, 1, 1, 1, 2, 2],
                  "Orchestral. Nearly flat on purpose, a little air on top."),
    "jazz": (0x1F, [2, 2, 1, 0, 1, 1, 1, 1, 2, 1],
             "Warm low mids, smooth top, nothing sharp."),
    "podcast": (0x1F, [-3, -3, -2, 0, 2, 3, 3, 2, 1, 0],
                "Speech. Rumble cut hard, presence lifted."),
}

# Razer's own, as opposed to the ones added here.
EQ_RAZER = ("game", "music", "movie", "flat")
EQ_CUSTOM = 0x1F
EQ_LIMIT = 4  # largest value seen in Razer's own presets
SLEEP_MINUTES = (5, 15, 30, 45, 60)


class Error(Exception):
    pass


class NoAnswer(Error):
    pass


# ---------------------------------------------------------------- packets

def checksum(frame):
    value = 0
    for byte in frame[3:CHECKSUM_AT]:
        value ^= byte
    return value


def build(seq, command):
    cls, cid, args = command
    if len(args) > MAX_DATA:
        raise ValueError("arguments too long")
    frame = bytearray(FRAME)
    frame[0] = REPORT_ID
    frame[2] = seq
    frame[6] = len(args)
    frame[7] = cls
    frame[8] = cid
    frame[9:9 + len(args)] = args
    frame[CHECKSUM_AT] = checksum(frame)
    return bytes(frame)


def parse(frame, request):
    """Reply data, or None if this frame is not (yet) the answer to request."""
    if len(frame) != FRAME or not any(frame) or frame[0] != REPORT_ID:
        return None
    if frame[2] != request[2] or frame[7:9] != request[7:9]:
        return None  # an older reply, or a notification
    if frame[CHECKSUM_AT] != checksum(frame):
        return None
    if frame[1] in (0, 1):
        return None
    if frame[1] != 2:
        raise Error(STATUS.get(frame[1], f"error status {frame[1]}"))
    size = min(int.from_bytes(frame[5:7], "big"), MAX_DATA)
    return bytes(frame[9:9 + size])


def band_byte(db):
    """Sign and magnitude: -1 dB is 0x81."""
    return 0x80 | -db if db < 0 else db


# ----------------------------------------------------------------- device

def feature_sizes(descriptor):
    """Map report ID -> feature report size in bytes, from a HID descriptor."""
    bits, at = {}, 0
    report_id = size = count = 0
    while at < len(descriptor):
        head = descriptor[at]
        if head == 0xFE:  # long item: skip it
            at += 3 + (descriptor[at + 1] if at + 1 < len(descriptor) else 0)
            continue
        length = (0, 1, 2, 4)[head & 3]
        value = int.from_bytes(descriptor[at + 1:at + 1 + length], "little")
        at += 1 + length
        kind = head & 0xFC
        if kind == 0x84:
            report_id = value
        elif kind == 0x74:
            size = value
        elif kind == 0x94:
            count = value
        elif kind == 0xB0:
            bits[report_id] = bits.get(report_id, 0) + size * count
    return {key: total // 8 for key, total in bits.items()}


class Node:
    """One /dev/hidraw entry."""

    def __init__(self, sysfs):
        device = (sysfs / "device").resolve()
        info = dict(line.split("=", 1)
                    for line in (device / "uevent").read_text().splitlines()
                    if "=" in line)
        _, vendor, product = info["HID_ID"].split(":")
        self.vendor, self.product = int(vendor, 16), int(product, 16)
        self.name = info.get("HID_NAME", "?")
        self.path = Path("/dev") / sysfs.name
        self.descriptor = (device / "report_descriptor").read_bytes()

    @property
    def is_hammerhead(self):
        return self.vendor == RAZER and "hammerhead" in self.name.lower()

    @property
    def has_control(self):
        # Models put this on different usage pages (V3: ff14, V3 X: ff82), so
        # look for the report itself: feature report 2, 63 bytes plus its ID.
        return feature_sizes(self.descriptor).get(REPORT_ID) == FRAME - 1

    @property
    def usb_id(self):
        return f"{self.vendor:04x}:{self.product:04x}"


def razer_nodes(root=Path("/sys/class/hidraw")):
    found = []
    for entry in sorted(root.glob("hidraw*")):
        try:
            node = Node(entry)
        except (OSError, KeyError, ValueError):
            continue
        if node.vendor == RAZER:
            found.append(node)
    return found


def find():
    hits = [n for n in razer_nodes() if n.is_hammerhead and n.has_control]
    if not hits:
        raise Error("No supported Hammerhead found. Plug the case in by USB, "
                    "then run 'probe' for details.")
    if len(hits) > 1:
        raise Error("More than one Hammerhead is connected. Leave just one plugged in.")
    return hits[0]


class Earbuds:
    def __init__(self, path):
        try:
            self.fd = os.open(path, os.O_RDWR | os.O_CLOEXEC)
        except PermissionError:
            raise Error(f"No permission to open {path}. Do the one-time "
                        "permission step in the README, or use sudo.") from None
        self.counter = os.getpid() % 31

    def __enter__(self):
        return self

    def __exit__(self, *_):
        os.close(self.fd)

    def _feature(self, number, frame):
        # HIDIOCSFEATURE is 6, HIDIOCGFEATURE is 7
        request = (3 << 30) | (FRAME << 16) | (ord("H") << 8) | number
        size = fcntl.ioctl(self.fd, request, frame, True)
        return bytes(frame[:size])

    def ask(self, command, timeout=1.5):
        self.counter = self.counter % 31 + 1
        request = build(0x60 | self.counter, command)
        self._feature(6, bytearray(request))
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            time.sleep(0.06)
            reply = self._feature(7, bytearray([REPORT_ID]) + bytearray(FRAME - 1))
            data = parse(reply, request)
            if data is not None:
                return data
        raise NoAnswer("no answer (are the earbuds out of the case and in "
                       "2.4 GHz mode?)")

    def value(self, command, size):
        """Read a setting: the reply repeats the arguments, then the value."""
        prefix = command[2]
        data = self.ask(command)
        if not data.startswith(prefix) or len(data) < len(prefix) + size:
            raise Error(f"unexpected reply: {data.hex(' ') or 'empty'}")
        return data[len(prefix):len(prefix) + size]

    def change(self, command, check=None, expected=b""):
        """Write a setting; read it back where the device allows it."""
        # A device that can't answer a known question must not be written to.
        self.value(GET_LINK, 2)
        if check:
            self.value(check, len(expected))
        self.ask(command)
        if check and self.value(check, len(expected)) != expected:
            raise Error("the earbuds did not keep the new setting")


# --------------------------------------------------------------- commands

def percent(byte):
    return "not connected" if byte == 0xFF else f"{byte}%"


def on_off(data):
    return "on" if data[0] else "off"


def link_text(data):
    names = {0: "none", 1: "left", 2: "right", 3: "both"}
    return (f"2.4 GHz: {names.get(data[0], hex(data[0]))}, "
            f"Bluetooth: {names.get(data[1], hex(data[1]))}")


READINGS = [
    ("Connected", GET_LINK, 2, link_text),
    ("Battery", GET_BATTERY, 2,
     lambda d: f"left {percent(d[0])}, right {percent(d[1])}"),
    ("Mic muted", GET_MIC, 1, lambda d: "yes" if d[0] else "no"),
    ("Do not disturb", GET_DND, 1, on_off),
    ("Auto power-off", GET_SLEEP, 1, on_off),
    ("Power-off after", GET_TIMEOUT, 2,
     lambda d: f"{int.from_bytes(d, 'big') / 60:g} min"),
]


def show(buds):
    good = 0
    for label, command, size, text in READINGS:
        try:
            print(f"  {label + ':':<17}{text(buds.value(command, size))}")
            good += 1
        except Error as error:
            print(f"  {label + ':':<17}-- {error}")
    return good


def cmd_probe(_):
    nodes = razer_nodes()
    if not nodes:
        raise Error("No Razer USB device found. Is the case plugged in with a "
                    "data-capable cable?")
    print("Razer devices:")
    for node in nodes:
        print(f"  {node.path}  {node.usb_id}  {node.name}  "
              f"control channel: {'yes' if node.has_control else 'no'}")
    hammerheads = [n for n in nodes if n.is_hammerhead]
    if not hammerheads:
        raise Error("None of these calls itself a Hammerhead, so nothing was sent.")
    for node in hammerheads:
        print(f"\nDescriptor of {node.path} ({len(node.descriptor)} bytes):")
        print(f"  {node.descriptor.hex()}")
    node = find()
    print(f"\nAsking {node.path} (read-only, no settings are changed):")
    with Earbuds(node.path) as buds:
        good = show(buds)
    print(f"\n{good} of {len(READINGS)} questions answered.")
    return 0 if good else 1


def cmd_status(_):
    with Earbuds(find().path) as buds:
        return 0 if show(buds) else 1


def cmd_rule(_):
    node = find()
    print("# Lets the logged-in user control the Razer Hammerhead earbuds")
    print(f'SUBSYSTEM=="hidraw", ATTRS{{idVendor}}=="{node.vendor:04x}", '
          f'ATTRS{{idProduct}}=="{node.product:04x}", TAG+="uaccess"')
    return 0


def cmd_eq(args):
    if args.preset == "custom":
        if len(args.bands) != 10:
            raise Error(f"custom needs 10 numbers from -{EQ_LIMIT} to {EQ_LIMIT}")
        code, bands = EQ_CUSTOM, args.bands
        if any(abs(b) > EQ_LIMIT for b in bands):
            raise Error(f"keep every band between -{EQ_LIMIT} and {EQ_LIMIT}")
    else:
        if args.bands:
            raise Error("only 'custom' takes band numbers")
        code, bands, _ = EQ[args.preset]
    with Earbuds(find().path) as buds:
        buds.change((0x18, 0x00, bytes([1, 1, 0, code])))
        buds.ask((0x18, 0x01, bytes([1, 1] + [band_byte(b) for b in bands])))
    print(f"EQ {args.preset}: accepted by the earbuds")
    return 0


def cmd_sleep(args):
    with Earbuds(find().path) as buds:
        if args.minutes == "off":
            buds.change((0x07, 0x08, b"\x01\x00"), GET_SLEEP, b"\x00")
        else:
            seconds = (int(args.minutes) * 60).to_bytes(2, "big")
            buds.change((0x07, 0x03, seconds), GET_TIMEOUT, seconds)
            buds.change((0x07, 0x08, b"\x01\x01"), GET_SLEEP, b"\x01")
    print(f"Auto power-off: {args.minutes}"
          f"{'' if args.minutes == 'off' else ' min'} (confirmed)")
    return 0


# name: (help, id, argument prefix, read-back request, value for "on")
SWITCHES = {
    "mic": ("microphone", 0x04, b"\x01\x02", GET_MIC, 0),
    "dnd": ("block phone calls while on 2.4 GHz", 0x05, b"\x01", GET_DND, 1),
    "gestures": ("touch controls", 0x22, b"\x01", None, 1),
    "autopause": ("pause when an earbud is taken out", 0x1E, b"\x01", None, 1),
    "prompts": ("voice/sound prompts", 0x10, b"\x01\xff", None, 1),
}


def cmd_switch(args):
    _, cid, prefix, check, on_value = SWITCHES[args.command]
    value = bytes([on_value if args.state == "on" else 1 - on_value])
    with Earbuds(find().path) as buds:
        buds.change((0x18, cid, prefix + value), check, value if check else b"")
    print(f"{args.command} {args.state}: "
          f"{'confirmed' if check else 'accepted by the earbuds'}")
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="hammerhead.py", description="Razer Hammerhead V3 X HyperSpeed control")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("probe", help="check compatibility (read-only)").set_defaults(run=cmd_probe)
    sub.add_parser("status", help="battery and current settings").set_defaults(run=cmd_status)
    sub.add_parser("rule", help="print the udev permission rule").set_defaults(run=cmd_rule)

    eq = sub.add_parser("eq", help="equalizer")
    eq.add_argument("preset", choices=[*EQ, "custom"])
    eq.add_argument("bands", nargs="*", type=int, help="10 dB values, for custom only")
    eq.set_defaults(run=cmd_eq)

    sleep = sub.add_parser("sleep", help="auto power-off, in minutes")
    sleep.add_argument("minutes", choices=["off", *map(str, SLEEP_MINUTES)])
    sleep.set_defaults(run=cmd_sleep)

    for name, (text, *_) in SWITCHES.items():
        switch = sub.add_parser(name, help=text)
        switch.add_argument("state", choices=["on", "off"])
        switch.set_defaults(run=cmd_switch)

    args = parser.parse_args(argv)
    try:
        return args.run(args)
    except Error as error:
        print(f"Error: {error}", file=sys.stderr)
    except OSError as error:
        print(f"Error talking to the device: {error.strerror}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
