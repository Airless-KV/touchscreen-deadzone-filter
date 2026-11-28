#!/usr/bin/env python3
"""
Touchscreen Deadzone Filter & Ghost Touch Ignorer
-------------------------------------------------
Intercepts raw Linux evdev touchscreen events, creates a virtual uinput
touchscreen, and drops all touches occurring inside specified deadzone(s).

Works transparently across X11, Wayland, GNOME, KDE, Sway, and consoles.
"""

import os
import sys
import time
import json
import math
import shlex
import signal
import argparse
import atexit
from collections import defaultdict, deque
import evdev
from evdev import ecodes, InputDevice, UInput

DEFAULT_CONFIG_PATH = "/etc/touchscreen-deadzone.json"
SERVICE_PATH = "/etc/systemd/system/touchscreen-deadzone.service"


class Deadzone:
    """Represents a rectangular region where touch events should be dropped."""
    def __init__(self, x1, y1, x2, y2, desc=""):
        self.x1 = min(x1, x2)
        self.y1 = min(y1, y2)
        self.x2 = max(x1, x2)
        self.y2 = max(y1, y2)
        self.desc = desc

    def contains(self, x, y):
        if x is None or y is None:
            return False
        return self.x1 <= x <= self.x2 and self.y1 <= y <= self.y2

    def to_dict(self):
        return {"type": "rect", "x1": self.x1, "y1": self.y1, "x2": self.x2, "y2": self.y2, "desc": self.desc}

    def __repr__(self):
        label = f" ({self.desc})" if self.desc else ""
        return f"DeadzoneRect(X: {self.x1}..{self.x2}, Y: {self.y1}..{self.y2}{label})"


class DeadzoneCircle:
    """Represents a circular micro-deadzone defined by center (cx, cy) and radius."""
    def __init__(self, cx, cy, radius, desc=""):
        self.cx = cx
        self.cy = cy
        self.radius = max(1, radius)
        self.desc = desc

    def contains(self, x, y):
        if x is None or y is None:
            return False
        return (x - self.cx) ** 2 + (y - self.cy) ** 2 <= self.radius ** 2

    def to_dict(self):
        return {"type": "circle", "cx": int(self.cx), "cy": int(self.cy), "radius": int(self.radius), "desc": self.desc}

    def __repr__(self):
        label = f" ({self.desc})" if self.desc else ""
        return f"DeadzoneCircle(Center: ({int(self.cx)}, {int(self.cy)}), Radius: {int(self.radius)}{label})"


def zone_from_dict(d):
    if d.get("type") == "circle":
        return DeadzoneCircle(d["cx"], d["cy"], d["radius"], desc=d.get("desc", ""))
    return Deadzone(d["x1"], d["y1"], d["x2"], d["y2"], desc=d.get("desc", ""))


