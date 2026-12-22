# Hammerhead V3 X HyperSpeed control for Linux

A small command-line tool for Razer's earbuds. One file, Python 3.10+, nothing to install.

**Status:** confirmed working on a V3 X (USB `1532:0a64`) — every read and every write in
the table below has now been tested on real hardware.

## 1. Check compatibility

Plug the charging case into the PC by USB, take both earbuds out, and use 2.4 GHz mode
(triple-tap an earbud to switch away from Bluetooth).

```
sudo python3 hammerhead.py probe
```

If the readings look right, carry on. If not, stop here and keep the output: it is what
is needed to work out the differences.

## 2. Allow use without sudo (once)

```
python3 hammerhead.py rule | sudo tee /etc/udev/rules.d/70-hammerhead.rules
sudo udevadm control --reload-rules
```

Unplug the case and plug it back in.
To undo: `sudo rm /etc/udev/rules.d/70-hammerhead.rules`

## 3. Use it

| Command | What it does |
|---|---|
| `status` | Battery, connection and current settings |
| `eq game` / `music` / `movie` / `flat` | Equalizer preset |
| `eq custom 2 2 1 0 0 0 1 2 2 2` | Your own EQ, ten values from -4 to 4 |
| `sleep 15` | Auto power-off: 5, 15, 30, 45, 60 or `off` |
| `mic on` / `off` | Microphone |
| `dnd on` / `off` | Block phone calls while on 2.4 GHz |
| `gestures on` / `off` | Touch controls |
| `autopause on` / `off` | Pause when an earbud is taken out |
| `prompts on` / `off` | Sound prompts |

Run each as `python3 hammerhead.py <command>`.

"Confirmed" means the setting was read back. "Accepted" means the earbuds said OK, but
there is no known way to read that setting back.

## 4. Tray icon (KDE Plasma)

`hammerhead_tray.py` puts the earbuds in the system tray. It needs PyQt6
(`sudo pacman -S python-pyqt6` on Arch); everything else is the standard library.

```
python3 hammerhead_tray.py                     # run it
python3 hammerhead_tray.py --install-autostart # and start it on login
```

The icon is a pair of earbuds coloured by the lower of the two batteries, because a
fill level inside a small battery glyph is unreadable on a large high-density screen:

| Colour | Battery |
|---|---|
| Green | above 80% |
| Yellow | 51-80% |
| Orange | 21-50% |
| Red | 20% or less |
| Dimmed grey | earbuds not reachable |

Left click refreshes the readings. It cannot open a menu: Wayland only grants a
grabbing popup to a window that has already received input, and a tray icon has no
window, so everything lives in the right click menu, which Plasma draws itself.

It turns red at the same moment it notifies you, and the notification names the exact
percentage for each earbud — the earbuds' own spoken warning does not.

The menu shows real state for the four settings the earbuds will report (battery, mic,
do not disturb, auto power-off). The equalizer, gestures, auto-pause and prompts have no
read command and the Razer phone app can change them over Bluetooth at any time, so they
appear under "Send setting (no read-back)" as actions rather than as ticked boxes: the
tool genuinely does not know their current state and will not pretend otherwise.

Only one copy runs at a time, so autostart plus a manual launch will not give you two
icons. Built for Plasma 6 on Wayland, which uses StatusNotifierItem.

## Not included

Firmware updates and pairing are left out on purpose: those can break the earbuds.

## Credit and license

Protocol work by [HIDConfig](https://github.com/DDQW/HIDConfig) and
[hammerhead-control](https://github.com/abdooay/hammerhead-control).
GPL-3.0-or-later. Unofficial, not affiliated with Razer.
