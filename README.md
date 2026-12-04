# Touchscreen Deadzone Filter

[![Python](https://img.shields.io/badge/Python-3-3776AB?style=for-the-badge&logo=python&logoColor=white)](https://www.python.org/)
[![Linux](https://img.shields.io/badge/Linux-evdev%20%2F%20uinput-FCC624?style=for-the-badge&logo=linux&logoColor=black)](#key-features)
[![Wayland & X11](https://img.shields.io/badge/Wayland_%26_X11-Compatible-1F2937?style=for-the-badge)](#key-features)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg?style=for-the-badge)](LICENSE)
[![CI](https://img.shields.io/github/actions/workflow/status/Airless-KV/touchscreen-deadzone-filter/ci.yml?branch=main&style=for-the-badge&logo=githubactions&logoColor=white&label=CI)](https://github.com/Airless-KV/touchscreen-deadzone-filter/actions/workflows/ci.yml)

Low-latency, driver-level **Linux** utility written in **Python 3** (`evdev`/`uinput`) that lets you keep using a touchscreen with dead digitizer columns, cracked glass, or liquid damage producing erratic **ghost touches** across **Wayland** and **X11**.

Instead of disabling the entire touchscreen, it grabs exclusive access to the raw hardware (`EVIOCGRAB` via `evdev`), filters out contacts originating inside your defined deadzone(s), and exposes a clean virtual touchscreen via `uinput`.

![Touchscreen Deadzone Filter TUI](docs/tui-dashboard.png)

---

## How It Works

```text
+-------------------+   EVIOCGRAB   +-----------------------+
|  Raw Touchscreen  | ------------> |   tdf MT-B Filter     |
| /dev/input/eventN |  (exclusive)  | (raw digitizer space) |
+-------------------+               +-----------+-----------+
                                                |
                                     uinput     |
                                  (virtual dev) |
                                                v
                                 +----------------------------+
                                 |  libinput / Wayland / X11  |
                                 | Hyprland, Sway, GNOME, KDE |
                                 +----------------------------+
```

Because filtering runs in **raw digitizer coordinate space** before the compositor applies display transforms, your deadzones stay locked to the physical screen damage even when rotating a 2-in-1 laptop or tablet across landscape and portrait orientations.

---

## Key Features

- **Wayland & X11 Compatible**: Filters at the Linux kernel `evdev`/`uinput` layer, working transparently across Hyprland, Sway, GNOME, KDE Plasma, Xorg, and TTY consoles.
- **Full Multi-Touch Support (MT Protocol B)**:
  - Even if a ghost touch is hammering continuously in one slot, real fingers touching elsewhere on the screen continue working smoothly.
  - Maintains `BTN_TOUCH` and legacy single-touch compatibility (`ABS_X`, `ABS_Y`) pointing only at valid fingers.
- **Gesture Pass-Through (Default)**:
  - Tracks where each touch **originates**. Touches born inside a deadzone (ghost touches) are blocked, while real human fingers starting outside can smoothly swipe, scroll, or drag across a dead spot without dropping. (Use `--strict-deadzone` to disable pass-through.)
- **Surgical Pinpoint Dots, Rectangles & Allowlist Holes**:
  - **Pinpoint circles**: `--point-radius X Y RADIUS` or `--point-radius-pct X Y RADIUS_PCT` to mute just a ~15–20px dot around a short.
  - **Rectangles & Edges**: `--deadzone X1 Y1 X2 Y2`, `--deadzone-pct X1 Y1 X2 Y2`, or `--edge-left/right/top/bottom PCT`.
  - **Allowlist holes**: Carve clickable holes inside larger deadzones (`--exclude-pct`, `--exclude-circle-pct`, or `[5] AllowHole` in the TUI/web editor).
- **Full-Screen Interactive TUI (`tdf`)**:
  - Run `sudo tdf` with zero flags to launch a 5-tab `curses` TUI with high-resolution `2×4` Unicode Braille screen maps (`\u2800`–`\u28ff`):
    1. `[1] Dashboard` — Hardware/service status, live Braille 2D screen map, saved zones, and auto-tailing compact journal logs.
    2. `[2] Detect` — Live ghost-touch detector with 3-tier sub-pixel heatmap, DBSCAN clustering, `GHOST`/`SWIPE`/`STRAY` classification, overlap-checked saving, and live `--min-hits` tuning.
    3. `[3] Zones & Map` — Dual-pane editor with live map highlighting, `[e]` in-place nudge/resize, `[m]` subsumption & circle merge, `+` add, `c` conditions, `p` profiles, and `t` Pass-Through/Strict toggle.
    4. `[4] Calibrate` — Guided 2-tap corner calibration with adjustable `Auto Safety Padding` (`0.0%`–`10.0%`) and automatic service pause/resume during capture.
    5. `[5] Service` — Naturally sorted device list (`[TOUCH]` / `[VIRTUAL]` / `[OTHER]`), systemd lifecycle controls, uptime, auto-tailing journal logs, and localhost-only web grid tester.
- **Conditional Filtering, Debounced Hot-Reload, Kill-Switch & Profiles**:
  - Optional per-zone conditions (`--min-pressure`, `--min-touch-major`, `--max-duration`).
  - Debounced, SHA-256 hash-checked **hot-reload** (`SIGHUP` / config `mtime`), **filter bypass** (`SIGUSR1` / `[P]` in TUI), and hardware keyboard **kill-switch chord** (`Ctrl+Alt+F12`).
  - **Live telemetry** (`/run/touchscreen-deadzone.stats.json`), **auto-heal** for shifted `/dev/input/eventN` paths on boot, and named **zone profiles** (`touchscreen-deadzone.d/`).
- **Zero-Dependency TUI**: Uses Python's built-in `curses` (requires only `python-evdev`).

---

## Project Structure

```text
touchscreen-deadzone-filter/
├── LICENSE                        # MIT License
├── README.md                      # Documentation, TUI guide, CLI reference, troubleshooting
├── pyproject.toml                 # Package metadata & `tdf` console script
├── install.sh                     # Installs global `/usr/local/bin/tdf` command
├── requirements.txt               # Python dependency (evdev)
├── touch_deadzone_filter.py       # Main entry point & systemd service target
├── docs/
│   └── tui-dashboard.png          # TUI dashboard screenshot
├── touchfilter_app/               # Modular core, grid, service, CLI, and curses TUI
│   ├── __init__.py
│   ├── core.py
│   ├── grid.py
│   ├── service.py
│   ├── cli.py
│   └── tui.py
├── scripts/                       # Helper udev & emergency killswitch scripts
│   ├── 99-tdf-uinput.rules        # Optional rootless /dev/uinput udev rule
│   ├── enable_touchscreen.sh      # Re-enable touchscreen in udev/libinput and modprobe
│   └── disable_touchscreen.sh     # Emergency udev killswitch to block all touchscreen input
└── tests/                         # Unit test suite
    ├── __init__.py
    └── test_filter.py
```

---

## Requirements

- Linux kernel with `evdev` and `uinput` (`sudo modprobe uinput` if `/dev/uinput` is not already present)
- Python 3.9+ and `python-evdev`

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

### 1. Install `tdf` Globally

```bash
git clone https://github.com/Airless-KV/touchscreen-deadzone-filter.git
cd touchscreen-deadzone-filter
./install.sh
```

Or install into an isolated environment via `pipx`:

```bash
pipx install .
```

Launch the full-screen TUI from any directory:

```bash
sudo tdf
```

*(Run `tdf` without `sudo` for read-only status, zone inspection, and launching the localhost web touch-grid test. Hold `Shift` while dragging with the mouse if you want to select and copy text from the TUI.)*

### 2. TUI Keybindings

- **Global:** `1`–`5` / `←` `→` / `Tab` switch tabs • `↑↓` / `PgUpDn` / `Home` / `End` scroll • `w` switch pane focus (Dashboard & Service) • `h`/`l` (`<`/`>`, `0` reset) pan focused logs horizontally • Mouse click/scroll (`Shift`+drag to copy text) • `?` help overlay • `q` quit cleanly
- **Dashboard `[1]`:** `D` Detect • `C` Calibrate • `G` Web Grid • `M` Pass-Through/Strict toggle • `P` Bypass toggle • `R` Restart service
- **Detect `[2]`:** `Space`/`Enter` start or stop capture • `-`/`+` delay • `[`/`]` min-hits • `v` target (`Virt`/`Phys`) • `g` ghosts-only • `a`/`n` all/none • `s` save checked zones
- **Zones `[3]`:** `↑↓`/`jk` move & highlight on map • `/` filter • `+` add (`Circle`/`Rect`/`Edge`/`AllowHole`) • `e` edit in-place (`Arrows`/`hjkl` 1%, `HJKL`/`f` 0.25%, `+/-` resize, `Enter` save, `Esc` revert) • `m` merge subsumed/overlapping circles • `c` conditions • `p` profiles • `Space` mark • `d` delete • `X` clear all • `t` Pass-Through/Strict
- **Calibrate `[4]`:** `Enter`/`Space` start 2-tap wizard • `-`/`+` safety padding (`0.0%`–`10.0%`, step `0.5%`) • `s` save • `r` recalibrate • `Esc` cancel
- **Service `[5]`:** `↑↓`/`jk` select device • `a` toggle `[OTHER]` non-touch devices • `/` filter devices • `e` set `[TOUCH]` device • `i` install/update service • `r` restart • `x` stop • `u` uninstall • `h` hot-reload (`H` when logs focused) • `p` bypass toggle • `g` localhost web grid test & visual zone editor

### 3. Test & Visualize Filtering

```bash
# Check hardware, service, config, telemetry, and deadzone map status:
tdf --status

# Open the full-screen localhost browser touch grid tester & deadzone overlay (no sudo):
tdf --grid-test

# Mute and immediately save a pinpoint circular spot or edge margin:
sudo tdf --point-radius 106 1869 35 --save
sudo tdf --edge-left 10 --save

# Or test filtering live in foreground without saving:
sudo tdf --point-radius-pct 3.1 99.8 1.5 --deadzone-pct 45 45 55 55
```

Press `Ctrl+C` to stop and release the hardware device.

### 4. Run Automatically on Boot (Systemd Service)

```bash
sudo tdf --point-radius 106 1869 35 --install-service
```

Manage saved zones and the background service:

```bash
# View active saved deadzones + visual 2D map
tdf --zones

# Catch new ghost zones while the service is running and selectively add them
sudo tdf --detect --min-hits 20

# Remove multiple zones by index or range
sudo tdf --remove-zone 1,3-5

# Check service status
systemctl status touchscreen-deadzone.service

# Uninstall service
sudo tdf --uninstall-service
```

---

## Optional Rootless Setup

If you want a non-root user in the `input` group to read `/dev/input/event*` and create virtual `/dev/uinput` touchscreens without `sudo` for foreground testing (`tdf --run --config ~/.config/tdf.json`):

```bash
sudo cp scripts/99-tdf-uinput.rules /etc/udev/rules.d/
sudo usermod -aG input "$USER"
sudo udevadm control --reload-rules
sudo udevadm trigger /dev/uinput
```

Log out and back in for the `input` group membership to take effect. *(Modifying `/etc/touchscreen-deadzone.json` and controlling the system-wide systemd unit still require `sudo`.)*

---

## Command Reference

### Modes & UI

| Option | Description |
|---|---|
| `--tui`, `--menu` | Launch full-screen interactive TUI (default when run in a terminal) |
| `--run` | Run foreground `uinput` filter loop directly (without TUI) |
| `--status` | Show device, service, config, telemetry, and deadzone map status |
| `--list` | List input devices and identify touchscreen digitizers |
| `--map` | Display 2D terminal screen map of deadzones |
| `--grid-test` | Launch localhost-only (`127.0.0.1`) browser touch grid & visual zone editor |
| `--port PORT` | HTTP port for `--grid-test` (default: auto) |

### Zone Geometry & Conditions

| Option | Description |
|---|---|
| `--point-radius X Y R` | Circular micro-deadzone in raw units (repeatable) |
| `--point-radius-pct X Y R` | Circular micro-deadzone in percentages `0..100` (repeatable) |
| `--deadzone X1 Y1 X2 Y2` | Rectangular deadzone in raw digitizer coordinates (repeatable) |
| `--deadzone-pct X1 Y1 X2 Y2` | Rectangular deadzone in percentages `0..100` (repeatable) |
| `--edge-left/right/top/bottom PCT` | Ignore a margin percentage along an edge |
| `--exclude-pct X1 Y1 X2 Y2` | Allowlist hole rectangle in `%` inside a blocked zone (repeatable) |
| `--exclude-circle-pct X Y R_PCT` | Allowlist hole circle in `%` inside a blocked zone (repeatable) |
| `--min-pressure N` | Conditional: only drop touches in CLI zones when pressure `< N` |
| `--min-touch-major N` | Conditional: only drop touches in CLI zones when `touch_major < N` |
| `--max-duration SECS` | Conditional: drop touches in CLI zones held longer than `SECS` |
| `--strict-deadzone` | Disable pass-through; drop contacts if they drag into a deadzone |

### Detection, Config & Profiles

| Option | Description |
|---|---|
| `--detect` | Live 3-section ghost-touch detector & heatmap |
| `--min-hits N` | Minimum hits for `--detect` to report a zone (default: `2`) |
| `--delay SECS` | Countdown seconds before `--detect` starts (default: `3`) |
| `--duration SECS` | Auto-stop `--detect` after `N` seconds |
| `--calibrate` | Interactive 2-tap manual boundary calibration wizard |
| `--config PATH` | JSON config path (default: `/etc/touchscreen-deadzone.json`) |
| `--zones` | Show saved deadzones with percentages and visual map |
| `--save` | Save CLI deadzone flags into `--config` and reload/restart service if active |
| `--replace` | With `--save`, replace existing saved zones instead of appending |
| `--remove-zone SPEC` | Remove saved deadzone(s) by index or range (`0` or `1,3-5`) |
| `--clear-zones` | Clear all saved deadzones (use `-y`/`--yes` to skip prompt) |
| `-y`, `--yes` | Skip confirmation prompts (e.g. for `--clear-zones`) |
| `--save-profile NAME` | Snapshot current zones/config into `touchscreen-deadzone.d/<NAME>.json` |
| `--load-profile NAME` | Apply a saved profile from `touchscreen-deadzone.d/` & reload service |
| `--list-profiles` | List saved zone profiles |

### Service & Runtime Controls

| Option | Description |
|---|---|
| `--device <path\|name>` | Select device by path (`/dev/input/event4`) or name substring |
| `--install-service` | Install and enable `touchscreen-deadzone.service` |
| `--uninstall-service` | Stop and remove the systemd service |
| `--print-service` | Print the generated systemd unit file without installing |
| `--reload` | Hot-reload running service config (`SIGHUP`) |
| `--bypass-toggle` | Toggle live filter bypass on running service (`SIGUSR1`) |
| `--killswitch-device DEV` | Explicit keyboard device path/name for `Ctrl+Alt+F12` bypass toggle |
| `--no-killswitch` | Disable hardware `Ctrl+Alt+F12` bypass chord listener |
| `--stats-file PATH` | Live daemon telemetry JSON path (default: `/run/touchscreen-deadzone.stats.json`) |
| `--verbose` | Log passed and filtered touch events |
| `--no-color` | Disable ANSI colors in terminal output |

---

## Running Tests

```bash
python3 -m unittest discover -s tests
# or
pytest
```

---

## Troubleshooting

- **Touchscreen ignored by compositor / desktop**: If you previously blocked your touchscreen via `/etc/udev/rules.d/99-disable-touchscreen.rules` or `/etc/modprobe.d/blacklist-touchscreen.conf`, run `sudo ./scripts/enable_touchscreen.sh` so both the physical and filtered virtual devices can be seen by `libinput`.
- **Emergency killswitch**: Run `sudo ./scripts/disable_touchscreen.sh` to immediately block all touchscreen input via `libinput` udev rules.
- **`Device or resource busy` (`Errno 16`)**: The background systemd service already holds an exclusive grab on the physical touchscreen. Stop it first (`sudo systemctl stop touchscreen-deadzone.service`) before running the filter manually, or omit `--device` when running `--detect` to inspect the filtered virtual device instead.

---

## License

Licensed under the [MIT License](LICENSE).