class TouchFilterMT:
    """
    Multi-Touch Protocol B filter engine.
    Drops any contact (slot) originating inside defined deadzones.
    Supports Pass-Through: valid human gestures that started outside the deadzone
    can glide across dead spots without getting dropped (scrolling, dragging).
    """
    def __init__(self, deadzones, has_st_compat=True, allow_pass_through=True, verbose=False):
        self.deadzones = deadzones
        self.has_st_compat = has_st_compat
        self.allow_pass_through = allow_pass_through
        self.verbose = verbose
        self.slots = {}
        self.current_slot = 0
        self.virtual_btn_touch = 0
        self.last_virt_x = None
        self.last_virt_y = None

    def is_in_deadzone(self, x, y):
        return any(dz.contains(x, y) for dz in self.deadzones)

    def get_slot(self, slot_id):
        if slot_id not in self.slots:
            self.slots[slot_id] = {
                'tracking_id': -1,
                'x': None,
                'y': None,
                'props': {},
                'origin_in_deadzone': False,
                'virtual_active': False
            }
        return self.slots[slot_id]

    def process_frame(self, frame_events):
        """Processes a packet of events ending with SYN_REPORT."""
        cur_slot_id = self.current_slot
        frame_slot_events = defaultdict(list)
        other_events = []

        for ev_type, ev_code, ev_val in frame_events:
            if ev_type == ecodes.EV_SYN:
                continue

            if ev_type == ecodes.EV_ABS:
                if ev_code == ecodes.ABS_MT_SLOT:
                    cur_slot_id = ev_val
                    self.current_slot = cur_slot_id
                    continue
                elif ev_code == ecodes.ABS_MT_TRACKING_ID:
                    s = self.get_slot(cur_slot_id)
                    s['tracking_id'] = ev_val
                    frame_slot_events[cur_slot_id].append((ev_type, ev_code, ev_val))
                elif ev_code == ecodes.ABS_MT_POSITION_X:
                    s = self.get_slot(cur_slot_id)
                    s['x'] = ev_val
                    s['props'][ev_code] = ev_val
                    frame_slot_events[cur_slot_id].append((ev_type, ev_code, ev_val))
                elif ev_code == ecodes.ABS_MT_POSITION_Y:
                    s = self.get_slot(cur_slot_id)
                    s['y'] = ev_val
                    s['props'][ev_code] = ev_val
                    frame_slot_events[cur_slot_id].append((ev_type, ev_code, ev_val))
                elif ev_code in (ecodes.ABS_X, ecodes.ABS_Y):
                    # Suppress raw single-touch absolute axes; we synthesize them from valid MT slots
                    continue
                else:
                    s = self.get_slot(cur_slot_id)
                    s['props'][ev_code] = ev_val
                    frame_slot_events[cur_slot_id].append((ev_type, ev_code, ev_val))
            elif ev_type == ecodes.EV_KEY and ev_code == ecodes.BTN_TOUCH:
                # Suppress raw BTN_TOUCH; we synthesize based on virtual slots
                continue
            else:
                other_events.append((ev_type, ev_code, ev_val))

        out_events = []
        last_emitted_slot = None

        for slot_id, s in sorted(self.slots.items()):
            active = (s['tracking_id'] != -1)
            has_coords = (s['x'] is not None and s['y'] is not None)

            # Determine origin when contact first appears
            if active and not s['virtual_active'] and not s['origin_in_deadzone']:
                if has_coords:
                    if self.is_in_deadzone(s['x'], s['y']):
                        s['origin_in_deadzone'] = True

            in_dz = has_coords and self.is_in_deadzone(s['x'], s['y'])

            if self.allow_pass_through:
                # Gestures born outside deadzone remain active when swiping through dead spots
                should_be_virtual_active = active and has_coords and not s['origin_in_deadzone']
            else:
                should_be_virtual_active = active and has_coords and not in_dz

            if should_be_virtual_active:
                if not s['virtual_active']:
                    # Contact entered valid region or newly pressed outside deadzone
                    if last_emitted_slot != slot_id:
                        out_events.append((ecodes.EV_ABS, ecodes.ABS_MT_SLOT, slot_id))
                        last_emitted_slot = slot_id
                    out_events.append((ecodes.EV_ABS, ecodes.ABS_MT_TRACKING_ID, s['tracking_id']))
                    for code, val in s['props'].items():
                        out_events.append((ecodes.EV_ABS, code, val))
                    s['virtual_active'] = True
                    if self.verbose:
                        print(f"[FILTER] Slot {slot_id} VALID DOWN at ({s['x']}, {s['y']})")
                else:
                    # Contact already active on virtual device, forward frame updates
                    if slot_id in frame_slot_events:
                        if last_emitted_slot != slot_id:
                            out_events.append((ecodes.EV_ABS, ecodes.ABS_MT_SLOT, slot_id))
                            last_emitted_slot = slot_id
                        for et, ec, ev in frame_slot_events[slot_id]:
                            if ec != ecodes.ABS_MT_TRACKING_ID:
                                out_events.append((et, ec, ev))
            else:
                if s['virtual_active']:
                    # Contact moved into deadzone (strict mode) or hardware lifted
                    if last_emitted_slot != slot_id:
                        out_events.append((ecodes.EV_ABS, ecodes.ABS_MT_SLOT, slot_id))
                        last_emitted_slot = slot_id
                    out_events.append((ecodes.EV_ABS, ecodes.ABS_MT_TRACKING_ID, -1))
                    s['virtual_active'] = False
                    if self.verbose:
                        reason = "ENTERED DEADZONE" if in_dz else "LIFTED"
                        print(f"[FILTER] Slot {slot_id} RELEASED ({reason})")

                if not active:
                    s['props'].clear()
                    s['x'] = None
                    s['y'] = None
                    s['origin_in_deadzone'] = False

        # Virtual primary finger / single-touch compatibility (ABS_X, ABS_Y)
        active_virt_slots = [s for s in self.slots.values() if s['virtual_active'] and s['x'] is not None and s['y'] is not None]
        if self.has_st_compat:
            if active_virt_slots:
                primary = active_virt_slots[0]
                if primary['x'] != self.last_virt_x:
                    out_events.append((ecodes.EV_ABS, ecodes.ABS_X, primary['x']))
                    self.last_virt_x = primary['x']
                if primary['y'] != self.last_virt_y:
                    out_events.append((ecodes.EV_ABS, ecodes.ABS_Y, primary['y']))
                    self.last_virt_y = primary['y']
            else:
                self.last_virt_x = None
                self.last_virt_y = None

        # Desired BTN_TOUCH state
        desired_btn_touch = 1 if len(active_virt_slots) > 0 else 0
        if desired_btn_touch != self.virtual_btn_touch:
            out_events.append((ecodes.EV_KEY, ecodes.BTN_TOUCH, desired_btn_touch))
            self.virtual_btn_touch = desired_btn_touch

        if out_events:
            out_events.extend(other_events)
            out_events.append((ecodes.EV_SYN, ecodes.SYN_REPORT, 0))

        return out_events


class TouchFilterST:
    """
    Single-Touch filter engine for legacy touchscreens (ABS_X, ABS_Y, BTN_TOUCH).
    """
    def __init__(self, deadzones, verbose=False):
        self.deadzones = deadzones
        self.verbose = verbose
        self.x = None
        self.y = None
        self.raw_btn_touch = 0
        self.virtual_btn_touch = 0
        self.other_props = {}

    def is_in_deadzone(self, x, y):
        return any(dz.contains(x, y) for dz in self.deadzones)

    def process_frame(self, frame_events):
        dirty_coords = False
        other_events = []

        for ev_type, ev_code, ev_val in frame_events:
            if ev_type == ecodes.EV_SYN:
                continue
            if ev_type == ecodes.EV_ABS:
                if ev_code == ecodes.ABS_X:
                    self.x = ev_val
                    dirty_coords = True
                elif ev_code == ecodes.ABS_Y:
                    self.y = ev_val
                    dirty_coords = True
                else:
                    self.other_props[ev_code] = ev_val
            elif ev_type == ecodes.EV_KEY and ev_code == ecodes.BTN_TOUCH:
                self.raw_btn_touch = ev_val
            else:
                other_events.append((ev_type, ev_code, ev_val))

        in_dz = self.is_in_deadzone(self.x, self.y)
        desired_btn_touch = 1 if (self.raw_btn_touch == 1 and not in_dz) else 0

        out_events = []
        if desired_btn_touch == 1:
            if not self.virtual_btn_touch:
                if self.x is not None:
                    out_events.append((ecodes.EV_ABS, ecodes.ABS_X, self.x))
                if self.y is not None:
                    out_events.append((ecodes.EV_ABS, ecodes.ABS_Y, self.y))
                for c, v in self.other_props.items():
                    out_events.append((ecodes.EV_ABS, c, v))
                out_events.append((ecodes.EV_KEY, ecodes.BTN_TOUCH, 1))
                self.virtual_btn_touch = 1
                if self.verbose:
                    print(f"[FILTER] ST VALID DOWN at ({self.x}, {self.y})")
            else:
                if dirty_coords:
                    if self.x is not None:
                        out_events.append((ecodes.EV_ABS, ecodes.ABS_X, self.x))
                    if self.y is not None:
                        out_events.append((ecodes.EV_ABS, ecodes.ABS_Y, self.y))
        else:
            if self.virtual_btn_touch:
                out_events.append((ecodes.EV_KEY, ecodes.BTN_TOUCH, 0))
                self.virtual_btn_touch = 0
                if self.verbose:
                    reason = "ENTERED DEADZONE" if in_dz else "LIFTED"
                    print(f"[FILTER] ST RELEASED ({reason})")

        if out_events:
            out_events.extend(other_events)
            out_events.append((ecodes.EV_SYN, ecodes.SYN_REPORT, 0))

        return out_events


