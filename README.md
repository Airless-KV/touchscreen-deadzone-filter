# Touchscreen Deadzone Filter (`tdf`)

[![Rust](https://img.shields.io/badge/Rust-Native-000000?style=for-the-badge&logo=rust&logoColor=white)](https://www.rust-lang.org/)
[![Linux](https://img.shields.io/badge/Linux-evdev%20%2F%20uinput-FCC624?style=for-the-badge&logo=linux&logoColor=black)](#key-features)
[![Wayland & X11](https://img.shields.io/badge/Wayland_%26_X11-Compatible-1F2937?style=for-the-badge)](#key-features)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg?style=for-the-badge)](LICENSE)
[![CI](https://img.shields.io/github/actions/workflow/status/Airless-KV/touchscreen-deadzone-filter/ci.yml?branch=main&style=for-the-badge&logo=githubactions&logoColor=white&label=CI)](https://github.com/Airless-KV/touchscreen-deadzone-filter/actions/workflows/ci.yml)

Lightweight, low-latency, driver-level **Linux** utility written in **Rust** (`evdev`/`uinput`) that lets you keep using a touchscreen with dead digitizer columns, cracked glass, or liquid damage producing erratic **ghost touches** across **Wayland** and **X11**.

Instead of disabling the entire touchscreen, `tdf` grabs exclusive access to the raw hardware (`EVIOCGRAB`), filters out contacts originating inside your defined deadzone(s), and exposes a clean virtual touchscreen via `uinput` — packaged as a **single ~2.5 MB native binary** with zero runtime dependencies, a 4-tab `ratatui` TUI, and a **native fullscreen in-app touch grid tester** (no browser or embedded web server required).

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

- **Single Native Rust Binary (~2.5 MB)**: Zero runtime dependencies (no Python, no browser, no HTTP server). Background daemon runs in ~1–3 MB RSS with a zero-busy-wait `poll()` event loop and never initializes GUI/TUI subsystems.
- **Wayland & X11 Compatible**: Filters at the Linux kernel `evdev`/`uinput` layer, working transparently across Hyprland, Sway, GNOME, KDE Plasma, Xorg, and TTY consoles.
- **Full Multi-Touch Support (MT Protocol B + Legacy ST)**:
  - Isolates ghost touches per slot so real fingers touching elsewhere continue working smoothly.
  - Maintains `BTN_TOUCH` and legacy single-touch (`ABS_X`, `ABS_Y`) pointing only at valid fingers.
- **Gesture Pass-Through (Default)**:
  - Tracks where each touch **originates**. Contacts born inside a deadzone (ghost touches) are blocked, while real fingers starting outside can swipe, scroll, or drag across dead spots without dropping. (`--strict-deadzone` disables pass-through.)
- **Surgical Pinpoint Dots, Rectangles & Allowlist Holes**:
  - **Pinpoint circles**: `--point-radius X Y R` or `--point-radius-pct X Y R` to mute just a small spot around a short.
  - **Rectangles & Edges**: `--deadzone`, `--deadzone-pct`, or `--edge-left/right/top/bottom PCT`.
  - **Allowlist holes**: Carve clickable holes inside larger deadzones (`--exclude-pct`, `--exclude-circle-pct`, or tool `4:ALLOW` in the native Grid Test).
- **4-Tab `ratatui` TUI (`sudo tdf`)**:
  1. `[1] Dashboard` — 2×2 layout with **System & Device** diagnostics, framed **Visual Screen Map** (2×4 Unicode Braille with `0%/50%/100%` rulers), **Saved Deadzones**, and auto-tailing **Service Logs** (`w` switches focus).
  2. `[2] Detect` — Live ghost-touch capture, **Live Screen Heatmap**, DBSCAN clustering (`GHOST`/`SWIPE`/`STRAY`), live `--min-hits` tuning, and selective saving.
  3. `[3] Zones & Map` — Saved zone list with live map highlighting, **Selected Zone Details**, `[e]` in-place nudge/resize, `[m]` subsumption & circle merge, `[t]` Pass-Through/Strict toggle, and `[g]` native Grid Test launch.
  4. `[4] Service` — Diagnostics panel (unit state/PID, config writability, active/virtual devices, live counters, `/proc` daemon RSS & CPU) with `S` Start · `T` Stop · `R` Restart · `E` Enable · `I` Install · `H` Reload · `P` Bypass, plus auto-tailing `journalctl` logs with vertical scroll and `h/l/0` horizontal pan.
- **Native Fullscreen Grid Test & Visual Zone Editor (`tdf --grid-test` or `g` in TUI)**:
  - Native Wayland/X11 fullscreen 2D canvas powered by `winit` + `softbuffer` (pure CPU framebuffer — zero GPU/WebView/browser overhead).
  - Live multi-touch trails, deadzone & allow-hole overlays, interactive Circle/Rect/Allow/Delete tools, Undo, Bypass toggle, and direct Save + Hot-Reload.
- **Conditional Filtering, Hot-Reload, Kill-Switch & Profiles**:
  - Per-zone conditions (`--min-pressure`, `--min-touch-major`, `--max-duration`).
  - Debounced content-hash **hot-reload** (`SIGHUP` / config mtime), **filter bypass** (`SIGUSR1` / `P`), and hardware keyboard **kill-switch chord** (`Ctrl+Alt+F12`).
  - **Live telemetry** (`/run/touchscreen-deadzone.stats.json`), **auto-heal** for shifted `/dev/input/eventN` paths on boot, and named **zone profiles** (`touchscreen-deadzone.d/`).

---

## Project Structure

```text
touchscreen-deadzone-filter/
├── Cargo.toml                     # Rust package & optional `gui` feature
├── install.sh                     # Builds release binary & installs `/usr/local/bin/tdf`
├── src/
│   ├── main.rs                    # Entry point
│   ├── cli.rs                     # CLI flags (clap) & command dispatch
│   ├── config.rs                  # JSON config, profiles, telemetry JSON
│   ├── zone.rs                    # Rect/Circle geometry, conditions, consolidation
│   ├── filter.rs                  # Pure MT-B & ST filter engines
│   ├── daemon.rs                  # evdev grab, uinput, poll loop, signals, kill-switch
│   ├── device.rs                  # /dev/input discovery, natural sort, auto-heal
│   ├── detect.rs                  # Live ghost capture, DBSCAN clustering, 2-tap calibrate
│   ├── map.rs                     # 2x4 Unicode Braille screen map renderer
│   ├── service.rs                 # systemd lifecycle, journalctl, /proc RSS/CPU sampler
│   ├── tui.rs                     # 4-tab ratatui TUI
│   └── grid_ui.rs                 # Native fullscreen touch grid & zone editor (winit + softbuffer)
├── docs/
│   └── tui-dashboard.png          # TUI dashboard screenshot
└── scripts/                       # Helper udev & emergency killswitch scripts
    ├── 99-tdf-uinput.rules        # Optional rootless /dev/uinput udev rule
    ├── enable_touchscreen.sh      # Re-enable touchscreen in udev/libinput and modprobe
    └── disable_touchscreen.sh     # Emergency udev killswitch to block all touchscreen input
```

---

## Requirements

- Linux kernel with `evdev` and `uinput` (`sudo modprobe uinput` if `/dev/uinput` is not already present)
- Rust toolchain (`rustup` or `pacman -S rust`) to build from source

---

## Quick Start

### 1. Build & Install `tdf` Globally

```bash
git clone https://github.com/Airless-KV/touchscreen-deadzone-filter.git
cd touchscreen-deadzone-filter
./install.sh
```

For a headless/TTY-only build without the native GUI grid window:

```bash
cargo build --release --no-default-features
```

Launch the 4-tab TUI from anywhere:

```bash
sudo tdf
```

*(Run `tdf` without `sudo` for read-only status, zone inspection, and launching the native fullscreen touch grid tester.)*

### 2. TUI & Grid Test Keybindings

- **Global:** `1`–`4` / `Tab` / `Shift+Tab` switch tabs • `?` help overlay • `q` quit cleanly
- **Dashboard `[1]`:** `w` switch focus (Saved Deadzones / Service Logs) • `↑↓`/`jk` scroll • `h`/`l`/`0` pan logs • `D` Detect • `G` Native Grid Test • `M` Pass-Through/Strict • `P` Bypass • `R` Restart service
- **Detect `[2]`:** `Space`/`Enter` start or stop capture • `[`/`]` min-hits • `v` target (`Virtual`/`Physical`) • `↑↓`/`jk` select • `x` mark • `a`/`n` all/none • `s` save checked clusters
- **Zones & Map `[3]`:** `↑↓`/`jk` select & highlight on map • `e` edit in-place (`Arrows`/`hjkl` 1%, `Shift` 0.25%, `+/-` resize, `Enter` save, `Esc` revert) • `m` merge subsumed/overlapping circles • `d` delete • `X` clear all • `t` Pass-Through/Strict • `g` Native Grid Test
- **Service `[4]`:** `S` Start • `T` Stop • `R` Restart • `E` Enable • `I` Install/Update unit • `H` Hot-Reload (`SIGHUP`) • `P` Bypass (`SIGUSR1`) • `↑↓`/`PgUpDn`/`Home`/`End` scroll logs • `h`/`l`/`<`/`>`/`0` pan logs
- **Native Grid Test (`tdf --grid-test`):** `1` Test • `2` Circle • `3` Rect • `4` Allow Hole • `5` Delete • `u` Undo • `c` Clear trails • `p` Bypass • `s` Save & Reload • `Esc`/`q` Close

### 3. Common CLI Commands

```bash
# Status, saved zones, input devices, and 2D Braille screen map
tdf --status
tdf --zones
tdf --list

# Launch the native fullscreen touch grid tester & visual zone editor
tdf --grid-test

# Save a pinpoint circle or edge margin and hot-reload the running service
sudo tdf --point-radius 106 1869 35 --save
sudo tdf --edge-left 10 --save

# Live ghost detector & 2-tap corner calibration
sudo tdf --detect --min-hits 5 --save
sudo tdf --calibrate

# Install & manage the background systemd service
sudo tdf --install-service
sudo tdf --reload
sudo tdf --bypass-toggle
sudo tdf --uninstall-service

# Profiles & zone cleanup
sudo tdf --save-profile work
sudo tdf --load-profile work
sudo tdf --consolidate
sudo tdf --remove-zone 1,3-5
```

---

## Optional Rootless Setup

To allow a non-root user in the `input` group to read `/dev/input/event*` and create virtual `/dev/uinput` touchscreens for foreground testing (`tdf --run --config ~/.config/tdf.json`):

```bash
sudo cp scripts/99-tdf-uinput.rules /etc/udev/rules.d/
sudo usermod -aG input "$USER"
sudo udevadm control --reload-rules
sudo udevadm trigger /dev/uinput
```

Log out and back in for the `input` group membership to take effect. *(Modifying `/etc/touchscreen-deadzone.json` and managing the system-wide systemd unit still require `sudo`.)*

---

## Command Reference

| Option | Description |
|---|---|
| `--tui`, `--menu` | Launch 4-tab `ratatui` TUI (default when no action flags given) |
| `--run` | Run foreground `evdev`/`uinput` filter daemon directly |
| `--status` | Show service, config, telemetry, and 2D Braille deadzone map |
| `--list` | List input devices and identify touchscreen digitizers |
| `--map`, `--zones` | Display saved deadzones and 2D Braille screen map |
| `--grid-test` | Launch native fullscreen touch grid tester & visual zone editor |
| `--point-radius X Y R` | Circular micro-deadzone in raw units (repeatable) |
| `--point-radius-pct X Y R` | Circular micro-deadzone in percentages `0..100` (repeatable) |
| `--deadzone X1 Y1 X2 Y2` | Rectangular deadzone in raw units (repeatable) |
| `--deadzone-pct X1 Y1 X2 Y2` | Rectangular deadzone in percentages `0..100` (repeatable) |
| `--edge-left/right/top/bottom PCT` | Ignore a margin percentage along an edge |
| `--exclude-pct X1 Y1 X2 Y2` | Allowlist hole rectangle in `%` inside a blocked zone |
| `--exclude-circle-pct X Y R` | Allowlist hole circle in `%` inside a blocked zone |
| `--min-pressure N` / `--min-touch-major N` / `--max-duration SECS` | Optional per-zone conditional filtering |
| `--strict-deadzone` | Disable pass-through; drop contacts if they drag into a deadzone |
| `--detect` (`--min-hits`, `--delay`, `--duration`) | Live ghost-touch detector & DBSCAN clusterer |
| `--calibrate` (`--pad-pct`) | Interactive 2-tap corner calibration wizard |
| `--config PATH` | JSON config path (default: `/etc/touchscreen-deadzone.json`) |
| `--save` / `--replace` / `--remove-zone SPEC` / `--clear-zones` / `--consolidate` | Manage saved deadzones |
| `--save-profile NAME` / `--load-profile NAME` / `--list-profiles` | Manage named zone profiles |
| `--device <path\|name>` | Select device by path (`/dev/input/event4`) or name substring |
| `--install-service` / `--uninstall-service` / `--print-service` | Manage `touchscreen-deadzone.service` |
| `--reload` / `--bypass-toggle` | Send `SIGHUP` hot-reload or `SIGUSR1` bypass toggle to running service |
| `--killswitch-device DEV` / `--no-killswitch` | Configure or disable hardware `Ctrl+Alt+F12` bypass chord |
| `--stats-file PATH` | Daemon telemetry JSON path (default: `/run/touchscreen-deadzone.stats.json`) |
| `--verbose` / `--no-color` | Verbose event logging / disable ANSI colors |

---

## Running Tests

```bash
cargo test
```

---

## Troubleshooting

- **Touchscreen ignored by compositor / desktop**: If you previously blocked your touchscreen via `/etc/udev/rules.d/99-disable-touchscreen.rules` or `/etc/modprobe.d/blacklist-touchscreen.conf`, run `sudo ./scripts/enable_touchscreen.sh`.
- **Emergency killswitch**: Run `sudo ./scripts/disable_touchscreen.sh` to immediately block all touchscreen input via `libinput` udev rules.
- **`Device or resource busy` (`Errno 16`)**: The background systemd service already holds an exclusive grab on the physical touchscreen. Stop it first (`sudo systemctl stop touchscreen-deadzone.service`) before running `--run` manually, or omit `--device` when running `--detect` to inspect the filtered virtual device instead.

---

## License

Licensed under the [MIT License](LICENSE).
