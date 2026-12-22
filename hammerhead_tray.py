#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""System tray control for Razer Hammerhead V3 X HyperSpeed earbuds.

Built for KDE Plasma 6 on Wayland, where Qt's QSystemTrayIcon talks
StatusNotifierItem over D-Bus, which is what Plasma's tray expects.

Honesty rule, which shapes the whole menu: the earbuds answer six read
requests (connection, battery, mic, do not disturb, auto power-off and its
timeout). They answer nothing about the equalizer, gestures, auto-pause or
prompts. The Razer phone app can change those four over Bluetooth while this
is running, so their real state is simply unknown here. They are offered as
actions that send a value, never as boxes claiming to show one.

Run with --install-autostart to start it on login.
"""

import fcntl
import os
import sys
from dataclasses import dataclass, field
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import hammerhead as hh  # noqa: E402

from PyQt6.QtCore import QObject, QRectF, QThread, QTimer, pyqtSignal, pyqtSlot  # noqa: E402
from PyQt6.QtGui import (QActionGroup, QColor, QIcon, QPainter,  # noqa: E402
                         QPainterPath, QPixmap)
from PyQt6.QtWidgets import QApplication, QMenu, QSystemTrayIcon  # noqa: E402

APP_NAME = "Hammerhead"
POLL_MS = 2 * 60 * 1000
WARN_AT = (20, 10)
ICON_PX = 64

APP_ID = "hammerhead-tray"
AUTOSTART = Path.home() / f".config/autostart/{APP_ID}.desktop"
APPLICATIONS = Path.home() / f".local/share/applications/{APP_ID}.desktop"

# Only the settings the earbuds will actually report back.
SLEEP_CHOICES = [("Off", "off")] + [(f"{m} min", str(m)) for m in hh.SLEEP_MINUTES]


@dataclass
class State:
    """What the earbuds last told us. None means 'it would not say'."""

    reachable: bool = False
    left: int | None = None
    right: int | None = None
    link: tuple[int, int] | None = None
    mic_muted: bool | None = None
    dnd: bool | None = None
    sleep_on: bool | None = None
    timeout_s: int | None = None
    problems: list[str] = field(default_factory=list)

    @property
    def levels(self):
        return [v for v in (self.left, self.right) if v is not None]

    @property
    def lowest(self):
        return min(self.levels) if self.levels else None

    def battery_text(self):
        def one(value):
            return "--" if value is None else f"{value}%"

        if not self.reachable:
            return "Earbuds not reachable"
        return f"Battery: left {one(self.left)}, right {one(self.right)}"


# ------------------------------------------------------------------ worker

class Worker(QObject):
    """All hidraw traffic happens here, on one thread, one request at a time.

    The device handle is opened per job rather than held open, so the command
    line tool keeps working alongside the tray and unplugging the case cannot
    leave a stale descriptor behind.
    """

    ready = pyqtSignal(object)
    finished_write = pyqtSignal(str, str)

    @pyqtSlot()
    def refresh(self):
        state = State()
        try:
            node = hh.find()
        except hh.Error as error:
            state.problems.append(str(error))
            self.ready.emit(state)
            return

        try:
            with hh.Earbuds(node.path) as buds:
                # Ask the cheap question first. If the earbuds are in the case
                # or on Bluetooth every request times out, and six timeouts in
                # a row would make each poll take nine seconds for nothing.
                try:
                    state.link = tuple(buds.value(hh.GET_LINK, 2))
                    state.reachable = True
                except hh.NoAnswer as error:
                    state.problems.append(str(error))
                    self.ready.emit(state)
                    return

                for attr, command, size, convert in (
                    ("battery", hh.GET_BATTERY, 2, None),
                    ("mic_muted", hh.GET_MIC, 1, lambda d: bool(d[0])),
                    ("dnd", hh.GET_DND, 1, lambda d: bool(d[0])),
                    ("sleep_on", hh.GET_SLEEP, 1, lambda d: bool(d[0])),
                    ("timeout_s", hh.GET_TIMEOUT, 2,
                     lambda d: int.from_bytes(d, "big")),
                ):
                    try:
                        data = buds.value(command, size)
                        if attr == "battery":
                            state.left = None if data[0] == 0xFF else data[0]
                            state.right = None if data[1] == 0xFF else data[1]
                        else:
                            setattr(state, attr, convert(data))
                    except hh.Error as error:
                        state.problems.append(f"{attr}: {error}")
        except (hh.Error, OSError) as error:
            state.problems.append(str(error))

        self.ready.emit(state)

    @pyqtSlot(str, object)
    def write(self, label, job):
        """Run one write job: job(buds) does the talking."""
        try:
            node = hh.find()
            with hh.Earbuds(node.path) as buds:
                job(buds)
        except (hh.Error, OSError) as error:
            message = getattr(error, "strerror", None) or str(error)
            self.finished_write.emit(label, message)
            return
        self.finished_write.emit(label, "")


# -------------------------------------------------------------------- icon

# Four steps, not a smooth ramp: a shade off a gradient cannot be read back as
# a number, while four fixed colours can be learned. The red step starts at the
# first warning threshold, so the icon turning red and the notification arriving
# say the same thing. A fifth step would have to sit between green and yellow,
# which are the hardest pair to tell apart at panel size.
LEVELS = (
    (60, QColor(61, 201, 71), "good"),
    (35, QColor(224, 199, 44), "half"),
    (WARN_AT[0], QColor(227, 130, 38), "low"),
    (0, QColor(226, 58, 44), "critical"),
)


def charge_colour(level):
    for floor, colour, _ in LEVELS:
        if level > floor:
            return colour
    return LEVELS[-1][1]


def charge_word(level):
    for floor, _, word in LEVELS:
        if level > floor:
            return word
    return LEVELS[-1][2]


def earbuds_icon(state, offline=None):
    """The earbuds themselves, tinted by charge.

    The shape says which device this is, which a generic battery never did, and
    the colour carries the level. Colour is the right channel for this: a fill
    level inside a 22 px battery is unreadable on a large high density screen,
    whereas a flat colour is legible without leaning in.
    """
    level = state.lowest
    pixmap = QPixmap(ICON_PX, ICON_PX)
    pixmap.fill(QColor(0, 0, 0, 0))

    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)

    if state.reachable and level is not None:
        colour = charge_colour(level)
    else:
        # Not a charge level but a missing one, so it stays off the scale:
        # the scheme's own foreground, dimmed.
        base = offline or QColor(146, 149, 150)
        colour = QColor(base.red(), base.green(), base.blue(), 95)

    for centre, mirror in ((19, True), (45, False)):
        radius = 11
        shape = QPainterPath()
        shape.addEllipse(QRectF(centre - radius, 12, radius * 2, radius * 2))
        width = radius * 0.72
        lean = -radius * 0.25 if mirror else radius * 0.25
        stem = QPainterPath()
        stem.addRoundedRect(
            QRectF(centre - width / 2 + lean, 12 + radius * 1.5, width, 30),
            width / 2, width / 2)
        painter.fillPath(shape.united(stem), colour)

    painter.end()
    icon = QIcon(pixmap)
    icon.setIsMask(False)  # keep our colours; do not let the panel recolour it
    return icon


# --------------------------------------------------------------------- app

class Tray(QObject):
    want_refresh = pyqtSignal()
    want_write = pyqtSignal(str, object)

    def __init__(self, app):
        super().__init__()
        self.app = app
        self.state = State()
        self.warned = set()
        self.busy = False

        self.thread = QThread()
        self.worker = Worker()
        self.worker.moveToThread(self.thread)
        self.want_refresh.connect(self.worker.refresh)
        self.want_write.connect(self.worker.write)
        self.worker.ready.connect(self.on_state)
        self.worker.finished_write.connect(self.on_written)
        self.thread.start()

        self.tray = QSystemTrayIcon(earbuds_icon(self.state, self.offline_colour()))
        self.tray.setToolTip(f"{APP_NAME}: starting")
        self.menu = QMenu()
        self.tray.setContextMenu(self.menu)
        self.tray.activated.connect(self.on_activated)
        self.build_menu()
        self.tray.show()

        self.timer = QTimer(self)
        self.timer.timeout.connect(self.refresh)
        self.timer.start(POLL_MS)
        self.refresh()

    # -- plumbing

    def offline_colour(self):
        """The scheme's foreground, so the unreachable icon suits either panel.
        The four charge colours are fixed; only this one has to adapt."""
        return self.app.palette().windowText().color()

    def refresh(self):
        if not self.busy:
            self.busy = True
            self.want_refresh.emit()

    def send(self, label, job):
        self.want_write.emit(label, job)

    def on_activated(self, reason):
        if reason == QSystemTrayIcon.ActivationReason.Trigger:
            self.refresh()

    @pyqtSlot(object)
    def on_state(self, state):
        self.busy = False
        self.state = state
        self.tray.setIcon(earbuds_icon(state, self.offline_colour()))
        self.tray.setToolTip(self.tooltip())
        self.build_menu()
        self.check_battery()

    @pyqtSlot(str, str)
    def on_written(self, label, error):
        if error:
            self.tray.showMessage(f"{APP_NAME}: {label} failed", error,
                                  QSystemTrayIcon.MessageIcon.Warning, 6000)
        self.refresh()

    def tooltip(self):
        lines = [self.state.battery_text()]
        if self.state.link:
            names = {0: "none", 1: "left", 2: "right", 3: "both"}
            wireless, bluetooth = self.state.link
            lines.append(f"2.4 GHz: {names.get(wireless, '?')}"
                         f"   Bluetooth: {names.get(bluetooth, '?')}")
        if self.state.problems and not self.state.reachable:
            lines.append(self.state.problems[0])
        return "\n".join(lines)

    def check_battery(self):
        level = self.state.lowest
        if level is None:
            return
        for threshold in WARN_AT:
            if level > threshold:
                self.warned.discard(threshold)
            elif threshold not in self.warned:
                self.warned.add(threshold)
                # The earbuds' own warning just says "battery low" with no
                # number, and checking the real figure meant re-pairing to a
                # phone. That is the whole reason this one spells it out.
                self.tray.showMessage(
                    f"Hammerhead battery {charge_word(level)}: {level}%",
                    self.state.battery_text().removeprefix("Battery: "),
                    QSystemTrayIcon.MessageIcon.Warning, 10000)
                break

    # -- menu

    def build_menu(self):
        self.menu.clear()
        state = self.state

        head = self.menu.addAction(state.battery_text())
        head.setEnabled(False)
        if state.link:
            names = {0: "none", 1: "left", 2: "right", 3: "both"}
            info = self.menu.addAction(
                f"2.4 GHz: {names.get(state.link[0], '?')},  "
                f"Bluetooth: {names.get(state.link[1], '?')}")
            info.setEnabled(False)
        if not state.reachable:
            for line in state.problems[:1]:
                note = self.menu.addAction(line)
                note.setEnabled(False)

        self.menu.addSeparator()

        # Equalizer: write only, so these are actions, not a checked set.
        eq = self.menu.addMenu("Equalizer")
        note = eq.addAction("The earbuds do not report the current preset")
        note.setEnabled(False)
        eq.addSeparator()
        for name in hh.EQ:
            action = eq.addAction(name.capitalize())
            action.setEnabled(state.reachable)
            action.triggered.connect(
                lambda _, n=name: self.set_eq(n))

        # Readable switches get real state.
        mic = self.menu.addAction("Microphone muted")
        mic.setCheckable(True)
        mic.setChecked(bool(state.mic_muted))
        mic.setEnabled(state.mic_muted is not None)
        mic.triggered.connect(
            lambda checked: self.set_switch("mic", "off" if checked else "on"))

        dnd = self.menu.addAction("Do not disturb")
        dnd.setCheckable(True)
        dnd.setChecked(bool(state.dnd))
        dnd.setEnabled(state.dnd is not None)
        dnd.triggered.connect(
            lambda checked: self.set_switch("dnd", "on" if checked else "off"))

        # Auto power-off is readable, so show which one is live.
        sleep = self.menu.addMenu("Auto power-off")
        group = QActionGroup(sleep)
        group.setExclusive(True)
        current = "off"
        if state.sleep_on and state.timeout_s:
            current = str(state.timeout_s // 60)
        for label, value in SLEEP_CHOICES:
            action = sleep.addAction(label)
            action.setCheckable(True)
            action.setChecked(state.sleep_on is not None and value == current)
            action.setEnabled(state.reachable)
            group.addAction(action)
            action.triggered.connect(lambda _, v=value: self.set_sleep(v))

        # The rest cannot be read at all. Keep them together and say so.
        blind = self.menu.addMenu("Send setting (no read-back)")
        note = blind.addAction("The earbuds accept these but never report them")
        note.setEnabled(False)
        for name, pretty in (("gestures", "Touch gestures"),
                             ("autopause", "Pause when an earbud is out"),
                             ("prompts", "Voice prompts")):
            sub = blind.addMenu(pretty)
            for word in ("on", "off"):
                action = sub.addAction(word.capitalize())
                action.setEnabled(state.reachable)
                action.triggered.connect(
                    lambda _, n=name, w=word: self.set_switch(n, w))

        self.menu.addSeparator()
        self.menu.addAction("Refresh now", self.refresh)
        self.menu.addAction("Quit", self.quit)

    # -- actions

    def set_eq(self, name):
        code, bands = hh.EQ[name]

        def job(buds):
            buds.change((0x18, 0x00, bytes([1, 1, 0, code])))
            buds.ask((0x18, 0x01, bytes([1, 1] + [hh.band_byte(b) for b in bands])))

        self.send(f"EQ {name}", job)

    def set_switch(self, name, word):
        _, cid, prefix, check, on_value = hh.SWITCHES[name]
        value = bytes([on_value if word == "on" else 1 - on_value])

        def job(buds):
            buds.change((0x18, cid, prefix + value), check,
                        value if check else b"")

        self.send(f"{name} {word}", job)

    def set_sleep(self, value):
        def job(buds):
            if value == "off":
                buds.change((0x07, 0x08, b"\x01\x00"), hh.GET_SLEEP, b"\x00")
            else:
                seconds = (int(value) * 60).to_bytes(2, "big")
                buds.change((0x07, 0x03, seconds), hh.GET_TIMEOUT, seconds)
                buds.change((0x07, 0x08, b"\x01\x01"), hh.GET_SLEEP, b"\x01")

        self.send(f"auto power-off {value}", job)

    def quit(self):
        self.timer.stop()
        self.thread.quit()
        self.thread.wait(3000)
        self.app.quit()


# ------------------------------------------------------------- autostart

def install_autostart():
    """Write both desktop entries.

    The one under applications is not optional decoration: Qt asks the desktop
    portal to resolve APP_ID, and without an indexed entry it fails with "App
    info not found", which leaves notifications showing a generic name and
    icon. The one under autostart is what starts this on login.
    """
    target = Path(__file__).resolve()
    entry = ("[Desktop Entry]\n"
             "Type=Application\n"
             f"Name={APP_NAME} earbuds\n"
             "Comment=Battery and settings for Razer Hammerhead V3 X HyperSpeed\n"
             f"Exec={sys.executable} {target}\n"
             "Icon=audio-headphones\n"
             "Categories=AudioVideo;Settings;\n"
             "Terminal=false\n"
             "StartupNotify=false\n")

    for path, extra in ((APPLICATIONS, ""),
                        (AUTOSTART, "X-GNOME-Autostart-enabled=true\n")):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(entry + extra)
        print(f"Wrote {path}")
    return 0


def only_instance():
    """Hold a lock for the life of the process, so autostart plus a manual
    launch cannot leave two icons in the panel. The handle is deliberately
    leaked: the kernel drops the lock when the process ends."""
    runtime = Path(os.environ.get("XDG_RUNTIME_DIR", "/tmp"))
    handle = open(runtime / "hammerhead-tray.lock", "w")
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return False
    only_instance.handle = handle
    return True


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if "--install-autostart" in argv:
        return install_autostart()
    if argv:
        print(__doc__)
        return 2

    if not only_instance():
        print("The tray icon is already running.", file=sys.stderr)
        return 0

    app = QApplication(sys.argv)
    app.setApplicationName(APP_NAME)
    app.setDesktopFileName(APP_ID)
    app.setQuitOnLastWindowClosed(False)

    if not QSystemTrayIcon.isSystemTrayAvailable():
        print("No system tray is available on this desktop.", file=sys.stderr)
        return 1

    tray = Tray(app)  # noqa: F841  (kept alive for the life of the app)
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