def list_devices():
    """Lists all input devices and identifies touchscreen digitizers."""
    devices = [InputDevice(path) for path in evdev.list_devices()]
    touchscreens = []
    others = []

    for dev in sorted(devices, key=lambda d: d.path):
        caps = dev.capabilities()
        abs_codes = [c[0] if isinstance(c, tuple) else c for c in caps.get(ecodes.EV_ABS, [])]
        key_codes = caps.get(ecodes.EV_KEY, [])
        name_lower = dev.name.lower()

        # Touchpads, trackpoints, mice, keyboards, and our own virtual device are not physical touchscreens
        is_pointer_or_pad = any(k in name_lower for k in ("touchpad", "trackpoint", "mouse", "keyboard", "(deadzone filtered)"))

        # A real touchscreen digitizer MUST have BTN_TOUCH and absolute coordinates (ABS_MT_POSITION_X or ABS_X)
        has_touch_key = ecodes.BTN_TOUCH in key_codes
        has_touch_abs = (ecodes.ABS_MT_POSITION_X in abs_codes or ecodes.ABS_X in abs_codes)

        is_touch = (not is_pointer_or_pad) and has_touch_key and has_touch_abs

        info = {
            'device': dev,
            'is_touch': is_touch,
            'is_mt': ecodes.ABS_MT_POSITION_X in abs_codes,
            'abs_codes': abs_codes
        }

        if is_touch:
            touchscreens.append(info)
        else:
            others.append(info)

    return touchscreens, others


def print_device_list():
    """Prints a friendly list of input devices."""
    touchscreens, others = list_devices()

    print("=" * 70)
    print(" TOUCHSCREEN DEVICES FOUND:")
    print("=" * 70)
    if not touchscreens:
        print("  (No touchscreens detected automatically)")
    for item in touchscreens:
        dev = item['device']
        mt_label = "Multi-Touch (MT-B)" if item['is_mt'] else "Single-Touch"
        print(f"  • {dev.path} : {dev.name} [{mt_label}]")
        # print range
        try:
            x_code = ecodes.ABS_MT_POSITION_X if item['is_mt'] else ecodes.ABS_X
            y_code = ecodes.ABS_MT_POSITION_Y if item['is_mt'] else ecodes.ABS_Y
            x_info = dev.absinfo(x_code)
            y_info = dev.absinfo(y_code)
            if x_info and y_info:
                print(f"    Raw Range: X=[{x_info.min}..{x_info.max}], Y=[{y_info.min}..{y_info.max}]")
        except Exception:
            pass

    print("\n" + "=" * 70)
    print(" OTHER INPUT DEVICES:")
    print("=" * 70)
    for item in others:
        dev = item['device']
        print(f"    {dev.path} : {dev.name}")
    print("=" * 70)


def find_target_device(device_arg=None):
    """Selects target device by path, name match, or auto-detection."""
    touchscreens, others = list_devices()

    if device_arg:
        # Check direct path
        if os.path.exists(device_arg):
            return InputDevice(os.path.realpath(device_arg))

        # Check in touchscreens first, then others
        target_lower = device_arg.lower()
        for item in touchscreens + others:
            dev = item['device']
            if target_lower in dev.name.lower() or target_lower in dev.path.lower():
                return dev

        print(f"Error: Could not find any input device matching '{device_arg}'", file=sys.stderr)
        sys.exit(1)

    # Auto-detection
    if len(touchscreens) == 1:
        dev = touchscreens[0]['device']
        print(f"[*] Auto-selected touchscreen: {dev.name} ({dev.path})")
        return dev
    elif len(touchscreens) > 1:
        print("Multiple touchscreens detected. Please specify one with --device <path|name>:", file=sys.stderr)
        for item in touchscreens:
            print(f"  --device {item['device'].path}  ({item['device'].name})", file=sys.stderr)
        sys.exit(1)
    else:
        print("No touchscreen automatically detected. Use --list to see all devices and pass --device <path>.", file=sys.stderr)
        sys.exit(1)


def find_filtered_virtual_device():
    """Returns our active '(Deadzone Filtered)' virtual InputDevice if the background service is running."""
    for path in evdev.list_devices():
        try:
            dev = InputDevice(path)
            if "(deadzone filtered)" in dev.name.lower():
                return dev
        except Exception:
            pass
    return None


def cluster_hits(coord_counts, merge_dist=60, min_hits=2):
    """Groups raw coordinate hit counts into pinpoint circular deadzone clusters."""
    sorted_pts = sorted(coord_counts.items(), key=lambda kv: kv[1], reverse=True)
    clusters = []

    for (x, y), cnt in sorted_pts:
        placed = False
        for c in clusters:
            dist = math.hypot(x - c['cx'], y - c['cy'])
            if dist <= merge_dist:
                total = c['hits'] + cnt
                c['cx'] = (c['cx'] * c['hits'] + x * cnt) / total
                c['cy'] = (c['cy'] * c['hits'] + y * cnt) / total
                c['hits'] = total
                c['pts'].append((x, y))
                placed = True
                break
        if not placed:
            clusters.append({'cx': float(x), 'cy': float(y), 'hits': cnt, 'pts': [(x, y)]})

    result = []
    for c in clusters:
        if c['hits'] >= min_hits:
            max_r = max((math.hypot(px - c['cx'], py - c['cy']) for px, py in c['pts']), default=0)
            rec_r = max(35, int(math.ceil(max_r)) + 25)
            result.append({
                'cx': int(round(c['cx'])),
                'cy': int(round(c['cy'])),
                'radius': rec_r,
                'hits': c['hits']
            })
    return result


