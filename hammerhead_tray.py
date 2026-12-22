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
import json
import os
import sys
import textwrap
from dataclasses import dataclass, field
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import hammerhead as hh  # noqa: E402

from PyQt6.QtCore import (QObject, QRectF, Qt, QThread, QTimer,  # noqa: E402
                          pyqtSignal, pyqtSlot)
from PyQt6.QtGui import (QActionGroup, QColor, QIcon,  # noqa: E402
                         QPainter, QPainterPath, QPixmap)
from PyQt6.QtWidgets import (QApplication, QFrame, QGridLayout,  # noqa: E402
                             QHBoxLayout, QInputDialog, QLabel, QLineEdit,
                             QMenu, QMessageBox, QPushButton, QSlider,
                             QSpinBox, QStyle, QSystemTrayIcon, QVBoxLayout,
                             QWidget)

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
    (80, QColor(61, 201, 71), "good"),
    (50, QColor(224, 199, 44), "half"),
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


# ----------------------------------------------------------------- window

# Assumed octave centres. Only the order is proven, by ear: cutting the bottom
# five takes the bass away and lifting the top five makes it brighter.
BAND_LABELS = ("31", "62", "125", "250", "500",
               "1k", "2k", "4k", "8k", "16k")

PRESET_FILE = Path(os.environ.get(
    "XDG_CONFIG_HOME", Path.home() / ".config")) / "hammerhead/presets.json"


def load_presets():
    """Saved curves, as name -> ten ints. A broken file must not stop the
    tray from starting, so anything unreadable is dropped with a warning."""
    try:
        raw = json.loads(PRESET_FILE.read_text())
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as error:
        print(f"ignoring {PRESET_FILE}: {error}", file=sys.stderr)
        return {}

    good = {}
    for name, bands in (raw.items() if isinstance(raw, dict) else ()):
        if (isinstance(bands, list) and len(bands) == 10
                and all(isinstance(b, int) and abs(b) <= hh.EQ_LIMIT
                        for b in bands)):
            good[str(name)] = bands
    return good


def save_presets(presets):
    PRESET_FILE.parent.mkdir(parents=True, exist_ok=True)
    # Write beside the target and rename, so an interrupted save cannot leave
    # a half written file where the presets used to be.
    # Key order is the user's chosen order, so it must not be sorted away.
    # json keeps insertion order, and json.loads gives it back the same way.
    temporary = PRESET_FILE.with_suffix(".json.new")
    temporary.write_text(json.dumps(presets, indent=2) + "\n")
    temporary.replace(PRESET_FILE)


class Band(QSlider):
    """A vertical slider you can aim at carelessly.

    Qt only starts a drag when you hit the handle itself, which is a small
    target, and clicking the groove pages by one step instead of going where
    you clicked. Here a click anywhere on the track jumps straight to that
    value and begins dragging, so the whole column is the target.
    """

    def __init__(self):
        super().__init__(Qt.Orientation.Vertical)
        self.setRange(-hh.EQ_LIMIT, hh.EQ_LIMIT)
        self.setTickPosition(QSlider.TickPosition.TicksBothSides)
        self.setTickInterval(1)
        self.setMinimumHeight(150)
        # Wide, so the clickable column is easy to hit. No stylesheet here: a
        # partial one switches QSlider to stylesheet painting and, without
        # every sub-control given a background, it then draws nothing at all.
        self.setMinimumWidth(46)

    def value_at(self, point):
        # Measured from the bottom, because a vertical slider's minimum is
        # at the bottom unless the appearance is inverted.
        return QStyle.sliderValueFromPosition(
            self.minimum(), self.maximum(),
            self.height() - point.y(), self.height())

    def mousePressEvent(self, event):
        if event.button() != Qt.MouseButton.LeftButton:
            super().mousePressEvent(event)
            return
        self.setSliderDown(True)
        self.setValue(self.value_at(event.position().toPoint()))
        event.accept()

    def mouseMoveEvent(self, event):
        if not self.isSliderDown():
            super().mouseMoveEvent(event)
            return
        self.setValue(self.value_at(event.position().toPoint()))
        event.accept()

    def mouseReleaseEvent(self, event):
        if not self.isSliderDown():
            super().mouseReleaseEvent(event)
            return
        self.setSliderDown(False)
        self.sliderReleased.emit()
        event.accept()


