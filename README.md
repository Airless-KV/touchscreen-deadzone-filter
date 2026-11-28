# Touchscreen Deadzone Filter

[![Python](https://img.shields.io/badge/Python-3-3776AB?style=for-the-badge&logo=python&logoColor=white)](https://www.python.org/)
[![Linux](https://img.shields.io/badge/Linux-evdev%20%2F%20uinput-FCC624?style=for-the-badge&logo=linux&logoColor=black)](#key-features)
[![Wayland & X11](https://img.shields.io/badge/Wayland_%26_X11-Compatible-1F2937?style=for-the-badge)](#key-features)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg?style=for-the-badge)](LICENSE)

Low-latency, driver-level **Linux** utility written in **Python 3** (`evdev`/`uinput`) that lets you keep using a touchscreen with dead digitizer columns, cracked glass, or liquid damage producing erratic **ghost touches** across **Wayland** and **X11**.

Instead of disabling the entire touchscreen, it grabs exclusive access to the raw hardware (`EVIOCGRAB` via `evdev`), filters out contacts originating inside your defined deadzone(s), and exposes a clean virtual touchscreen via `uinput`.

---

## Key Features

- **Wayland & X11 Compatible**: Filters at the Linux kernel `evdev`/`uinput` layer, so it works transparently across Hyprland, Sway, GNOME, KDE Plasma, Xorg, and consoles.
- **Full Multi-Touch Support (MT Protocol B)**:
  - Even if a ghost touch is hammering continuously in one slot, your real fingers touching elsewhere on the screen continue working smoothly.
  - Maintains `BTN_TOUCH` and legacy single-touch compatibility (`ABS_X`, `ABS_Y`) pointing only at valid fingers.
- **Gesture Pass-Through (Default)**:
  - Tracks where each touch **originates**. Touches born inside a deadzone (ghost touches) are blocked, while real human fingers starting outside can smoothly swipe, scroll, or drag right across a dead spot without dropping. (Use `--strict-deadzone` to disable pass-through.)
- **Surgical Pinpoint Dots & Rectangles**:
  - **Pinpoint circles**: `--point-radius X Y RADIUS` or `--point-radius-pct X Y RADIUS_PCT` to mute just a ~15–20px dot around a short.
  - **Rectangles & Edges**: `--deadzone X1 Y1 X2 Y2`, `--deadzone-pct X1 Y1 X2 Y2`, or `--edge-left/right/top/bottom PCT`.
- **Smart Multi-Zone `--detect`**:
  - Background-ready monitor that grabs the touchscreen so ghost touches can't click your windows while you wait.
  - Clusters **multiple** ghost spots simultaneously.
  - If the systemd service is already running, `--detect` (without `--device`) automatically attaches to the filtered virtual touchscreen so you catch **only new** unblocked ghost touches—and offers to save them straight into `/etc/touchscreen-deadzone.json` and restart the service.
- **Manual 2-Tap Calibration Wizard (`--calibrate`)**:
  - When ghost touches are quiet, tap the top-left and bottom-right boundaries of the damaged region to compute the deadzone automatically.
- **Systemd Service & JSON Config**:
  - Persistent config in `/etc/touchscreen-deadzone.json` and one-command systemd daemon management (`--install-service`, `--zones`, `--remove-zone`, `--clear-zones`).

---

## Project Structure

```text
touchscreen-deadzone-filter/
├── LICENSE                       # MIT License
├── README.md                     # Documentation, CLI options, and troubleshooting
├── requirements.txt              # Python dependency (evdev)
├── touch_deadzone_filter.py      # Main evdev/uinput filter, calibration, and systemd manager
├── test_filter.py                # Unit test suite for MT/ST filtering, clustering, and config I/O
├── enable_touchscreen.sh         # Re-enable touchscreen in udev/libinput and modprobe
└── disable_touchscreen.sh        # Emergency udev killswitch to block all touchscreen input
```

---

## Requirements

- Linux kernel with `evdev` and `uinput` (`sudo modprobe uinput` if `/dev/uinput` is not already present)
- Python 3 + `python-evdev`

```bash
# Arch Linux / CachyOS
sudo pacman -S python-evdev

# Debian / Ubuntu / Linux Mint
sudo apt install python3-evdev

# Fedora
sudo dnf install python3-evdev
```

---

## Quick Start

### 1. Clone the Repository

```bash
git clone https://github.com/Airless-KV/touchscreen-deadzone-filter.git
cd touchscreen-deadzone-filter
```

### 2. Detect Ghost Touch Coordinates

```bash
sudo python3 touch_deadzone_filter.py --detect
```

Leave the screen untouched (you can leave the terminal running in the background while working with a mouse/touchpad). Press `Ctrl+C` once ghost touches have been captured to view all detected clusters and suggested flags.

*(If ghost touches aren't firing right now, run `sudo python3 touch_deadzone_filter.py --calibrate` and tap the boundaries manually.)*

### 3. Test Filtering Live

```bash
# Mute a pinpoint circular spot (Center X=106, Y=1869, Radius=35 raw units):
sudo python3 touch_deadzone_filter.py --point-radius 106 1869 35

# Mute a pinpoint spot using screen percentages (X=3.1%, Y=99.8%, Radius=1.5%):
sudo python3 touch_deadzone_filter.py --point-radius-pct 3.1 99.8 1.5

# Ignore the left 10% edge:
sudo python3 touch_deadzone_filter.py --edge-left 10

# Combine multiple zones:
sudo python3 touch_deadzone_filter.py --point-radius 106 1869 35 --deadzone-pct 45 45 55 55
```

Press `Ctrl+C` to stop and release the hardware device.

### 4. Run Automatically on Boot (Systemd Service)

```bash
sudo python3 touch_deadzone_filter.py --point-radius 106 1869 35 --install-service
```

Manage saved zones and the background service:

```bash
# View active saved deadzones
python3 touch_deadzone_filter.py --zones

# Catch new ghost zones while the service is running and auto-append them
sudo python3 touch_deadzone_filter.py --detect

# Remove a specific zone by index
sudo python3 touch_deadzone_filter.py --remove-zone 1

# Check service status
systemctl status touchscreen-deadzone.service

# Uninstall service
sudo python3 touch_deadzone_filter.py --uninstall-service
```

---

## Command Reference

| Option | Description |
|---|---|
| `--list` | List input devices and identify touchscreen digitizers |
| `--device <path\|name>` | Select device by path (`/dev/input/event4`) or name substring |
| `--detect` | Smart ghost-touch detector & multi-cluster finder |
| `--calibrate` | Interactive 2-tap manual boundary calibration wizard |
| `--point-radius X Y R` | Circular micro-deadzone in raw units (repeatable) |
| `--point-radius-pct X Y R` | Circular micro-deadzone in percentages `0..100` (repeatable) |
| `--deadzone X1 Y1 X2 Y2` | Rectangular deadzone in raw digitizer coordinates (repeatable) |
| `--deadzone-pct X1 Y1 X2 Y2` | Rectangular deadzone in percentages `0..100` (repeatable) |
| `--edge-left/right/top/bottom PCT` | Ignore a margin percentage along an edge |
| `--strict-deadzone` | Disable pass-through; drop contacts if they drag into a deadzone |
| `--config PATH` | JSON config path (default: `/etc/touchscreen-deadzone.json`) |
| `--zones` | Show saved deadzones with their indices |
| `--remove-zone INDEX` | Remove a saved deadzone and restart the service |
| `--clear-zones` | Clear all saved deadzones |
| `--install-service` | Install and enable `touchscreen-deadzone.service` |
| `--uninstall-service` | Stop and remove the systemd service |
| `--print-service` | Print the generated systemd unit file without installing |
| `--verbose` | Log passed and filtered touch events |

---

## Running Tests

```bash
python3 test_filter.py
```

---

## Troubleshooting

- **Touchscreen ignored by compositor / desktop**: If you previously blocked your touchscreen via `/etc/udev/rules.d/99-disable-touchscreen.rules` or `/etc/modprobe.d/blacklist-touchscreen.conf`, run `sudo ./enable_touchscreen.sh` so both the physical and filtered virtual devices can be seen by `libinput`.
- **Emergency killswitch**: Run `sudo ./disable_touchscreen.sh` to immediately block all touchscreen input via `libinput` udev rules.
- **`Device or resource busy` (`Errno 16`)**: The background systemd service already holds an exclusive grab on the physical touchscreen. Stop it first (`sudo systemctl stop touchscreen-deadzone.service`) before running the filter manually, or omit `--device` when running `--detect` to inspect the filtered virtual device instead.

---

## License

Licensed under the [MIT License](LICENSE).