def extract_existing_service_zones():
    """Reads any deadzones currently configured in the systemd service ExecStart line."""
    zones = []
    device_name = None
    if not os.path.exists(SERVICE_PATH):
        return device_name, zones

    try:
        with open(SERVICE_PATH, "r") as f:
            for line in f:
                if line.startswith("ExecStart="):
                    tokens = shlex.split(line[len("ExecStart="):].strip())
                    i = 0
                    while i < len(tokens):
                        tok = tokens[i]
                        if tok == "--device" and i + 1 < len(tokens):
                            device_name = tokens[i + 1]
                            i += 2
                        elif tok == "--point-radius" and i + 3 < len(tokens):
                            zones.append(DeadzoneCircle(float(tokens[i+1]), float(tokens[i+2]), float(tokens[i+3]), desc="migrated"))
                            i += 4
                        elif tok == "--deadzone" and i + 4 < len(tokens):
                            zones.append(Deadzone(int(tokens[i+1]), int(tokens[i+2]), int(tokens[i+3]), int(tokens[i+4]), desc="migrated"))
                            i += 5
                        else:
                            i += 1
    except Exception:
        pass
    return device_name, zones


def load_config(config_path):
    """Loads deadzones and settings from JSON config file."""
    if not os.path.exists(config_path):
        return None
    with open(config_path, "r") as f:
        data = json.load(f)
    zones = [zone_from_dict(z) for z in data.get("zones", [])]
    return {
        "device": data.get("device"),
        "strict_deadzone": data.get("strict_deadzone", False),
        "zones": zones
    }


def save_config(config_path, device_name, zones, strict_deadzone=False):
    """Saves deadzones and settings to JSON config file."""
    data = {
        "device": device_name,
        "strict_deadzone": strict_deadzone,
        "zones": [z.to_dict() for z in zones]
    }
    os.makedirs(os.path.dirname(os.path.abspath(config_path)), exist_ok=True)
    with open(config_path, "w") as f:
        json.dump(data, f, indent=2)


def ensure_service_uses_config(config_path):
    """Updates systemd service to use --config and restarts it."""
    script_path = os.path.abspath(__file__)
    content = f"""[Unit]
Description=Touchscreen Deadzone Filter & Ghost Touch Ignorer
After=systemd-modules-load.service local-fs.target
Wants=systemd-modules-load.service

[Service]
Type=simple
ExecStart=/usr/bin/python3 {script_path} --config {config_path}
Restart=always
RestartSec=3
KillMode=process

[Install]
WantedBy=multi-user.target
"""
    with open(SERVICE_PATH, "w") as f:
        f.write(content)
    os.system("systemctl daemon-reload")
    os.system("systemctl enable --now touchscreen-deadzone.service")
    os.system("systemctl restart touchscreen-deadzone.service")


def get_axis_ranges(device, is_mt):
    """Retrieves (xmin, xmax, ymin, ymax) from device capabilities."""
    caps = device.capabilities()
    abs_dict = dict(caps.get(ecodes.EV_ABS, []))

    x_code = ecodes.ABS_MT_POSITION_X if is_mt else ecodes.ABS_X
    y_code = ecodes.ABS_MT_POSITION_Y if is_mt else ecodes.ABS_Y

    x_info = abs_dict.get(x_code)
    y_info = abs_dict.get(y_code)

    xmin, xmax = (x_info.min, x_info.max) if x_info else (0, 4095)
    ymin, ymax = (y_info.min, y_info.max) if y_info else (0, 4095)
    return xmin, xmax, ymin, ymax