class EqWindow(QWidget):
    """Ten sliders and the presets.

    A plain window, not a menu: Wayland will not give a tray icon a grabbing
    popup, but an ordinary window opens perfectly well, and left click opening
    a window is what people expect anyway.

    Nothing here can show the earbuds' real curve, because there is no read for
    it. The sliders show what this program last sent, which is a different and
    weaker claim, and the window says so.
    """

    send_bands = pyqtSignal(list)
    send_preset = pyqtSignal(str)

    def __init__(self):
        super().__init__()
        self.setWindowTitle(f"{APP_NAME} equalizer")
        self.sliders = []
        # name -> button, for showing which curve was last sent. "Last sent",
        # not "current": the earbuds will not say, so until something is sent
        # from here nothing is highlighted, rather than guessing.
        self.buttons = {}
        self.sent_any = False

        self.boxes = []

        outer = QVBoxLayout(self)
        grid = QGridLayout()
        grid.setSpacing(2)
        for column, label in enumerate(BAND_LABELS):
            box = QSpinBox()
            box.setRange(-hh.EQ_LIMIT, hh.EQ_LIMIT)
            box.setAlignment(Qt.AlignmentFlag.AlignCenter)
            box.setButtonSymbols(QSpinBox.ButtonSymbols.NoButtons)

            slider = Band()
            # Typed numbers take effect at once; a drag waits for the handle to
            # be let go, so one gesture is one write instead of one per pixel.
            box.valueChanged.connect(
                lambda v, s=slider: self.from_box(s, v))
            slider.valueChanged.connect(
                lambda v, b=box: self.mirror(b, v))
            slider.sliderReleased.connect(self.apply)

            hertz = QLabel(label)
            hertz.setAlignment(Qt.AlignmentFlag.AlignCenter)

            grid.addWidget(box, 0, column)
            grid.addWidget(slider, 1, column, Qt.AlignmentFlag.AlignHCenter)
            grid.addWidget(hertz, 2, column)
            self.sliders.append(slider)
            self.boxes.append(box)
        outer.addLayout(grid)

        hint = QLabel("dB per band, -4 to +4. Type in a box, or click anywhere "
                      "on a slider. Frequencies are the usual octave centres; "
                      "only the order is confirmed.")
        hint.setWordWrap(True)
        outer.addWidget(hint)

        # Paste a whole curve at once, the way they are written down.
        paste = QHBoxLayout()
        paste.addWidget(QLabel("All ten:"))
        self.line = QLineEdit()
        self.line.setPlaceholderText("4 4 3 -1 -1 0 2 2 2 1")
        self.line.setClearButtonEnabled(True)
        self.line.returnPressed.connect(self.from_line)
        paste.addWidget(self.line, 1)
        go = QPushButton("Apply")
        go.clicked.connect(self.from_line)
        paste.addWidget(go)
        copy = QPushButton("Copy current")
        copy.setToolTip("Put the ten numbers above into the box, to save or "
                        "paste somewhere.")
        copy.clicked.connect(
            lambda: self.line.setText(" ".join(str(v) for v in self.values())))
        paste.addWidget(copy)
        outer.addLayout(paste)

        line = QFrame()
        line.setFrameShape(QFrame.Shape.HLine)
        outer.addWidget(line)

        row = QHBoxLayout()
        row.setSpacing(4)
        for index, name in enumerate(hh.EQ):
            button = QPushButton(name.capitalize())
            button.setToolTip(hh.EQ[name][2])
            button.setCheckable(True)
            button.clicked.connect(lambda _, n=name: self.load(n))
            row.addWidget(button)
            self.buttons[name] = button
            if index == len(hh.EQ_RAZER) - 1:
                row.addSpacing(12)
        outer.addLayout(row)

        # Saved curves live on their own row, rebuilt whenever it changes.
        self.mine = QHBoxLayout()
        self.mine.setSpacing(4)
        outer.addLayout(self.mine)
        self.presets = load_presets()
        self.rebuild_mine()

        save = QPushButton("Save these settings as a preset...")
        save.clicked.connect(self.save_current)
        outer.addWidget(save)

        note = QLabel("The earbuds never report their equalizer, so these "
                      "sliders show what this program last sent, not what the "
                      "earbuds are actually set to. The Razer phone app can "
                      "change it without this knowing.")
        note.setWordWrap(True)
        outer.addWidget(note)

    # -- saved curves

    changed = pyqtSignal()

    def rebuild_mine(self):
        while self.mine.count():
            item = self.mine.takeAt(0)
            widget = item.widget()
            if widget:
                # Unparent at once as well as deleting: deleteLater only runs
                # when the event loop next spins, and until then the old
                # widgets would still be drawn next to the new ones.
                widget.setParent(None)
                widget.deleteLater()
        for name in list(self.buttons):
            if name not in hh.EQ:
                del self.buttons[name]
        if not self.presets:
            empty = QLabel("No saved presets yet.")
            empty.setEnabled(False)
            self.mine.addWidget(empty)
            return
        # Insertion order is the order the user arranged, not alphabetical.
        for name in self.presets:
            button = QPushButton(name)
            button.setToolTip("Right click to reorder, rename or delete.")
            button.setCheckable(True)
            button.clicked.connect(lambda _, n=name: self.load_mine(n))
            button.setContextMenuPolicy(
                Qt.ContextMenuPolicy.CustomContextMenu)
            button.customContextMenuRequested.connect(
                lambda _, n=name, b=button: self.mine_menu(n, b))
            self.mine.addWidget(button)
            self.buttons[name] = button
        self.mine.addStretch(1)
        self.highlight()

    def load_mine(self, name):
        self.set_values(self.presets[name])
        self.apply()

    def mine_menu(self, name, button):
        # A popup from a real window, which Wayland allows; the same thing from
        # the tray icon is what it refuses.
        order = list(self.presets)
        at = order.index(name)
        menu = QMenu(self)
        left = menu.addAction("Move left", lambda: self.move_mine(name, -1))
        left.setEnabled(at > 0)
        right = menu.addAction("Move right", lambda: self.move_mine(name, 1))
        right.setEnabled(at < len(order) - 1)
        menu.addSeparator()
        menu.addAction("Rename...", lambda: self.rename_mine(name))
        menu.addAction("Delete", lambda: self.delete_mine(name))
        menu.exec(button.mapToGlobal(button.rect().bottomLeft()))

    def move_mine(self, name, step):
        order = list(self.presets)
        at = order.index(name)
        target = at + step
        if not 0 <= target < len(order):
            return
        order[at], order[target] = order[target], order[at]
        self.presets = {key: self.presets[key] for key in order}
        self.commit()

    def ask_name(self, title, initial=""):
        while True:
            name, ok = QInputDialog.getText(self, title, "Name:", text=initial)
            name = name.strip()
            if not ok or not name:
                return None
            if name in hh.EQ:
                QMessageBox.warning(self, title, f"'{name}' is a built-in "
                                    "preset name. Pick another.")
                continue
            if name in self.presets and name != initial:
                if QMessageBox.question(
                        self, title, f"Replace the saved preset '{name}'?"
                ) != QMessageBox.StandardButton.Yes:
                    continue
            return name

    def save_current(self):
        name = self.ask_name("Save preset")
        if name:
            self.presets[name] = self.values()
            self.commit()

    def rename_mine(self, name):
        new = self.ask_name("Rename preset", name)
        if new and new != name:
            self.presets[new] = self.presets.pop(name)
            self.commit()

    def delete_mine(self, name):
        if QMessageBox.question(self, "Delete preset",
                                f"Delete '{name}'?") == \
                QMessageBox.StandardButton.Yes:
            self.presets.pop(name, None)
            self.commit()

    def commit(self):
        try:
            save_presets(self.presets)
        except OSError as error:
            QMessageBox.warning(self, "Could not save",
                                f"{PRESET_FILE}: {error.strerror}")
            return
        self.rebuild_mine()
        self.changed.emit()

    # -- sliders

    def mirror(self, box, value):
        """Slider moved: show it in the box without sending anything."""
        box.blockSignals(True)
        box.setValue(value)
        box.blockSignals(False)

    def from_box(self, slider, value):
        """A number was typed: move the slider and send it straight away."""
        slider.blockSignals(True)
        slider.setValue(value)
        slider.blockSignals(False)
        self.apply()

    def from_line(self):
        text = self.line.text().replace(",", " ").split()
        try:
            bands = [int(word) for word in text]
        except ValueError:
            QMessageBox.warning(self, "Equalizer",
                                "Only whole numbers, separated by spaces.")
            return
        if len(bands) != 10:
            QMessageBox.warning(self, "Equalizer",
                                f"Needs exactly 10 numbers, got {len(bands)}.")
            return
        if any(abs(b) > hh.EQ_LIMIT for b in bands):
            QMessageBox.warning(
                self, "Equalizer",
                f"Keep every band between -{hh.EQ_LIMIT} and {hh.EQ_LIMIT}.")
            return
        self.set_values(bands)
        self.apply()

    def values(self):
        return [s.value() for s in self.sliders]

    def set_values(self, bands):
        for slider, box, value in zip(self.sliders, self.boxes, bands):
            for widget in (slider, box):
                widget.blockSignals(True)
                widget.setValue(value)
                widget.blockSignals(False)

    def load(self, name):
        """A built-in goes out under Razer's own preset code, not as a custom
        curve, so it is the same command the command line sends."""
        self.send_preset.emit(name)

    def show_preset(self, name):
        """Reflect a preset that is being sent, without sending it again."""
        self.set_values(hh.EQ[name][1])
        self.sent_any = True
        self.highlight()
        self.changed.emit()

    def selected(self):
        """Name of the curve last sent from here, "custom", or None.

        None means nothing has been sent since this started, so the earbuds'
        equalizer is genuinely unknown: there is no read for it, and the phone
        app can change it. Saying "unknown" is the only honest answer then.
        """
        if not self.sent_any:
            return None
        bands = self.values()
        for name, (_, preset, _) in hh.EQ.items():
            if preset == bands:
                return name
        for name, preset in self.presets.items():
            if preset == bands:
                return name
        return "custom"

    def highlight(self):
        name = self.selected()
        for key, button in self.buttons.items():
            button.setChecked(key == name)

    def apply(self):
        self.sent_any = True
        self.highlight()
        self.changed.emit()
        self.send_bands.emit(self.values())

    def toggle(self):
        if self.isVisible():
            self.hide()
        else:
            self.show()
            self.raise_()
            self.activateWindow()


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

        self.window = EqWindow()
        self.window.send_bands.connect(self.set_bands)
        self.window.send_preset.connect(self.set_eq)
        self.window.changed.connect(self.build_menu)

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
        """Left click opens the equalizer window.

        A window, not a menu. Wayland refuses a grabbing popup unless it has a
        parent surface that has already received input, and a tray icon has no
        window at all, so a menu here can never take the pointer ("Failed to
        create grabbing popup"). An ordinary window has no such restriction.
        The right click menu works because Plasma draws that one itself, over
        D-Bus, from the exported description rather than from our widgets.
        """
        if reason == QSystemTrayIcon.ActivationReason.Trigger:
            self.refresh()
            self.window.toggle()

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

    def fill_eq(self, menu):
        """The preset list, shared by the left click menu and the full one.

        These are plain actions with no tick anywhere, because the earbuds
        never report which preset is loaded and the phone app can change it.
        """
        menu.setToolTipsVisible(True)
        note = menu.addAction("Ticked means last sent from here, not read "
                              "from the earbuds")
        note.setEnabled(False)
        menu.addSeparator()
        chosen = self.window.selected()

        def entry(target, name, label, tip, run):
            action = target.addAction(label)
            action.setToolTip(tip)
            action.setCheckable(True)
            action.setChecked(name == chosen)
            action.setEnabled(self.state.reachable)
            action.triggered.connect(lambda _, n=name: run(n))

        for group in (hh.EQ_RAZER, [n for n in hh.EQ if n not in hh.EQ_RAZER]):
            for name in group:
                entry(menu, name, name.capitalize(), hh.EQ[name][2],
                      self.set_eq)
            if group is hh.EQ_RAZER:
                menu.addSeparator()

        if self.window.presets:
            menu.addSeparator()
            # The order the user arranged in the window.
            for name in self.window.presets:
                entry(menu, name, name, "Saved in the equalizer window.",
                      self.window.load_mine)

        if chosen == "custom":
            menu.addSeparator()
            custom = menu.addAction("Custom (not saved)")
            custom.setCheckable(True)
            custom.setChecked(True)
            custom.setEnabled(False)

        menu.addSeparator()
        edit = menu.addAction("Open equalizer window...", self.window.toggle)
        edit.setToolTip("Ten sliders, and saving your own presets. "
                        "Also opens on left click.")
        return menu

    def build_menu(self):
        self.menu.clear()
        self.menu.setToolTipsVisible(True)
        state = self.state

        head = self.menu.addAction(state.battery_text())
        head.setEnabled(False)

        # "Last sent", never "current": the earbuds do not report their
        # equalizer, so claiming to know it would be a lie.
        chosen = self.window.selected()
        eq_line = self.menu.addAction(
            "Equalizer: not known yet" if chosen is None
            else f"Equalizer: {chosen.capitalize()}  (last sent from here)")
        eq_line.setEnabled(False)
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

        eq = self.menu.addMenu("Equalizer")
        eq.menuAction().setToolTip(
            "Tone presets. Also on left click, for quick switching. The "
            "earbuds never report which one is loaded.")
        self.fill_eq(eq)

        # Readable switches get real state.
        mic = self.menu.addAction("Microphone muted  (in the earbuds, not the app)")
        mic.setToolTip("Mutes the microphone in the earbuds themselves, "
                       "whatever any app thinks. Read back from the device.")
        mic.setCheckable(True)
        mic.setChecked(bool(state.mic_muted))
        mic.setEnabled(state.mic_muted is not None)
        mic.triggered.connect(
            lambda checked: self.set_switch("mic", "off" if checked else "on"))

        # Plasma draws this menu over D-Bus, which carries no tooltips, so any
        # explanation has to be visible text: in the label, or a disabled line.
        dnd = self.menu.addAction("Do not disturb  (calls stay on the phone)")
        dnd.setToolTip("Stops a phone call from taking over the earbuds while "
                       "you are on the 2.4 GHz dongle. The call still rings on "
                       "your phone; it just does not grab the audio.")
        dnd.setCheckable(True)
        dnd.setChecked(bool(state.dnd))
        dnd.setEnabled(state.dnd is not None)
        dnd.triggered.connect(
            lambda checked: self.set_switch("dnd", "on" if checked else "off"))

        # Auto power-off is readable, so show which one is live.
        sleep = self.menu.addMenu("Auto power-off")
        sleep.setToolTipsVisible(True)
        sleep.menuAction().setToolTip(
            "How long the earbuds wait, with nothing playing, before switching "
            "themselves off to save battery.")
        head = sleep.addAction("Time with nothing playing before they switch off")
        head.setEnabled(False)
        sleep.addSeparator()
        group = QActionGroup(sleep)
        group.setExclusive(True)
        current = "off"
        if state.sleep_on and state.timeout_s:
            current = str(state.timeout_s // 60)
        for label, value in SLEEP_CHOICES:
            action = sleep.addAction(label)
            action.setToolTip(
                "Never switch off on their own. They will flatten the battery "
                "if you forget them." if value == "off" else
                f"Switch off after {value} minutes of silence.")
            action.setCheckable(True)
            action.setChecked(state.sleep_on is not None and value == current)
            action.setEnabled(state.reachable)
            group.addAction(action)
            action.triggered.connect(lambda _, v=value: self.set_sleep(v))

        # The rest cannot be read at all. Keep them together and say so.
        blind = self.menu.addMenu("Send setting (no read-back)")
        blind.setToolTipsVisible(True)
        blind.menuAction().setToolTip(
            "The earbuds take these but will not say what they are set to, and "
            "the Razer phone app can change them behind this menu's back. So "
            "they are listed as things to send, not as current settings.")
        note = blind.addAction("The earbuds accept these but never report them")
        note.setEnabled(False)
        for name, pretty, about in (
            ("gestures", "Touch gestures",
             "Tapping the earbuds to play, pause and skip. The triple tap that "
             "swaps 2.4 GHz and Bluetooth keeps working even with this off, so "
             "it cannot strand you in one mode."),
            ("autopause", "Pause when an earbud is out",
             "Pauses playback when you take an earbud out of your ear, and "
             "resumes when you put it back."),
            ("prompts", "Voice prompts",
             "The spoken announcements, such as the \"mic off\" you hear when "
             "muting."),
        ):
            sub = blind.addMenu(pretty)
            sub.setToolTipsVisible(True)
            sub.menuAction().setToolTip(about)
            for line in textwrap.wrap(about, 58):
                caption = sub.addAction(line)
                caption.setEnabled(False)
            sub.addSeparator()
            for word in ("on", "off"):
                action = sub.addAction(word.capitalize())
                action.setToolTip(about)
                action.setEnabled(state.reachable)
                action.triggered.connect(
                    lambda _, n=name, w=word: self.set_switch(n, w))

        self.menu.addSeparator()
        refresh = self.menu.addAction(
            f"Refresh now  (happens every {POLL_MS // 60000} min anyway)",
            self.refresh)
        refresh.setToolTip(
            f"Read the battery and settings again straight away. This happens "
            f"on its own every {POLL_MS // 60000} minutes anyway.")
        quit_action = self.menu.addAction("Quit", self.quit)
        quit_action.setToolTip(
            "Close the tray icon. It does not change anything on the earbuds, "
            "and it will come back at next login.")

    # -- actions

    def set_bands(self, bands):
        """Send ten slider values as a custom curve."""
        def job(buds):
            buds.change((0x18, 0x00, bytes([1, 1, 0, hh.EQ_CUSTOM])))
            buds.ask((0x18, 0x01,
                      bytes([1, 1] + [hh.band_byte(b) for b in bands])))

        self.send("EQ custom", job)

    def set_eq(self, name):
        # Keep the window's sliders honest about what was last sent.
        self.window.show_preset(name)
        code, bands, _ = hh.EQ[name]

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