def run_detector(device, config_path=DEFAULT_CONFIG_PATH, explicit_device=False):
    """
    Interactive live coordinate detector & multi-cluster ghost touch finder.
    If the background filter service is already running, automatically attaches
    to the virtual filtered device so ONLY NEW unblocked ghost touches are captured.
    """
    using_virtual = False
    phys_device_name = device.name

    if not explicit_device:
        vdev = find_filtered_virtual_device()
        if vdev is not None:
            device = vdev
            using_virtual = True

    caps = device.capabilities()
    abs_codes = [c[0] if isinstance(c, tuple) else c for c in caps.get(ecodes.EV_ABS, [])]
    is_mt = ecodes.ABS_MT_POSITION_X in abs_codes
    xmin, xmax, ymin, ymax = get_axis_ranges(device, is_mt)

    coord_counts = defaultdict(int)
    recent_coords = deque(maxlen=50)
    total_hits = 0

    print("\n" + "=" * 70)
    print(" GHOST TOUCH DETECTOR & MULTI-ZONE FINDER")
    print(f" Device: {device.name} ({device.path})")
    print(f" Hardware Range: X=[{xmin}..{xmax}], Y=[{ymin}..{ymax}]")
    if using_virtual:
        print(" Mode:   FILTER SERVICE ACTIVE — capturing ONLY NEW ghost touches!")
    print("=" * 70)
    print(" Instructions:")
    print("   • Leave this terminal running in the background.")
    print("   • The screen is grabbed here so new ghost touches won't click windows.")
    print("   • Press Ctrl+C anytime to see ALL detected ghost touch spots.")
    print("=" * 70 + "\n")

    try:
        device.grab()
    except OSError as e:
        print(f"Error: Could not grab {device.path} ({e}).", file=sys.stderr)
        print("Tip: If the background service is running, omit --device so --detect", file=sys.stderr)
        print("     automatically attaches to the filtered virtual touchscreen.", file=sys.stderr)
        sys.exit(1)

    cur_slot = 0
    slot_x = {}
    slot_y = {}
    dirty_slots = set()
    st_x, st_y = None, None
    last_print = 0

    try:
        for event in device.read_loop():
            if event.type == ecodes.EV_ABS:
                if is_mt:
                    if event.code == ecodes.ABS_MT_SLOT:
                        cur_slot = event.value
                    elif event.code == ecodes.ABS_MT_POSITION_X:
                        slot_x[cur_slot] = event.value
                        dirty_slots.add(cur_slot)
                    elif event.code == ecodes.ABS_MT_POSITION_Y:
                        slot_y[cur_slot] = event.value
                        dirty_slots.add(cur_slot)
                else:
                    if event.code == ecodes.ABS_X:
                        st_x = event.value
                    elif event.code == ecodes.ABS_Y:
                        st_y = event.value
            elif event.type == ecodes.EV_SYN and event.code == ecodes.SYN_REPORT:
                reported = []
                if is_mt:
                    for s_id in sorted(dirty_slots):
                        sx, sy = slot_x.get(s_id), slot_y.get(s_id)
                        if sx is not None and sy is not None:
                            reported.append((sx, sy))
                    dirty_slots.clear()
                elif st_x is not None and st_y is not None:
                    reported.append((st_x, st_y))

                for cur_x, cur_y in reported:
                    # Bucket coordinates to 5-unit resolution to keep memory tiny
                    bx = (cur_x // 5) * 5
                    by = (cur_y // 5) * 5
                    coord_counts[(bx, by)] += 1
                    recent_coords.append((cur_x, cur_y))
                    total_hits += 1

                    pct_x = round(((cur_x - xmin) / max(1, (xmax - xmin))) * 100, 1)
                    pct_y = round(((cur_y - ymin) / max(1, (ymax - ymin))) * 100, 1)

                    now = time.time()
                    if now - last_print > 0.3:
                        time_str = time.strftime("%H:%M:%S")
                        print(f"\r[{time_str}] Total hits: {total_hits:4d} | Last: ({cur_x:5d}, {cur_y:5d}) -> ({pct_x:5.1f}%, {pct_y:5.1f}%) | Unique spots: {len(coord_counts)}", end="", flush=True)
                        last_print = now
    except KeyboardInterrupt:
        pass
    finally:
        try:
            device.ungrab()
        except Exception:
            pass

    print("\n\n" + "=" * 70)
    print(" DETECTION SUMMARY")
    print("=" * 70)
    print(f" Total touch hits captured: {total_hits}")

    clusters = cluster_hits(coord_counts, merge_dist=60, min_hits=2)

    if clusters:
        print(f" [!] Detected {len(clusters)} Ghost Touch Zone(s):\n")
        new_zones = []
        for idx, c in enumerate(clusters, start=1):
            pct_x = round(((c['cx'] - xmin) / max(1, (xmax - xmin))) * 100, 1)
            pct_y = round(((c['cy'] - ymin) / max(1, (ymax - ymin))) * 100, 1)
            print(f"   Zone {idx}: Center=({c['cx']}, {c['cy']}) [{pct_x}%, {pct_y}%], Radius={c['radius']} ({c['hits']} hits)")
            new_zones.append(DeadzoneCircle(c['cx'], c['cy'], c['radius'], desc=f"detected-{pct_x}%,{pct_y}%"))

        flags = " ".join(f"--point-radius {int(z.cx)} {int(z.cy)} {int(z.radius)}" for z in new_zones)
        print(f"\n Manual command:")
        print(f"   sudo python3 touch_deadzone_filter.py {flags}")

        if os.geteuid() == 0:
            print()
            has_service = os.path.exists(SERVICE_PATH)
            prompt_msg = (
                f"Add these {len(new_zones)} zone(s) to {config_path} and restart service? [Y/n]: "
                if has_service
                else f"Save these {len(new_zones)} zone(s) to {config_path}? [Y/n]: "
            )
            try:
                ans = input(prompt_msg).strip().lower()
            except EOFError:
                ans = "n"
            if ans in ("", "y", "yes"):
                cfg = load_config(config_path)
                if cfg is None:
                    svc_dev, svc_zones = extract_existing_service_zones()
                    existing_zones = svc_zones
                    dev_name = svc_dev or phys_device_name
                else:
                    existing_zones = cfg["zones"]
                    dev_name = cfg.get("device") or phys_device_name

                existing_zones.extend(new_zones)
                save_config(config_path, dev_name, existing_zones)
                if has_service:
                    ensure_service_uses_config(config_path)
                    print(f"[✓] Saved {len(existing_zones)} total zone(s) to {config_path} and restarted service!")
                else:
                    print(f"[✓] Saved {len(existing_zones)} zone(s) to {config_path}.")
                    print(f"    Run now:         sudo python3 touch_deadzone_filter.py")
                    print(f"    Install on boot: sudo python3 touch_deadzone_filter.py --install-service")
    else:
        print(" No concentrated ghost touch cluster detected (need >= 2 hits).")
        if recent_coords:
            print(f" Last observed touch points: {list(recent_coords)[-5:]}")
    print("=" * 70)


def run_calibrate(device):
    """
    Interactive 2-tap calibration wizard.
    Allows user to manually tap the corners of the damaged area when ghost touches are not active.
    """
    caps = device.capabilities()
    abs_codes = [c[0] if isinstance(c, tuple) else c for c in caps.get(ecodes.EV_ABS, [])]
    is_mt = ecodes.ABS_MT_POSITION_X in abs_codes
    xmin, xmax, ymin, ymax = get_axis_ranges(device, is_mt)

    print("\n" + "=" * 70)
    print(" MANUAL DEADZONE CALIBRATION WIZARD")
    print(f" Device: {device.name} ({device.path})")
    print("=" * 70)
    print(" If ghost touches are intermittent or not firing right now, you can")
    print(" define the deadzone by tapping the boundaries of the damaged area.")
    print("=" * 70)

    try:
        device.grab()
    except Exception as e:
        print(f"Warning: Could not grab device exclusively: {e}")

    points = []
    prompts = [
        "STEP 1: Tap the TOP-LEFT corner of the damaged area (then lift finger)...",
        "STEP 2: Tap the BOTTOM-RIGHT corner of the damaged area (then lift finger)..."
    ]

    for step_num, prompt in enumerate(prompts, start=1):
        print(f"\n[+] {prompt}")
        cur_x, cur_y = None, None
        last_valid_x, last_valid_y = None, None
        is_down = False

        for event in device.read_loop():
            if event.type == ecodes.EV_ABS:
                if (is_mt and event.code == ecodes.ABS_MT_POSITION_X) or (not is_mt and event.code == ecodes.ABS_X):
                    cur_x = event.value
                elif (is_mt and event.code == ecodes.ABS_MT_POSITION_Y) or (not is_mt and event.code == ecodes.ABS_Y):
                    cur_y = event.value
                elif is_mt and event.code == ecodes.ABS_MT_TRACKING_ID:
                    if event.value != -1:
                        is_down = True
                    else:
                        if is_down and last_valid_x is not None and last_valid_y is not None:
                            points.append((last_valid_x, last_valid_y))
                            break
                        is_down = False
            elif event.type == ecodes.EV_KEY and event.code == ecodes.BTN_TOUCH:
                if event.value == 1:
                    is_down = True
                elif event.value == 0:
                    if is_down and last_valid_x is not None and last_valid_y is not None:
                        points.append((last_valid_x, last_valid_y))
                        break
                    is_down = False
            elif event.type == ecodes.EV_SYN and event.code == ecodes.SYN_REPORT:
                if is_down and cur_x is not None and cur_y is not None:
                    last_valid_x = cur_x
                    last_valid_y = cur_y
                    pct_x = round(((cur_x - xmin) / max(1, (xmax - xmin))) * 100, 1)
                    pct_y = round(((cur_y - ymin) / max(1, (ymax - ymin))) * 100, 1)
                    print(f"\r  Holding at: ({cur_x}, {cur_y}) -> ({pct_x}%, {pct_y}%)  ", end="", flush=True)

        pt_x, pt_y = points[-1]
        pct_x = round(((pt_x - xmin) / max(1, (xmax - xmin))) * 100, 1)
        pct_y = round(((pt_y - ymin) / max(1, (ymax - ymin))) * 100, 1)
        print(f"\n  [✓] Recorded Point {step_num}: ({pt_x}, {pt_y}) -> ({pct_x}%, {pct_y}%)")
        time.sleep(0.5)

    try:
        device.ungrab()
    except Exception:
        pass

    # Compute bounding box with 2% padding
    p1, p2 = points[0], points[1]
    rx1, rx2 = min(p1[0], p2[0]), max(p1[0], p2[0])
    ry1, ry2 = min(p1[1], p2[1]), max(p1[1], p2[1])

    # 2% padding
    pad_x = int(((xmax - xmin) * 0.02))
    pad_y = int(((ymax - ymin) * 0.02))
    fx1, fx2 = max(xmin, rx1 - pad_x), min(xmax, rx2 + pad_x)
    fy1, fy2 = max(ymin, ry1 - pad_y), min(ymax, ry2 + pad_y)

    pct_x1 = max(0.0, round(((fx1 - xmin) / max(1, (xmax - xmin))) * 100, 1))
    pct_x2 = min(100.0, round(((fx2 - xmin) / max(1, (xmax - xmin))) * 100, 1))
    pct_y1 = max(0.0, round(((fy1 - ymin) / max(1, (ymax - ymin))) * 100, 1))
    pct_y2 = min(100.0, round(((fy2 - ymin) / max(1, (ymax - ymin))) * 100, 1))

    print("\n" + "=" * 70)
    print(" CALIBRATION COMPLETE!")
    print("=" * 70)
    print(f" Deadzone Bounding Box: X=[{fx1}..{fx2}], Y=[{fy1}..{fy2}]")
    print(f" Screen Percentage:     X=[{pct_x1}%..{pct_x2}%], Y=[{pct_y1}%..{pct_y2}%]")
    print("=" * 70)
    print(" Recommended Commands:\n")
    print(f" 1. Test it live:")
    print(f"    sudo python3 touch_deadzone_filter.py --device {device.path} --deadzone-pct {pct_x1} {pct_y1} {pct_x2} {pct_y2}\n")
    print(f" 2. Install on boot:")
    print(f"    sudo python3 touch_deadzone_filter.py --device {device.path} --deadzone-pct {pct_x1} {pct_y1} {pct_x2} {pct_y2} --install-service")
    print("=" * 70)


def build_deadzones(args, xmin, xmax, ymin, ymax):
    """Compiles all raw, percentage, edge, and pinpoint deadzones into a list."""
    deadzones = []

    # Raw rectangular deadzones: 4 numbers per region
    if args.deadzone:
        for dz in args.deadzone:
            if len(dz) == 4:
                deadzones.append(Deadzone(dz[0], dz[1], dz[2], dz[3], desc="raw-coords"))

    # Percentage rectangular deadzones: [x1%, y1%, x2%, y2%]
    if args.deadzone_pct:
        for dz in args.deadzone_pct:
            if len(dz) == 4:
                rx1 = int(xmin + (dz[0] / 100.0) * (xmax - xmin))
                ry1 = int(ymin + (dz[1] / 100.0) * (ymax - ymin))
                rx2 = int(xmin + (dz[2] / 100.0) * (xmax - xmin))
                ry2 = int(ymin + (dz[3] / 100.0) * (ymax - ymin))
                deadzones.append(Deadzone(rx1, ry1, rx2, ry2, desc=f"{dz[0]}%-{dz[2]}% X, {dz[1]}%-{dz[3]}% Y"))

    # Pinpoint circle deadzones (raw coordinates): [cx, cy, radius]
    if args.point_radius:
        for pt in args.point_radius:
            if len(pt) == 3:
                deadzones.append(DeadzoneCircle(pt[0], pt[1], pt[2], desc="pinpoint-raw"))

    # Pinpoint circle deadzones (percentage): [cx_pct, cy_pct, radius_pct]
    if args.point_radius_pct:
        for pt in args.point_radius_pct:
            if len(pt) == 3:
                cx = int(xmin + (pt[0] / 100.0) * (xmax - xmin))
                cy = int(ymin + (pt[1] / 100.0) * (ymax - ymin))
                # Average coordinate scale for uniform pixel radius
                scale = ((xmax - xmin) + (ymax - ymin)) / 200.0
                radius = max(5, int(pt[2] * scale))
                deadzones.append(DeadzoneCircle(cx, cy, radius, desc=f"pinpoint-{pt[0]}%,{pt[1]}%-r{pt[2]}%"))

    # Edge deadzones
    if args.edge_left:
        pct = args.edge_left
        rx = int(xmin + (pct / 100.0) * (xmax - xmin))
        deadzones.append(Deadzone(xmin, ymin, rx, ymax, desc=f"left {pct}%"))

    if args.edge_right:
        pct = args.edge_right
        rx = int(xmax - (pct / 100.0) * (xmax - xmin))
        deadzones.append(Deadzone(rx, ymin, xmax, ymax, desc=f"right {pct}%"))

    if args.edge_top:
        pct = args.edge_top
        ry = int(ymin + (pct / 100.0) * (ymax - ymin))
        deadzones.append(Deadzone(xmin, ymin, xmax, ry, desc=f"top {pct}%"))

    if args.edge_bottom:
        pct = args.edge_bottom
        ry = int(ymax - (pct / 100.0) * (ymax - ymin))
        deadzones.append(Deadzone(xmin, ry, xmax, ymax, desc=f"bottom {pct}%"))

    return deadzones


def generate_systemd_service(cmd_args):
    """Generates a systemd service unit string."""
    script_path = os.path.abspath(__file__)
    # Reconstruct execution arguments safely
    filtered_args = [a for a in cmd_args if a not in ('--install-service', '--uninstall-service', '--print-service')]
    joined_args = (" " + shlex.join(filtered_args)) if filtered_args else ""
    exec_cmd = f"/usr/bin/python3 {shlex.quote(script_path)}{joined_args}"

    content = f"""[Unit]
Description=Touchscreen Deadzone Filter & Ghost Touch Ignorer
After=systemd-modules-load.service local-fs.target
Wants=systemd-modules-load.service

[Service]
Type=simple
ExecStart={exec_cmd}
Restart=always
RestartSec=3
KillMode=process

[Install]
WantedBy=multi-user.target
"""
    return content


def install_service(cmd_args):
    """Installs and enables the systemd service."""
    if os.geteuid() != 0:
        print("Error: Installing systemd service requires root privileges. Please run with sudo.", file=sys.stderr)
        sys.exit(1)

    service_content = generate_systemd_service(cmd_args)
    service_path = "/etc/systemd/system/touchscreen-deadzone.service"

    with open(service_path, "w") as f:
        f.write(service_content)

    os.system("systemctl daemon-reload")
    os.system("systemctl enable --now touchscreen-deadzone.service")
    print(f"[✓] Installed and started service at {service_path}")
    print("[✓] Status:")
    os.system("systemctl status touchscreen-deadzone.service --no-pager")


def uninstall_service():
    """Stops and removes the systemd service."""
    if os.geteuid() != 0:
        print("Error: Uninstalling systemd service requires root privileges. Please run with sudo.", file=sys.stderr)
        sys.exit(1)

    service_path = "/etc/systemd/system/touchscreen-deadzone.service"
    os.system("systemctl stop touchscreen-deadzone.service")
    os.system("systemctl disable touchscreen-deadzone.service")
    if os.path.exists(service_path):
        os.remove(service_path)
    os.system("systemctl daemon-reload")
    print("[✓] Service successfully uninstalled.")


def main():
    parser = argparse.ArgumentParser(
        description="Touchscreen Deadzone Filter: Ignore ghost touches and deadzones on Linux.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  1. Find your touchscreen and test for ghost touches:
     sudo python3 touch_deadzone_filter.py --detect

  2. Ignore a 200px cracked stripe on the top of the screen:
     sudo python3 touch_deadzone_filter.py --deadzone 0 0 4095 500

  3. Ignore the left 15% edge of the touchscreen:
     sudo python3 touch_deadzone_filter.py --edge-left 15

  4. Ignore a box defined by percentages (X: 10%..30%, Y: 40%..60%):
     sudo python3 touch_deadzone_filter.py --deadzone-pct 10 40 30 60

  5. Install as a persistent background service on boot:
     sudo python3 touch_deadzone_filter.py --edge-left 15 --install-service
        """
    )

    parser.add_argument("--list", action="store_true", help="List all input devices and identify touchscreens")
    parser.add_argument("--device", type=str, help="Touchscreen path (e.g. /dev/input/event4) or name substring")
    parser.add_argument("--detect", action="store_true", help="Interactive mode to detect touch coordinates and ghost touches")
    parser.add_argument("--calibrate", action="store_true", help="Manual 2-tap calibration wizard to define deadzone by touching edges")
    parser.add_argument("--deadzone", nargs=4, type=int, action="append", metavar=("X1", "Y1", "X2", "Y2"), help="Raw coordinate deadzone bounding box (can specify multiple)")
    parser.add_argument("--deadzone-pct", nargs=4, type=float, action="append", metavar=("X1", "Y1", "X2", "Y2"), help="Percentage-based deadzone [0..100] (can specify multiple)")
    parser.add_argument("--point-radius", nargs=3, type=float, action="append", metavar=("X", "Y", "RADIUS"), help="Pinpoint circular micro-deadzone in raw units (Center X, Center Y, Radius)")
    parser.add_argument("--point-radius-pct", nargs=3, type=float, action="append", metavar=("X", "Y", "RADIUS_PCT"), help="Pinpoint circular micro-deadzone in percentage (e.g. 50 50 1.5 for 1.5%% circle)")
    parser.add_argument("--strict-deadzone", action="store_true", help="Disable pass-through: drop drags/swipes if they cross into deadzone")
    parser.add_argument("--edge-left", type=float, metavar="PCT", help="Ignore left margin percentage (e.g. 10 for left 10%%)")
    parser.add_argument("--edge-right", type=float, metavar="PCT", help="Ignore right margin percentage")
    parser.add_argument("--edge-top", type=float, metavar="PCT", help="Ignore top margin percentage")
    parser.add_argument("--edge-bottom", type=float, metavar="PCT", help="Ignore bottom margin percentage")
    parser.add_argument("--config", type=str, default=DEFAULT_CONFIG_PATH, help=f"Path to JSON config file (default: {DEFAULT_CONFIG_PATH})")
    parser.add_argument("--zones", action="store_true", help="List currently saved deadzones")
    parser.add_argument("--remove-zone", type=int, metavar="INDEX", help="Remove saved deadzone by index and restart service")
    parser.add_argument("--clear-zones", action="store_true", help="Clear all saved deadzones")
    parser.add_argument("--verbose", action="store_true", help="Print debug logs of filtered and passed events")
    parser.add_argument("--print-service", action="store_true", help="Print systemd service file and exit")
    parser.add_argument("--install-service", action="store_true", help="Install and enable systemd background service")
    parser.add_argument("--uninstall-service", action="store_true", help="Uninstall systemd service")

    args = parser.parse_args()

    if args.list:
        print_device_list()
        return

    if args.zones:
        cfg = load_config(args.config)
        if cfg is None:
            _, svc_zones = extract_existing_service_zones()
            zones = svc_zones
            src = SERVICE_PATH
        else:
            zones = cfg["zones"]
            src = args.config
        print(f"Saved Deadzones ({src}): {len(zones)}")
        for idx, z in enumerate(zones):
            print(f"  [{idx}] {z}")
        return

    if args.remove_zone is not None:
        if os.geteuid() != 0:
            print("Error: Modifying config/service requires root (use sudo).", file=sys.stderr)
            sys.exit(1)
        cfg = load_config(args.config)
        if cfg is None:
            svc_dev, svc_zones = extract_existing_service_zones()
            cfg = {"device": svc_dev, "strict_deadzone": False, "zones": svc_zones}
        if 0 <= args.remove_zone < len(cfg["zones"]):
            removed = cfg["zones"].pop(args.remove_zone)
            save_config(args.config, cfg.get("device"), cfg["zones"], cfg.get("strict_deadzone", False))
            print(f"[✓] Removed zone [{args.remove_zone}]: {removed}")
            if os.path.exists(SERVICE_PATH):
                ensure_service_uses_config(args.config)
                print("[✓] Restarted service.")
        else:
            print(f"Error: Invalid zone index {args.remove_zone}. Use --zones to view indices.", file=sys.stderr)
            sys.exit(1)
        return

    if args.clear_zones:
        if os.geteuid() != 0:
            print("Error: Modifying config/service requires root (use sudo).", file=sys.stderr)
            sys.exit(1)
        cfg = load_config(args.config)
        dev_name = cfg.get("device") if cfg else None
        save_config(args.config, dev_name, [], False)
        print(f"[✓] Cleared all zones in {args.config}")
        if os.path.exists(SERVICE_PATH):
            ensure_service_uses_config(args.config)
            print("[✓] Restarted service.")
        return

    if args.uninstall_service:
        uninstall_service()
        return

    if args.print_service:
        print(generate_systemd_service(sys.argv[1:]))
        return

    if args.install_service:
        install_service(sys.argv[1:])
        return

    # Load config if available and --device not overridden
    cfg = load_config(args.config)
    target_device_arg = args.device or (cfg["device"] if cfg else None)

    # Select target device
    device = find_target_device(target_device_arg)

    if args.detect:
        run_detector(device, config_path=args.config, explicit_device=(args.device is not None))
        return

    if args.calibrate:
        run_calibrate(device)
        return

    # Determine capabilities & ranges
    caps = device.capabilities()
    abs_codes = [c[0] if isinstance(c, tuple) else c for c in caps.get(ecodes.EV_ABS, [])]
    is_mt = ecodes.ABS_MT_POSITION_X in abs_codes
    xmin, xmax, ymin, ymax = get_axis_ranges(device, is_mt)

    # Compile deadzones (combine config zones + CLI zones)
    deadzones = build_deadzones(args, xmin, xmax, ymin, ymax)
    if cfg and cfg["zones"] and not deadzones:
        deadzones = cfg["zones"]
    elif cfg and cfg["zones"]:
        deadzones = cfg["zones"] + deadzones

    if not deadzones:
        print("Warning: No deadzone specified! All touches will be forwarded unchanged.", file=sys.stderr)
        print("Tip: Use --deadzone, --deadzone-pct, or edge options like --edge-left.", file=sys.stderr)
        print("Tip: Run with --detect to locate ghost touches interactively.\n", file=sys.stderr)

    print("=" * 70)
    print(" TOUCHSCREEN DEADZONE FILTER ACTIVE")
    print(f" Source Device:    {device.name} ({device.path})")
    print(f" Protocol:         {'Multi-Touch (Type B)' if is_mt else 'Single-Touch'}")
    print(f" Coordinate Space: X=[{xmin}..{xmax}], Y=[{ymin}..{ymax}]")
    print(f" Active Deadzones: {len(deadzones)}")
    for dz in deadzones:
        print(f"   • {dz}")
    print("=" * 70)
    print(" Press Ctrl+C to stop filtering and release device.")
    print("=" * 70)

    # Initialize appropriate filter engine
    if is_mt:
        has_st_compat = (ecodes.ABS_X in abs_codes and ecodes.ABS_Y in abs_codes)
        allow_pass_through = not (args.strict_deadzone or (cfg and cfg.get("strict_deadzone", False)))
        filter_engine = TouchFilterMT(deadzones, has_st_compat=has_st_compat, allow_pass_through=allow_pass_through, verbose=args.verbose)
    else:
        filter_engine = TouchFilterST(deadzones, verbose=args.verbose)

    # Ensure uinput module is available
    if not os.path.exists("/dev/uinput"):
        try:
            os.system("modprobe uinput")
        except Exception:
            pass
        if not os.path.exists("/dev/uinput"):
            print("Error: /dev/uinput not found. Run 'sudo modprobe uinput'.", file=sys.stderr)
            sys.exit(1)

    # Create virtual device cloning physical device
    virt_name = f"{device.name} (Deadzone Filtered)"
    try:
        vdev = UInput.from_device(device, name=virt_name)
    except PermissionError:
        print("Error: Permission denied accessing /dev/uinput. Please run with sudo.", file=sys.stderr)
        sys.exit(1)
    except Exception as e:
        print(f"Error creating virtual uinput device: {e}", file=sys.stderr)
        sys.exit(1)

    # Grab physical device exclusively so OS ignores raw unfilitered events
    try:
        device.grab()
    except Exception as e:
        print(f"Error grabbing physical device exclusively: {e}", file=sys.stderr)
        vdev.close()
        sys.exit(1)

    # Clean cleanup on exit
    def cleanup():
        try:
            device.ungrab()
        except Exception:
            pass
        try:
            vdev.close()
        except Exception:
            pass

    atexit.register(cleanup)

    def sig_exit(sig, frame):
        cleanup()
        sys.exit(0)

    signal.signal(signal.SIGINT, sig_exit)
    signal.signal(signal.SIGTERM, sig_exit)

    # Event loop: buffer packets until SYN_REPORT, filter, then write to vdev
    current_frame = []
    try:
        for event in device.read_loop():
            current_frame.append((event.type, event.code, event.value))
            if event.type == ecodes.EV_SYN and event.code == ecodes.SYN_REPORT:
                filtered_events = filter_engine.process_frame(current_frame)
                for f_type, f_code, f_val in filtered_events:
                    vdev.write(f_type, f_code, f_val)
                current_frame = []
    except KeyboardInterrupt:
        pass
    finally:
        cleanup()


if __name__ == "__main__":
    main()
