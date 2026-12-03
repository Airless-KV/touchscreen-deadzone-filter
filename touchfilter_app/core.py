"""Core deadzone geometry, MT/ST evdev filter engines, device discovery, and JSON config I/O."""

import errno
import hashlib
import json
import math
import os
import re
import shlex
import sys
import time
from collections import defaultdict, deque

import evdev
from evdev import InputDevice, ecodes

DEFAULT_CONFIG_PATH = "/etc/touchscreen-deadzone.json"
DEFAULT_STATS_PATH = "/run/touchscreen-deadzone.stats.json"
SERVICE_PATH = "/etc/systemd/system/touchscreen-deadzone.service"
_ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")


class AnsiStyle:
    """TTY-aware terminal styling helper (respects --no-color and NO_COLOR)."""

    def __init__(self, enabled=None):
        if enabled is None:
            enabled = sys.stdout.isatty() and not os.environ.get("NO_COLOR")
        self.enabled = bool(enabled)

    def _wrap(self, code, text):
        if not self.enabled:
            return text
        return f"\x1b[{code}m{text}\x1b[0m"

    def bold(self, text): return self._wrap("1", text)
    def dim(self, text): return self._wrap("2", text)
    def red(self, text): return self._wrap("31", text)
    def green(self, text): return self._wrap("32", text)
    def yellow(self, text): return self._wrap("33", text)
    def blue(self, text): return self._wrap("34", text)
    def cyan(self, text): return self._wrap("36", text)
    def ok(self, text): return self.green(text)
    def warn(self, text): return self.yellow(text)
    def err(self, text): return self.red(text)
    def accent(self, text): return self.cyan(text)


STYLE = AnsiStyle()


def vis_len(text):
    """Returns visible display length excluding ANSI escape sequences."""
    return len(_ANSI_RE.sub("", text))


def vis_fit(text, width):
    """Truncates `text` safely to `width` visible chars (preserving ANSI resets) and right-pads."""
    if width <= 0:
        return ""
    vis = vis_len(text)
    if vis <= width:
        return text + (" " * (width - vis))

    target = max(0, width - 1)
    out = []
    count = 0
    had_ansi = False
    pos = 0
    for m in _ANSI_RE.finditer(text):
        seg = text[pos:m.start()]
        if seg:
            take = min(len(seg), target - count)
            if take > 0:
                out.append(seg[:take])
                count += take
        if count >= target and seg:
            break
        out.append(m.group(0))
        had_ansi = True
        pos = m.end()
    else:
        seg = text[pos:]
        take = min(len(seg), target - count)
        if take > 0:
            out.append(seg[:take])
            count += take

    if width >= 1:
        out.append("…")
    if had_ansi:
        out.append("\x1b[0m")
    res = "".join(out)
    rem = width - vis_len(res)
    return res + (" " * max(0, rem))


def to_pct(val, vmin, vmax):
    """Converts a raw coordinate value into a 0..100 screen percentage."""
    return round(((val - vmin) / max(1, (vmax - vmin))) * 100.0, 1)


def parse_index_selection(spec, max_len, one_based=False):
    """
    Parses index specs like '0', '1,3-5', '0 2', or 'all' into sorted unique 0-based indices.
    When one_based=True, user-facing '1..max_len' inputs map to '0..max_len-1'.
    """
    raw = spec.strip().lower()
    if not raw:
        raise ValueError("Selection cannot be empty.")
    if raw == "all":
        return list(range(max_len))

    indices = set()
    tokens = [t for t in raw.replace(",", " ").split() if t]
    if not tokens:
        raise ValueError("No valid indices provided.")

    offset = 1 if one_based else 0
    min_allowed = 1 if one_based else 0
    max_allowed = max_len if one_based else max_len - 1

    for tok in tokens:
        if "-" in tok:
            parts = tok.split("-", 1)
            if len(parts) != 2 or not parts[0].isdigit() or not parts[1].isdigit():
                raise ValueError(f"Invalid range '{tok}'. Expected e.g. '1-3'.")
            start, end = int(parts[0]), int(parts[1])
            if start > end:
                raise ValueError(f"Invalid descending range '{tok}'.")
            if start < min_allowed or end > max_allowed:
                raise ValueError(f"Range '{tok}' out of bounds ({min_allowed}..{max_allowed}).")
            for v in range(start, end + 1):
                indices.add(v - offset)
        else:
            if not tok.isdigit():
                raise ValueError(f"Invalid index '{tok}'.")
            val = int(tok)
            if val < min_allowed or val > max_allowed:
                raise ValueError(f"Index '{tok}' out of bounds ({min_allowed}..{max_allowed}).")
            indices.add(val - offset)

    return sorted(indices)


class Deadzone:
    """Represents a rectangular deadzone (or allowlist hole when allow=True)."""

    def __init__(self, x1, y1, x2, y2, desc="", allow=False,
                 min_pressure=None, min_touch_major=None, max_duration=None):
        self.x1 = min(x1, x2)
        self.y1 = min(y1, y2)
        self.x2 = max(x1, x2)
        self.y2 = max(y1, y2)
        self.desc = desc
        self.allow = bool(allow)
        self.min_pressure = min_pressure
        self.min_touch_major = min_touch_major
        self.max_duration = max_duration

    def contains(self, x, y):
        if x is None or y is None:
            return False
        return self.x1 <= x <= self.x2 and self.y1 <= y <= self.y2

    def to_dict(self):
        d = {"type": "rect", "x1": self.x1, "y1": self.y1, "x2": self.x2, "y2": self.y2, "desc": self.desc}
        if self.allow:
            d["allow"] = True
        if self.min_pressure is not None:
            d["min_pressure"] = self.min_pressure
        if self.min_touch_major is not None:
            d["min_touch_major"] = self.min_touch_major
        if self.max_duration is not None:
            d["max_duration"] = self.max_duration
        return d

    def __repr__(self):
        prefix = "AllowRect" if self.allow else "DeadzoneRect"
        label = f" ({self.desc})" if self.desc else ""
        return f"{prefix}(X: {self.x1}..{self.x2}, Y: {self.y1}..{self.y2}{label})"


class DeadzoneCircle:
    """Represents a circular micro-deadzone (or allowlist hole when allow=True)."""

    def __init__(self, cx, cy, radius, desc="", allow=False,
                 min_pressure=None, min_touch_major=None, max_duration=None):
        self.cx = cx
        self.cy = cy
        self.radius = max(1, radius)
        self.desc = desc
        self.allow = bool(allow)
        self.min_pressure = min_pressure
        self.min_touch_major = min_touch_major
        self.max_duration = max_duration

    def contains(self, x, y):
        if x is None or y is None:
            return False
        return (x - self.cx) ** 2 + (y - self.cy) ** 2 <= self.radius ** 2

    def to_dict(self):
        d = {"type": "circle", "cx": int(self.cx), "cy": int(self.cy), "radius": int(self.radius), "desc": self.desc}
        if self.allow:
            d["allow"] = True
        if self.min_pressure is not None:
            d["min_pressure"] = self.min_pressure
        if self.min_touch_major is not None:
            d["min_touch_major"] = self.min_touch_major
        if self.max_duration is not None:
            d["max_duration"] = self.max_duration
        return d

    def __repr__(self):
        prefix = "AllowCircle" if self.allow else "DeadzoneCircle"
        label = f" ({self.desc})" if self.desc else ""
        return f"{prefix}(Center: ({int(self.cx)}, {int(self.cy)}), Radius: {int(self.radius)}{label})"


def zone_from_dict(d):
    kw = {
        "desc": d.get("desc", ""),
        "allow": d.get("allow", False),
        "min_pressure": d.get("min_pressure"),
        "min_touch_major": d.get("min_touch_major"),
        "max_duration": d.get("max_duration"),
    }
    if d.get("type") == "circle":
        return DeadzoneCircle(d["cx"], d["cy"], d["radius"], **kw)
    return Deadzone(d["x1"], d["y1"], d["x2"], d["y2"], **kw)


def _format_zone_tags(zone):
    tags = []
    if getattr(zone, "allow", False):
        tags.append("ALLOW HOLE")
    if getattr(zone, "min_pressure", None) is not None:
        tags.append(f"p>={zone.min_pressure}")
    if getattr(zone, "min_touch_major", None) is not None:
        tags.append(f"size>={zone.min_touch_major}")
    if getattr(zone, "max_duration", None) is not None:
        tags.append(f"max={zone.max_duration}s")
    return (" [" + ", ".join(tags) + "]") if tags else ""


def format_zone(zone, bounds=None):
    """Formats a Deadzone or DeadzoneCircle with optional screen percentage coordinates."""
    label = f" ({zone.desc})" if zone.desc else ""
    tags = _format_zone_tags(zone)
    if isinstance(zone, DeadzoneCircle):
        base = f"Circle Center=({int(zone.cx)}, {int(zone.cy)}), Radius={int(zone.radius)}"
        if bounds:
            xmin, xmax, ymin, ymax = bounds
            px = to_pct(zone.cx, xmin, xmax)
            py = to_pct(zone.cy, ymin, ymax)
            scale = max(1.0, ((xmax - xmin) + (ymax - ymin)) / 200.0)
            pr = round(zone.radius / scale, 1)
            base += f" [{px}%, {py}% r~{pr}%]"
        return base + tags + label
    base = f"Rect X=[{zone.x1}..{zone.x2}], Y=[{zone.y1}..{zone.y2}]"
    if bounds:
        xmin, xmax, ymin, ymax = bounds
        px1, px2 = to_pct(zone.x1, xmin, xmax), to_pct(zone.x2, xmin, xmax)
        py1, py2 = to_pct(zone.y1, ymin, ymax), to_pct(zone.y2, ymin, ymax)
        base += f" [{px1}%..{px2}%, {py1}%..{py2}%]"
    return base + tags + label


def find_duplicate_zone(zone, existing_zones, tol=15):
    """Returns an existing zone if `zone` closely duplicates it, else None."""
    for ez in existing_zones:
        if bool(getattr(zone, "allow", False)) != bool(getattr(ez, "allow", False)):
            continue
        if isinstance(zone, DeadzoneCircle) and isinstance(ez, DeadzoneCircle):
            if math.hypot(zone.cx - ez.cx, zone.cy - ez.cy) <= tol and abs(zone.radius - ez.radius) <= tol:
                return ez
        elif isinstance(zone, Deadzone) and isinstance(ez, Deadzone):
            if (abs(zone.x1 - ez.x1) <= tol and abs(zone.y1 - ez.y1) <= tol and
                    abs(zone.x2 - ez.x2) <= tol and abs(zone.y2 - ez.y2) <= tol):
                return ez
    return None


def _zone_conditions_key(zone):
    return (
        getattr(zone, "min_pressure", None),
        getattr(zone, "min_touch_major", None),
        getattr(zone, "max_duration", None),
    )


def _is_unconditional_zone(zone):
    return _zone_conditions_key(zone) == (None, None, None)


def is_zone_subsumed(inner, outer):
    """
    Returns True if blocking zone `inner` is completely covered by blocking zone `outer`.
    Allowlist holes (`allow=True`) are never treated as subsumed by blocking zones.
    """
    if getattr(inner, "allow", False) or getattr(outer, "allow", False):
        return False
    if not _is_unconditional_zone(outer) and _zone_conditions_key(inner) != _zone_conditions_key(outer):
        return False

    if isinstance(inner, Deadzone) and isinstance(outer, Deadzone):
        return (
            outer.x1 <= inner.x1
            and inner.x2 <= outer.x2
            and outer.y1 <= inner.y1
            and inner.y2 <= outer.y2
        )
    if isinstance(inner, DeadzoneCircle) and isinstance(outer, DeadzoneCircle):
        return math.hypot(inner.cx - outer.cx, inner.cy - outer.cy) + inner.radius <= outer.radius
    if isinstance(inner, DeadzoneCircle) and isinstance(outer, Deadzone):
        return (
            outer.x1 <= inner.cx - inner.radius
            and inner.cx + inner.radius <= outer.x2
            and outer.y1 <= inner.cy - inner.radius
            and inner.cy + inner.radius <= outer.y2
        )
    if isinstance(inner, Deadzone) and isinstance(outer, DeadzoneCircle):
        corners = (
            (inner.x1, inner.y1),
            (inner.x1, inner.y2),
            (inner.x2, inner.y1),
            (inner.x2, inner.y2),
        )
        return all(outer.contains(cx, cy) for cx, cy in corners)
    return False


def find_subsumed_zones(zones):
    """
    Returns dict `{idx: covering_idx}` for each blocking zone completely inside another zone.
    Identical duplicates resolve deterministically in favor of the lower index.
    """
    candidates = {}
    for i, zi in enumerate(zones):
        if getattr(zi, "allow", False):
            continue
        covers = []
        for j, zj in enumerate(zones):
            if i == j or getattr(zj, "allow", False):
                continue
            if is_zone_subsumed(zi, zj):
                if is_zone_subsumed(zj, zi) and j > i:
                    continue
                covers.append(j)
        if covers:
            candidates[i] = covers

    # Prefer a covering zone that is not itself subsumed
    subsumed_map = {}
    for i, covers in candidates.items():
        non_sub = [j for j in covers if j not in candidates]
        subsumed_map[i] = non_sub[0] if non_sub else covers[0]
    return subsumed_map


def _circle_overlap_ratio(c1, c2):
    """Returns `intersection_area / min_circle_area` in `[0.0, 1.0]` for two DeadzoneCircles."""
    r1, r2 = float(c1.radius), float(c2.radius)
    d = math.hypot(c1.cx - c2.cx, c1.cy - c2.cy)
    if d >= r1 + r2:
        return 0.0
    if d + min(r1, r2) <= max(r1, r2):
        return 1.0
    a1 = max(-1.0, min(1.0, (d * d + r1 * r1 - r2 * r2) / (2.0 * d * r1)))
    a2 = max(-1.0, min(1.0, (d * d + r2 * r2 - r1 * r1) / (2.0 * d * r2)))
    part1 = r1 * r1 * math.acos(a1)
    part2 = r2 * r2 * math.acos(a2)
    part3 = 0.5 * math.sqrt(max(0.0, (-d + r1 + r2) * (d + r1 - r2) * (d - r1 + r2) * (d + r1 + r2)))
    inter = max(0.0, part1 + part2 - part3)
    min_area = math.pi * min(r1, r2) ** 2
    return min(1.0, inter / max(1e-6, min_area))


def _minimal_enclosing_circle(c1, c2):
    """Returns the minimal DeadzoneCircle enclosing both `c1` and `c2`."""
    d = math.hypot(c2.cx - c1.cx, c2.cy - c1.cy)
    if d + c2.radius <= c1.radius:
        return DeadzoneCircle(c1.cx, c1.cy, c1.radius, desc=c1.desc or c2.desc)
    if d + c1.radius <= c2.radius:
        return DeadzoneCircle(c2.cx, c2.cy, c2.radius, desc=c2.desc or c1.desc)
    new_r = int(math.ceil((d + c1.radius + c2.radius) / 2.0))
    if d > 1e-6:
        t = (d + c2.radius - c1.radius) / (2.0 * d)
        new_cx = int(round(c1.cx + t * (c2.cx - c1.cx)))
        new_cy = int(round(c1.cy + t * (c2.cy - c1.cy)))
    else:
        new_cx, new_cy = int(round(c1.cx)), int(round(c1.cy))
    desc = c1.desc or c2.desc or f"merged-{new_cx},{new_cy}"
    return DeadzoneCircle(new_cx, new_cy, new_r, desc=desc)


def consolidate_zones(zones, overlap_ratio=0.35):
    """
    Removes subsumed blocking zones and merges heavily overlapping unconditional circles
    using minimal enclosing circles while preserving all allowlist holes (`allow=True`).
    Returns `(consolidated_zones, stats_dict)`.
    """
    allow_zones = [z for z in zones if getattr(z, "allow", False)]
    sub_map = find_subsumed_zones(zones)
    removed_subsumed = len(sub_map)

    blocking = [
        z for idx, z in enumerate(zones)
        if not getattr(z, "allow", False) and idx not in sub_map
    ]

    circles = [z for z in blocking if isinstance(z, DeadzoneCircle) and _is_unconditional_zone(z)]
    other_blocking = [z for z in blocking if not (isinstance(z, DeadzoneCircle) and _is_unconditional_zone(z))]

    merged_count = 0
    changed = True
    while changed and len(circles) > 1:
        changed = False
        for i in range(len(circles)):
            for j in range(i + 1, len(circles)):
                if _circle_overlap_ratio(circles[i], circles[j]) >= overlap_ratio:
                    merged = _minimal_enclosing_circle(circles[i], circles[j])
                    circles[i] = merged
                    circles.pop(j)
                    merged_count += 1
                    changed = True
                    break
            if changed:
                break

    combined_blocking = other_blocking + circles
    post_sub = find_subsumed_zones(combined_blocking)
    if post_sub:
        removed_subsumed += len(post_sub)
        combined_blocking = [z for idx, z in enumerate(combined_blocking) if idx not in post_sub]

    result = combined_blocking + allow_zones
    return result, {"removed_subsumed": removed_subsumed, "merged_circles": merged_count}


def merge_overlapping_circles(zones, overlap_ratio=0.35):
    """Consolidates subsumed zones and heavily overlapping circles; returns the new zone list."""
    merged, _ = consolidate_zones(zones, overlap_ratio=overlap_ratio)
    return merged


def _zone_blocks_contact(dz, pressure=None, touch_major=None, duration=None):
    """Evaluates whether a matching blocking zone should drop a contact given optional conditions."""
    has_cond = (dz.min_pressure is not None or dz.min_touch_major is not None or dz.max_duration is not None)
    if not has_cond:
        return True
    if dz.min_pressure is not None and pressure is not None and pressure < dz.min_pressure:
        return True
    if dz.min_touch_major is not None and touch_major is not None and touch_major < dz.min_touch_major:
        return True
    if dz.max_duration is not None and duration is not None and duration > dz.max_duration:
        return True
    return False


def evaluate_zones(zones, x, y, pressure=None, touch_major=None, duration=None):
    """
    Returns True if `(x, y)` should be blocked by `zones`.
    Checks allowlist holes (`allow=True`) first so small regions inside a blocked
    rectangle/edge remain clickable, then checks blocking zones and optional conditions.
    """
    if x is None or y is None:
        return False
    for dz in zones:
        if getattr(dz, "allow", False) and dz.contains(x, y):
            return False
    for dz in zones:
        if not getattr(dz, "allow", False) and dz.contains(x, y):
            if _zone_blocks_contact(dz, pressure=pressure, touch_major=touch_major, duration=duration):
                return True
    return False


class TouchFilterMT:
    """
    Multi-Touch Protocol B filter engine.
    Drops any contact (slot) originating inside defined deadzones.
    Supports Pass-Through, allowlist holes, conditional pressure/size/duration, and live bypass.
    """

    def __init__(self, deadzones, has_st_compat=True, allow_pass_through=True, verbose=False, clock=None):
        self.deadzones = deadzones
        self.has_st_compat = has_st_compat
        self.allow_pass_through = allow_pass_through
        self.verbose = verbose
        self.clock = clock or time.monotonic
        self.bypass = False
        self.blocked_count = 0
        self.passed_count = 0
        self.last_blocked_at = None
        self.last_blocked_xy = None
        self.slots = {}
        self.current_slot = 0
        self.virtual_btn_touch = 0
        self.last_virt_x = None
        self.last_virt_y = None

    def is_in_deadzone(self, x, y, pressure=None, touch_major=None, duration=None):
        if self.bypass:
            return False
        return evaluate_zones(self.deadzones, x, y, pressure=pressure, touch_major=touch_major, duration=duration)

    def get_slot(self, slot_id):
        if slot_id not in self.slots:
            self.slots[slot_id] = {
                'tracking_id': -1,
                'x': None,
                'y': None,
                'props': {},
                'down_ts': None,
                'origin_in_deadzone': False,
                'virtual_active': False
            }
        return self.slots[slot_id]

    def process_frame(self, frame_events):
        """Processes a packet of events ending with SYN_REPORT."""
        now = self.clock()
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
                    if ev_val != -1 and s['down_ts'] is None:
                        s['down_ts'] = now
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
                    continue
                else:
                    s = self.get_slot(cur_slot_id)
                    s['props'][ev_code] = ev_val
                    frame_slot_events[cur_slot_id].append((ev_type, ev_code, ev_val))
            elif ev_type == ecodes.EV_KEY and ev_code == ecodes.BTN_TOUCH:
                continue
            else:
                other_events.append((ev_type, ev_code, ev_val))

        out_events = []
        last_emitted_slot = None

        for slot_id, s in sorted(self.slots.items()):
            active = (s['tracking_id'] != -1)
            has_coords = (s['x'] is not None and s['y'] is not None)
            if active and s['down_ts'] is None:
                s['down_ts'] = now
            duration = (now - s['down_ts']) if (active and s['down_ts'] is not None) else 0.0
            pressure = s['props'].get(ecodes.ABS_MT_PRESSURE)
            touch_major = s['props'].get(ecodes.ABS_MT_TOUCH_MAJOR)

            if active and not s['virtual_active'] and not s['origin_in_deadzone']:
                if has_coords and self.is_in_deadzone(s['x'], s['y'], pressure=pressure, touch_major=touch_major, duration=duration):
                    s['origin_in_deadzone'] = True
                    self.blocked_count += 1
                    self.last_blocked_at = time.time()
                    self.last_blocked_xy = (s['x'], s['y'])
            elif active and s['origin_in_deadzone'] and slot_id in frame_slot_events:
                self.blocked_count += 1
                self.last_blocked_at = time.time()
                if has_coords:
                    self.last_blocked_xy = (s['x'], s['y'])

            in_dz = has_coords and self.is_in_deadzone(s['x'], s['y'], pressure=pressure, touch_major=touch_major, duration=duration)

            if self.allow_pass_through:
                should_be_virtual_active = active and has_coords and not s['origin_in_deadzone'] and not (
                    s['virtual_active'] and in_dz and any(
                        not getattr(dz, "allow", False) and dz.max_duration is not None and dz.contains(s['x'], s['y']) and duration > dz.max_duration
                        for dz in self.deadzones
                    )
                )
            else:
                should_be_virtual_active = active and has_coords and not in_dz

            if should_be_virtual_active:
                if not s['virtual_active']:
                    if last_emitted_slot != slot_id:
                        out_events.append((ecodes.EV_ABS, ecodes.ABS_MT_SLOT, slot_id))
                        last_emitted_slot = slot_id
                    out_events.append((ecodes.EV_ABS, ecodes.ABS_MT_TRACKING_ID, s['tracking_id']))
                    for code, val in s['props'].items():
                        out_events.append((ecodes.EV_ABS, code, val))
                    s['virtual_active'] = True
                    self.passed_count += 1
                    if self.verbose:
                        print(f"[FILTER] Slot {slot_id} VALID DOWN at ({s['x']}, {s['y']})")
                else:
                    if slot_id in frame_slot_events:
                        if last_emitted_slot != slot_id:
                            out_events.append((ecodes.EV_ABS, ecodes.ABS_MT_SLOT, slot_id))
                            last_emitted_slot = slot_id
                        for et, ec, ev in frame_slot_events[slot_id]:
                            if ec != ecodes.ABS_MT_TRACKING_ID:
                                out_events.append((et, ec, ev))
            else:
                if s['virtual_active']:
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
                    s['down_ts'] = None
                    s['origin_in_deadzone'] = False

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

        desired_btn_touch = 1 if len(active_virt_slots) > 0 else 0
        if desired_btn_touch != self.virtual_btn_touch:
            out_events.append((ecodes.EV_KEY, ecodes.BTN_TOUCH, desired_btn_touch))
            self.virtual_btn_touch = desired_btn_touch

        if out_events:
            out_events.extend(other_events)
            out_events.append((ecodes.EV_SYN, ecodes.SYN_REPORT, 0))

        return out_events


class TouchFilterST:
    """Single-Touch filter engine for legacy touchscreens (ABS_X, ABS_Y, BTN_TOUCH)."""

    def __init__(self, deadzones, verbose=False, clock=None):
        self.deadzones = deadzones
        self.verbose = verbose
        self.clock = clock or time.monotonic
        self.bypass = False
        self.blocked_count = 0
        self.passed_count = 0
        self.last_blocked_at = None
        self.last_blocked_xy = None
        self.x = None
        self.y = None
        self.raw_btn_touch = 0
        self.virtual_btn_touch = 0
        self.down_ts = None
        self.other_props = {}

    def is_in_deadzone(self, x, y, pressure=None, duration=None):
        if self.bypass:
            return False
        return evaluate_zones(self.deadzones, x, y, pressure=pressure, duration=duration)

    def process_frame(self, frame_events):
        now = self.clock()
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
                if ev_val == 1 and self.down_ts is None:
                    self.down_ts = now
                elif ev_val == 0:
                    self.down_ts = None
            else:
                other_events.append((ev_type, ev_code, ev_val))

        duration = (now - self.down_ts) if (self.raw_btn_touch == 1 and self.down_ts is not None) else 0.0
        pressure = self.other_props.get(ecodes.ABS_PRESSURE)
        in_dz = self.is_in_deadzone(self.x, self.y, pressure=pressure, duration=duration)
        desired_btn_touch = 1 if (self.raw_btn_touch == 1 and not in_dz) else 0
        if self.raw_btn_touch == 1 and in_dz and (dirty_coords or not self.virtual_btn_touch):
            self.blocked_count += 1
            self.last_blocked_at = time.time()
            self.last_blocked_xy = (self.x, self.y)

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
                self.passed_count += 1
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


def natural_event_sort_key(path):
    """Natural sort key so `/dev/input/event2` precedes `/dev/input/event19`."""
    return [int(tok) if tok.isdigit() else tok.lower() for tok in re.split(r"(\d+)", str(path or ""))]


def sort_and_classify_devices(devices):
    """
    Sorts input devices naturally by path and classifies each into:
    'TOUCH', 'VIRTUAL' (Deadzone Filtered), or 'OTHER'.
    Returns `(touchscreens, others)` with `[VIRTUAL]` pinned before `[OTHER]` in `others`.
    """
    touchscreens = []
    virtuals = []
    non_touch = []

    for dev in sorted(devices, key=lambda d: natural_event_sort_key(getattr(d, "path", ""))):
        caps = dev.capabilities()
        abs_codes = [c[0] if isinstance(c, tuple) else c for c in caps.get(ecodes.EV_ABS, [])]
        key_codes = caps.get(ecodes.EV_KEY, [])
        name_lower = dev.name.lower()

        is_virtual = "(deadzone filtered)" in name_lower or "deadzone filtered" in name_lower
        is_pointer_or_pad = is_virtual or any(k in name_lower for k in ("touchpad", "trackpoint", "mouse", "keyboard"))
        has_touch_key = ecodes.BTN_TOUCH in key_codes
        has_touch_abs = (ecodes.ABS_MT_POSITION_X in abs_codes or ecodes.ABS_X in abs_codes)
        is_touch = (not is_pointer_or_pad) and has_touch_key and has_touch_abs

        category = "TOUCH" if is_touch else ("VIRTUAL" if is_virtual else "OTHER")
        info = {
            'device': dev,
            'is_touch': is_touch,
            'is_virtual': is_virtual,
            'category': category,
            'is_mt': ecodes.ABS_MT_POSITION_X in abs_codes,
            'abs_codes': abs_codes,
        }

        if category == "TOUCH":
            touchscreens.append(info)
        elif category == "VIRTUAL":
            virtuals.append(info)
        else:
            non_touch.append(info)

    return touchscreens, virtuals + non_touch


def list_devices():
    """Lists all input devices and identifies touchscreen digitizers."""
    devices = [InputDevice(path) for path in evdev.list_devices()]
    return sort_and_classify_devices(devices)


def _is_touch_device(dev):
    """Returns True if `dev` exposes touchscreen capabilities (BTN_TOUCH + absolute X)."""
    try:
        caps = dev.capabilities()
        abs_codes = [c[0] if isinstance(c, tuple) else c for c in caps.get(ecodes.EV_ABS, [])]
        key_codes = caps.get(ecodes.EV_KEY, [])
        name_lower = dev.name.lower()
        if any(k in name_lower for k in ("touchpad", "trackpoint", "mouse", "keyboard", "(deadzone filtered)")):
            return False
        return (ecodes.BTN_TOUCH in key_codes) and (ecodes.ABS_MT_POSITION_X in abs_codes or ecodes.ABS_X in abs_codes)
    except Exception:
        return False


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


def find_target_device(device_arg=None, from_config=False, quiet=False):
    """Selects target device by path, name match, or auto-detection (recovering from stale eventN paths)."""
    touchscreens, others = list_devices()

    if device_arg:
        if os.path.exists(device_arg):
            dev = InputDevice(os.path.realpath(device_arg))
            if from_config and not _is_touch_device(dev) and touchscreens:
                if not quiet:
                    print(
                        STYLE.warn(f"[!] Saved config device '{device_arg}' is now '{dev.name}' (not a touchscreen)."),
                        file=sys.stderr,
                    )
                if len(touchscreens) == 1:
                    chosen = touchscreens[0]['device']
                    if not quiet:
                        print(STYLE.warn(f"    Auto-switching to '{chosen.name}' ({chosen.path})."), file=sys.stderr)
                    return chosen
            else:
                return dev

        target_lower = device_arg.lower()
        for item in touchscreens + others:
            dev = item['device']
            if target_lower in dev.name.lower() or target_lower in dev.path.lower():
                return dev

        if from_config and touchscreens:
            chosen = touchscreens[0]['device']
            if not quiet:
                print(
                    STYLE.warn(f"[!] Saved device '{device_arg}' not found; auto-switching to '{chosen.name}' ({chosen.path})."),
                    file=sys.stderr,
                )
            return chosen

        raise RuntimeError(f"Could not find any input device matching '{device_arg}'")

    if len(touchscreens) == 1:
        dev = touchscreens[0]['device']
        if not quiet:
            print(f"[*] Auto-selected touchscreen: {dev.name} ({dev.path})")
        return dev
    elif len(touchscreens) > 1:
        choices = ", ".join(f"{i['device'].path} ({i['device'].name})" for i in touchscreens)
        raise RuntimeError(f"Multiple touchscreens detected. Specify --device: {choices}")
    else:
        raise RuntimeError("No touchscreen automatically detected. Run as sudo or pass --device <path>.")


def find_filtered_virtual_device():
    """Returns our active '(Deadzone Filtered)' virtual touchscreen InputDevice if running."""
    for path in evdev.list_devices():
        try:
            dev = InputDevice(path)
            if "(deadzone filtered)" in dev.name.lower():
                caps = dev.capabilities()
                abs_codes = [c[0] if isinstance(c, tuple) else c for c in caps.get(ecodes.EV_ABS, [])]
                key_codes = caps.get(ecodes.EV_KEY, [])
                if (ecodes.BTN_TOUCH in key_codes) and (ecodes.ABS_MT_POSITION_X in abs_codes or ecodes.ABS_X in abs_codes):
                    return dev
        except Exception:
            pass
    return None


def resolve_stable_device_name(device_arg):
    """Converts volatile `/dev/input/eventN` strings to stable hardware device names when possible."""
    if not device_arg:
        return device_arg
    if device_arg.startswith("/dev/input/event") and os.path.exists(device_arg):
        try:
            dev = InputDevice(os.path.realpath(device_arg))
            if _is_touch_device(dev):
                return dev.name
        except Exception:
            pass
    return device_arg


def _cluster_hits_dbscan(coord_counts, eps=60, min_hits=2):
    """Weighted DBSCAN clustering over `(x, y) -> count` buckets."""
    pts = list(coord_counts.items())
    if not pts:
        return []

    n = len(pts)
    adj = [[] for _ in range(n)]
    neighbor_weights = [0] * n
    for i in range(n):
        (xi, yi), wi = pts[i]
        w_sum = wi
        adj[i].append(i)
        for j in range(i + 1, n):
            (xj, yj), wj = pts[j]
            if math.hypot(xi - xj, yi - yj) <= eps:
                adj[i].append(j)
                adj[j].append(i)
                w_sum += wj
                neighbor_weights[j] += wi
        neighbor_weights[i] += w_sum

    is_core = [neighbor_weights[i] >= min_hits for i in range(n)]
    visited = [False] * n
    clusters = []

    for i in range(n):
        if visited[i] or not is_core[i]:
            continue
        queue = [i]
        visited[i] = True
        comp_indices = []
        while queue:
            cur = queue.pop()
            comp_indices.append(cur)
            if is_core[cur]:
                for nb in adj[cur]:
                    if not visited[nb]:
                        visited[nb] = True
                        queue.append(nb)

        total_hits = sum(pts[idx][1] for idx in comp_indices)
        cx = sum(pts[idx][0][0] * pts[idx][1] for idx in comp_indices) / total_hits
        cy = sum(pts[idx][0][1] * pts[idx][1] for idx in comp_indices) / total_hits
        max_r = max((math.hypot(pts[idx][0][0] - cx, pts[idx][0][1] - cy) for idx in comp_indices), default=0)
        clusters.append({
            'cx': int(round(cx)),
            'cy': int(round(cy)),
            'radius': max(35, int(math.ceil(max_r)) + 25),
            'hits': total_hits,
        })

    clusters.sort(key=lambda c: c['hits'], reverse=True)
    return clusters


def cluster_hits(coord_counts, merge_dist=60, min_hits=2, method="dbscan"):
    """Groups raw coordinate hit counts into pinpoint circular deadzone clusters."""
    if method == "dbscan":
        return _cluster_hits_dbscan(coord_counts, eps=merge_dist, min_hits=min_hits)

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
    raw_bounds = data.get("bounds")
    bounds = None
    if isinstance(raw_bounds, (list, tuple)) and len(raw_bounds) == 4:
        bounds = tuple(int(v) for v in raw_bounds)
    return {
        "device": data.get("device"),
        "strict_deadzone": data.get("strict_deadzone", False),
        "bounds": bounds,
        "zones": zones
    }


def save_config(config_path, device_name, zones, strict_deadzone=False, bounds=None):
    """Saves deadzones and settings to JSON config file atomically."""
    data = {
        "device": device_name,
        "strict_deadzone": strict_deadzone,
        "zones": [z.to_dict() for z in zones]
    }
    if bounds and len(bounds) == 4:
        data["bounds"] = [int(v) for v in bounds]
    abs_path = os.path.abspath(config_path)
    parent = os.path.dirname(abs_path)
    os.makedirs(parent, exist_ok=True)
    tmp_path = f"{abs_path}.tmp.{os.getpid()}"
    try:
        with open(tmp_path, "w") as f:
            json.dump(data, f, indent=2)
        os.replace(tmp_path, abs_path)
    except Exception:
        try:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)
        except Exception:
            pass
        with open(abs_path, "w") as f:
            json.dump(data, f, indent=2)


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


def compute_digitizer_physical_mm(bounds, x_res, y_res):
    """
    Computes digitizer physical dimensions `(w_mm, h_mm)` from `AbsInfo.resolution` (units/mm).
    Returns `None` if resolution is 0/missing or yields implausible panel sizes (<50mm or >1000mm).
    """
    if not bounds or not x_res or not y_res or x_res <= 0 or y_res <= 0:
        return None
    xmin, xmax, ymin, ymax = bounds
    w_mm = abs(xmax - xmin) / float(x_res)
    h_mm = abs(ymax - ymin) / float(y_res)
    if 50.0 <= w_mm <= 1000.0 and 50.0 <= h_mm <= 1000.0:
        return (round(w_mm, 1), round(h_mm, 1))
    return None


def resolve_panel_dimensions_mm(edid_mm=None, digitizer_mm=None):
    """
    Returns plausible `(w_mm, h_mm)` in `[50..1000]` mm. Uses `digitizer_mm` if valid,
    otherwise falls back to `edid_mm` (preferring EDID when `AbsInfo.resolution` is 0 or implausible).
    """
    for cand in (digitizer_mm, edid_mm):
        if cand and len(cand) == 2:
            w_mm, h_mm = cand
            if w_mm and h_mm and 50.0 <= float(w_mm) <= 1000.0 and 50.0 <= float(h_mm) <= 1000.0:
                return (round(float(w_mm), 1), round(float(h_mm), 1))
    return None


def convert_zone_to_real_units(zone, bounds, display_info=None, digitizer_mm=None):
    """
    Converts raw digitizer dimensions of a `Deadzone` or `DeadzoneCircle` into real display
    pixels (`px`) and physical millimeters (`mm`) when display/digitizer geometry is known.
    """
    if not bounds:
        return {}
    xmin, xmax, ymin, ymax = bounds
    span_x = max(1.0, float(xmax - xmin))
    span_y = max(1.0, float(ymax - ymin))

    px_res = None
    if display_info and display_info.get("h_active") and display_info.get("v_active"):
        px_res = (float(display_info["h_active"]), float(display_info["v_active"]))

    edid_mm = None
    if display_info and display_info.get("w_mm") and display_info.get("h_mm"):
        edid_mm = (display_info["w_mm"], display_info["h_mm"])
    mm_dims = resolve_panel_dimensions_mm(edid_mm=edid_mm, digitizer_mm=digitizer_mm)

    result = {}
    if isinstance(zone, DeadzoneCircle):
        r = float(zone.radius)
        if px_res:
            px_scale = ((px_res[0] / span_x) + (px_res[1] / span_y)) / 2.0
            result["radius_px"] = round(r * px_scale, 1)
        if mm_dims:
            mm_scale = ((mm_dims[0] / span_x) + (mm_dims[1] / span_y)) / 2.0
            result["radius_mm"] = round(r * mm_scale, 1)
    else:
        dx = float(abs(zone.x2 - zone.x1))
        dy = float(abs(zone.y2 - zone.y1))
        if px_res:
            result["w_px"] = round(dx * (px_res[0] / span_x), 1)
            result["h_px"] = round(dy * (px_res[1] / span_y), 1)
        if mm_dims:
            result["w_mm"] = round(dx * (mm_dims[0] / span_x), 1)
            result["h_mm"] = round(dy * (mm_dims[1] / span_y), 1)
    return result


def format_zone_real_size(zone, bounds, display_info=None, digitizer_mm=None):
    """Formats real pixel and millimeter sizing like `~43 px radius (~6.8 mm)` or `~192x108 px (~30.4x17.1 mm)`."""
    info = convert_zone_to_real_units(zone, bounds, display_info=display_info, digitizer_mm=digitizer_mm)
    if not info:
        return None
    parts = []
    if isinstance(zone, DeadzoneCircle):
        if "radius_px" in info:
            parts.append(f"~{int(round(info['radius_px']))} px radius")
        if "radius_mm" in info:
            mm_s = f"~{info['radius_mm']:.1f} mm"
            parts.append(f"({mm_s})" if parts else f"{mm_s} radius")
    else:
        if "w_px" in info and "h_px" in info:
            parts.append(f"~{int(round(info['w_px']))}x{int(round(info['h_px']))} px")
        if "w_mm" in info and "h_mm" in info:
            mm_s = f"~{info['w_mm']:.1f}x{info['h_mm']:.1f} mm"
            parts.append(f"({mm_s})" if parts else mm_s)
    return " ".join(parts) if parts else None


def get_device_capabilities_summary(device):
    """Returns hardware protocol, max slots, pressure/size support, coordinate bounds, and physical mm."""
    caps = device.capabilities()
    abs_dict = dict(caps.get(ecodes.EV_ABS, []))
    is_mt = ecodes.ABS_MT_POSITION_X in abs_dict
    xmin, xmax, ymin, ymax = get_axis_ranges(device, is_mt)
    x_info = abs_dict.get(ecodes.ABS_MT_POSITION_X if is_mt else ecodes.ABS_X)
    y_info = abs_dict.get(ecodes.ABS_MT_POSITION_Y if is_mt else ecodes.ABS_Y)
    x_res = getattr(x_info, "resolution", 0) or 0 if x_info else 0
    y_res = getattr(y_info, "resolution", 0) or 0 if y_info else 0
    phys_mm = compute_digitizer_physical_mm((xmin, xmax, ymin, ymax), x_res, y_res)
    slot_info = abs_dict.get(ecodes.ABS_MT_SLOT)
    max_slots = (slot_info.max + 1) if (is_mt and slot_info) else (10 if is_mt else 1)
    has_pressure = (ecodes.ABS_MT_PRESSURE in abs_dict) or (ecodes.ABS_PRESSURE in abs_dict)
    has_touch_major = ecodes.ABS_MT_TOUCH_MAJOR in abs_dict
    return {
        "is_mt": is_mt,
        "protocol": "Multi-Touch (MT-B)" if is_mt else "Single-Touch",
        "max_slots": max_slots,
        "has_pressure": has_pressure,
        "has_touch_major": has_touch_major,
        "bounds": (xmin, xmax, ymin, ymax),
        "x_res": x_res,
        "y_res": y_res,
        "phys_mm": phys_mm,
    }


def estimate_blocked_coverage(zones, bounds, grid_n=40):
    """Estimates % of screen area blocked (accounting for overlaps & allow holes) and zone counts."""
    xmin, xmax, ymin, ymax = bounds
    span_x = max(1, xmax - xmin)
    span_y = max(1, ymax - ymin)
    blocked_pts = 0
    total_pts = grid_n * grid_n
    if zones:
        for r in range(grid_n):
            sy = ymin + ((r + 0.5) / grid_n) * span_y
            for c in range(grid_n):
                sx = xmin + ((c + 0.5) / grid_n) * span_x
                if evaluate_zones(zones, sx, sy):
                    blocked_pts += 1

    allow_count = sum(1 for z in zones if getattr(z, "allow", False))
    circle_count = sum(1 for z in zones if not getattr(z, "allow", False) and isinstance(z, DeadzoneCircle))
    rect_count = sum(1 for z in zones if not getattr(z, "allow", False) and isinstance(z, Deadzone))
    cond_count = sum(
        1 for z in zones
        if not getattr(z, "allow", False) and (
            getattr(z, "min_pressure", None) is not None
            or getattr(z, "min_touch_major", None) is not None
            or getattr(z, "max_duration", None) is not None
        )
    )
    return {
        "blocked_pct": round((blocked_pts / total_pts) * 100.0, 1),
        "rect_count": rect_count,
        "circle_count": circle_count,
        "allow_count": allow_count,
        "cond_count": cond_count,
    }


def get_device_bounds_safe(target_device_arg=None, cfg=None):
    """Best-effort lookup of touchscreen coordinate bounds, falling back to saved config bounds."""
    try:
        touchscreens, _ = list_devices()
        candidates = []
        if target_device_arg:
            if os.path.exists(target_device_arg):
                dev = InputDevice(os.path.realpath(target_device_arg))
                if _is_touch_device(dev):
                    candidates.append(dev)
            tl = target_device_arg.lower()
            for item in touchscreens:
                dev = item['device']
                if tl in dev.name.lower() or tl in dev.path.lower():
                    candidates.append(dev)
        if not candidates and touchscreens:
            candidates.append(touchscreens[0]['device'])
        if not candidates:
            vdev = find_filtered_virtual_device()
            if vdev is not None:
                candidates.append(vdev)

        for dev in candidates:
            caps = dev.capabilities()
            abs_codes = [c[0] if isinstance(c, tuple) else c for c in caps.get(ecodes.EV_ABS, [])]
            is_mt = ecodes.ABS_MT_POSITION_X in abs_codes
            return get_axis_ranges(dev, is_mt)
    except Exception:
        pass
    if cfg and cfg.get("bounds"):
        return cfg["bounds"]
    return None


def grab_device_safely(device, context="filter", is_service_active=False):
    """Exclusively grabs `device`, raising/printing helpful recovery details if busy or denied."""
    try:
        device.grab()
        return
    except OSError as e:
        if e.errno == errno.EBUSY:
            msg = f"{device.path} ({device.name}) is busy (grabbed by another process)."
            if is_service_active:
                msg += " Background service is active; omit --device or stop touchscreen-deadzone.service."
            raise RuntimeError(msg) from e
        elif e.errno in (errno.EACCES, errno.EPERM):
            raise RuntimeError(f"Permission denied grabbing {device.path}. Run with sudo.") from e
        raise RuntimeError(f"Error grabbing {device.path}: {e}") from e


def build_deadzones(args, xmin, xmax, ymin, ymax):
    """Compiles all raw, percentage, edge, pinpoint, and exclude deadzones from CLI args."""
    deadzones = []
    cond_kw = {
        "min_pressure": getattr(args, "min_pressure", None),
        "min_touch_major": getattr(args, "min_touch_major", None),
        "max_duration": getattr(args, "max_duration", None),
    }

    if getattr(args, "deadzone", None):
        for dz in args.deadzone:
            if len(dz) == 4:
                deadzones.append(Deadzone(dz[0], dz[1], dz[2], dz[3], desc="raw-coords", **cond_kw))

    if getattr(args, "deadzone_pct", None):
        for dz in args.deadzone_pct:
            if len(dz) == 4:
                rx1 = int(xmin + (dz[0] / 100.0) * (xmax - xmin))
                ry1 = int(ymin + (dz[1] / 100.0) * (ymax - ymin))
                rx2 = int(xmin + (dz[2] / 100.0) * (xmax - xmin))
                ry2 = int(ymin + (dz[3] / 100.0) * (ymax - ymin))
                deadzones.append(Deadzone(rx1, ry1, rx2, ry2, desc=f"{dz[0]}%-{dz[2]}% X, {dz[1]}%-{dz[3]}% Y", **cond_kw))

    if getattr(args, "point_radius", None):
        for pt in args.point_radius:
            if len(pt) == 3:
                deadzones.append(DeadzoneCircle(pt[0], pt[1], pt[2], desc="pinpoint-raw", **cond_kw))

    if getattr(args, "point_radius_pct", None):
        for pt in args.point_radius_pct:
            if len(pt) == 3:
                cx = int(xmin + (pt[0] / 100.0) * (xmax - xmin))
                cy = int(ymin + (pt[1] / 100.0) * (ymax - ymin))
                scale = ((xmax - xmin) + (ymax - ymin)) / 200.0
                radius = max(5, int(pt[2] * scale))
                deadzones.append(DeadzoneCircle(cx, cy, radius, desc=f"pinpoint-{pt[0]}%,{pt[1]}%-r{pt[2]}%", **cond_kw))

    if getattr(args, "edge_left", None):
        pct = args.edge_left
        rx = int(xmin + (pct / 100.0) * (xmax - xmin))
        deadzones.append(Deadzone(xmin, ymin, rx, ymax, desc=f"left {pct}%", **cond_kw))

    if getattr(args, "edge_right", None):
        pct = args.edge_right
        rx = int(xmax - (pct / 100.0) * (xmax - xmin))
        deadzones.append(Deadzone(rx, ymin, xmax, ymax, desc=f"right {pct}%", **cond_kw))

    if getattr(args, "edge_top", None):
        pct = args.edge_top
        ry = int(ymin + (pct / 100.0) * (ymax - ymin))
        deadzones.append(Deadzone(xmin, ymin, xmax, ry, desc=f"top {pct}%", **cond_kw))

    if getattr(args, "edge_bottom", None):
        pct = args.edge_bottom
        ry = int(ymax - (pct / 100.0) * (ymax - ymin))
        deadzones.append(Deadzone(xmin, ry, xmax, ymax, desc=f"bottom {pct}%", **cond_kw))

    if getattr(args, "exclude_pct", None):
        for dz in args.exclude_pct:
            if len(dz) == 4:
                rx1 = int(xmin + (dz[0] / 100.0) * (xmax - xmin))
                ry1 = int(ymin + (dz[1] / 100.0) * (ymax - ymin))
                rx2 = int(xmin + (dz[2] / 100.0) * (xmax - xmin))
                ry2 = int(ymin + (dz[3] / 100.0) * (ymax - ymin))
                deadzones.append(Deadzone(rx1, ry1, rx2, ry2, desc=f"allow-{dz[0]}%-{dz[2]}%", allow=True))

    if getattr(args, "exclude_circle_pct", None):
        for pt in args.exclude_circle_pct:
            if len(pt) == 3:
                cx = int(xmin + (pt[0] / 100.0) * (xmax - xmin))
                cy = int(ymin + (pt[1] / 100.0) * (ymax - ymin))
                scale = ((xmax - xmin) + (ymax - ymin)) / 200.0
                radius = max(5, int(pt[2] * scale))
                deadzones.append(DeadzoneCircle(cx, cy, radius, desc=f"allow-{pt[0]}%,{pt[1]}%", allow=True))

    return deadzones


def write_daemon_stats(stats_path, data):
    """Atomically writes live daemon telemetry JSON to `stats_path`."""
    try:
        parent = os.path.dirname(os.path.abspath(stats_path))
        os.makedirs(parent, exist_ok=True)
        tmp_path = f"{stats_path}.tmp.{os.getpid()}"
        with open(tmp_path, "w") as f:
            json.dump(data, f)
        os.replace(tmp_path, stats_path)
    except Exception:
        pass


def read_daemon_stats(stats_path=DEFAULT_STATS_PATH):
    """Reads live daemon telemetry JSON, returning None if absent or invalid."""
    try:
        if not os.path.exists(stats_path):
            return None
        with open(stats_path, "r") as f:
            return json.load(f)
    except Exception:
        return None


def classify_spot_behavior(spot_stat):
    """
    Classifies a captured spot as 'GHOST', 'SWIPE', or 'STRAY' using stationary vs moving counts.
    """
    hits = spot_stat.get("hits", 0)
    if hits < 3:
        return "STRAY"
    stat_hits = spot_stat.get("stationary_hits", 0)
    mov_hits = spot_stat.get("moving_hits", 0)
    span = max(0.2, spot_stat.get("last_ts", 0.0) - spot_stat.get("first_ts", 0.0))
    rate = hits / span
    if mov_hits > stat_hits and mov_hits >= 2:
        return "SWIPE"
    if stat_hits >= mov_hits or rate >= 5.0 or hits >= 10:
        return "GHOST"
    return "STRAY"


def classify_cluster_behavior(cluster, spot_stats, merge_dist=60):
    """Returns 'GHOST', 'SWIPE', or 'STRAY' for a cluster based on its constituent spots."""
    cx, cy = cluster["cx"], cluster["cy"]
    stat_sum = 0
    mov_sum = 0
    hit_sum = 0
    for (bx, by), st in spot_stats.items():
        if math.hypot(bx - cx, by - cy) <= merge_dist + cluster.get("radius", 35):
            stat_sum += st.get("stationary_hits", 0)
            mov_sum += st.get("moving_hits", 0)
            hit_sum += st.get("hits", 0)
    if hit_sum < 3:
        return "STRAY"
    if mov_sum > stat_sum and mov_sum >= 3:
        return "SWIPE"
    return "GHOST"


class KillSwitchWatcher:
    """Tracks Ctrl+Alt+F12 presses on evdev keyboard events without grabbing the keyboard."""

    CTRL_CODES = {ecodes.KEY_LEFTCTRL, ecodes.KEY_RIGHTCTRL}
    ALT_CODES = {ecodes.KEY_LEFTALT, ecodes.KEY_RIGHTALT}
    TRIGGER_CODE = ecodes.KEY_F12

    def __init__(self):
        self.pressed = set()

    def process_key_event(self, ev_type, ev_code, ev_val):
        """Processes one evdev key event; returns True on Ctrl+Alt+F12 key-down."""
        if ev_type != ecodes.EV_KEY:
            return False
        if ev_val in (1, 2):  # press or repeat
            was_down = ev_code in self.pressed
            self.pressed.add(ev_code)
            if ev_code == self.TRIGGER_CODE and not was_down:
                has_ctrl = bool(self.pressed & self.CTRL_CODES)
                has_alt = bool(self.pressed & self.ALT_CODES)
                return has_ctrl and has_alt
        elif ev_val == 0:
            self.pressed.discard(ev_code)
        return False


def find_keyboard_devices(device_arg=None):
    """Returns non-grabbed keyboard InputDevices capable of Ctrl+Alt+F12."""
    kbs = []
    for path in evdev.list_devices():
        try:
            dev = InputDevice(path)
            if device_arg:
                tl = device_arg.lower()
                if tl not in dev.path.lower() and tl not in dev.name.lower():
                    continue
            caps = dev.capabilities()
            keys = set(caps.get(ecodes.EV_KEY, []))
            if ecodes.KEY_F12 in keys and (ecodes.KEY_LEFTCTRL in keys or ecodes.KEY_RIGHTCTRL in keys):
                kbs.append(dev)
        except Exception:
            pass
    return kbs


def is_stale_device_config(config_path):
    """Returns `(is_stale, configured_dev, suggested_name)` if config points to an invalid/non-touch eventN."""
    cfg = load_config(config_path)
    if not cfg or not cfg.get("device"):
        return False, None, None
    dev_str = cfg["device"]
    if not dev_str.startswith("/dev/input/event"):
        return False, dev_str, None
    try:
        touchscreens, _ = list_devices()
        suggested = touchscreens[0]['device'].name if len(touchscreens) == 1 else None
        if not os.path.exists(dev_str):
            return True, dev_str, suggested
        dev = InputDevice(os.path.realpath(dev_str))
        if not _is_touch_device(dev):
            return True, dev_str, suggested
    except Exception:
        return False, dev_str, None
    return False, dev_str, None


def heal_stale_device_config(config_path):
    """Rewrites volatile stale `/dev/input/eventN` device in `config_path` to stable touchscreen name."""
    stale, old_dev, suggested = is_stale_device_config(config_path)
    if not stale or not suggested:
        return False, None
    cfg = load_config(config_path)
    if not cfg:
        return False, None
    bounds = get_device_bounds_safe(suggested, cfg=cfg) or cfg.get("bounds")
    save_config(config_path, suggested, cfg["zones"], strict_deadzone=cfg.get("strict_deadzone", False), bounds=bounds)
    return True, f"Updated config device '{old_dev}' -> '{suggested}'"


def get_profiles_dir(config_path=DEFAULT_CONFIG_PATH):
    """Returns directory path for named zone profiles sibling to `config_path`."""
    parent = os.path.dirname(os.path.abspath(config_path))
    return os.path.join(parent, "touchscreen-deadzone.d")


def _safe_profile_name(name):
    cleaned = re.sub(r"[^A-Za-z0-9_.-]+", "_", name.strip())
    if not cleaned:
        raise ValueError("Profile name cannot be empty.")
    return cleaned


def list_profiles(config_path=DEFAULT_CONFIG_PATH):
    """Lists saved profile names under the profiles directory."""
    pdir = get_profiles_dir(config_path)
    if not os.path.isdir(pdir):
        return []
    return sorted(os.path.splitext(f)[0] for f in os.listdir(pdir) if f.endswith(".json"))


def save_profile(config_path, name, device_name, zones, strict_deadzone=False, bounds=None):
    """Saves a named profile preset JSON file."""
    pname = _safe_profile_name(name)
    pdir = get_profiles_dir(config_path)
    os.makedirs(pdir, exist_ok=True)
    path = os.path.join(pdir, f"{pname}.json")
    save_config(path, device_name, zones, strict_deadzone=strict_deadzone, bounds=bounds)
    return path


def load_profile(config_path, name):
    """Loads a named profile preset dict."""
    pname = _safe_profile_name(name)
    path = os.path.join(get_profiles_dir(config_path), f"{pname}.json")
    cfg = load_config(path)
    if cfg is None:
        raise FileNotFoundError(f"Profile '{pname}' not found at {path}")
    return cfg


class DebouncedConfigReloader:
    """
    Debounces rapid SIGHUP / mtime reload bursts and suppresses no-op reloads
    when the config file's SHA-256 content hash has not changed.
    """

    def __init__(self, config_path, debounce_sec=0.4, clock=None):
        self.config_path = config_path
        self.debounce_sec = float(debounce_sec)
        self.clock = clock or time.monotonic
        self._pending = False
        self._pending_at = 0.0
        self.last_hash = self._compute_hash()
        self.last_mtime = self._read_mtime()

    def _compute_hash(self):
        if not self.config_path or not os.path.exists(self.config_path):
            return None
        try:
            with open(self.config_path, "rb") as f:
                return hashlib.sha256(f.read()).hexdigest()
        except OSError:
            return None

    def _read_mtime(self):
        if not self.config_path or not os.path.exists(self.config_path):
            return None
        try:
            return os.stat(self.config_path).st_mtime
        except OSError:
            return None

    def request_reload(self):
        """Atomic signal-safe flag setter: records trigger timestamp without heavy work."""
        self._pending = True
        self._pending_at = self.clock()

    def poll_mtime(self):
        """Checks config mtime and schedules a debounced reload if it changed."""
        cur_mt = self._read_mtime()
        if cur_mt is not None and self.last_mtime is not None and cur_mt != self.last_mtime:
            self.last_mtime = cur_mt
            self.request_reload()
            return True
        if cur_mt is not None and self.last_mtime is None:
            self.last_mtime = cur_mt
        return False

    def has_pending(self):
        return self._pending

    def pop_if_ready(self):
        """
        Returns True only when the debounce window has elapsed AND the SHA-256
        content hash differs from the last applied config.
        """
        if not self._pending:
            return False
        if (self.clock() - self._pending_at) < self.debounce_sec:
            return False
        self._pending = False
        new_hash = self._compute_hash()
        if new_hash is None or new_hash == self.last_hash:
            self.last_mtime = self._read_mtime()
            return False
        self.last_hash = new_hash
        self.last_mtime = self._read_mtime()
        return True


class DaemonTelemetryTracker:
    """
    Tracks scoped filter daemon performance per `SYN_REPORT` frame:
    - `latency_ms`: EMA processing latency in milliseconds
    - `poll_hz`: live inter-frame polling rate in Hz (resets to 0.0 when idle > idle_timeout)
    - `ev_per_sec`: rolling event throughput over the last `window_sec` seconds
    """

    def __init__(self, ema_alpha=0.2, window_sec=2.0, idle_timeout=2.0, clock=None):
        self.ema_alpha = float(ema_alpha)
        self.window_sec = float(window_sec)
        self.idle_timeout = float(idle_timeout)
        self.clock = clock or time.monotonic
        self.latency_ms = 0.0
        self._has_latency = False
        self.poll_hz = 0.0
        self._has_poll = False
        self.last_frame_ts = None
        self._ev_samples = deque()

    def record_frame(self, proc_ns, event_count, now=None):
        """Records one `SYN_REPORT` frame's processing duration (ns) and event count."""
        ts = self.clock() if now is None else float(now)
        lat_ms = max(0.0, float(proc_ns) / 1_000_000.0)
        if not self._has_latency:
            self.latency_ms = lat_ms
            self._has_latency = True
        else:
            self.latency_ms = (self.ema_alpha * lat_ms) + ((1.0 - self.ema_alpha) * self.latency_ms)

        if self.last_frame_ts is not None:
            dt = ts - self.last_frame_ts
            if 0.0005 <= dt <= 0.25:
                inst_hz = 1.0 / dt
                if not self._has_poll:
                    self.poll_hz = inst_hz
                    self._has_poll = True
                else:
                    self.poll_hz = (self.ema_alpha * inst_hz) + ((1.0 - self.ema_alpha) * self.poll_hz)
        self.last_frame_ts = ts

        if event_count > 0:
            self._ev_samples.append((ts, int(event_count)))
        self._prune(ts)

    def _prune(self, ts):
        cutoff = ts - self.window_sec
        while self._ev_samples and self._ev_samples[0][0] < cutoff:
            self._ev_samples.popleft()

    def is_idle(self, now=None):
        ts = self.clock() if now is None else float(now)
        return self.last_frame_ts is None or (ts - self.last_frame_ts) > self.idle_timeout

    def snapshot(self, now=None):
        """Returns rounded `{'latency_ms', 'poll_hz', 'ev_per_sec'}` telemetry dict."""
        ts = self.clock() if now is None else float(now)
        self._prune(ts)
        idle = self.is_idle(ts)
        if idle:
            self._has_poll = False
            self.poll_hz = 0.0
        total_ev = sum(cnt for _, cnt in self._ev_samples)
        ev_per_sec = total_ev / self.window_sec if self.window_sec > 0 else 0.0
        return {
            "latency_ms": round(self.latency_ms, 3),
            "poll_hz": round(0.0 if idle else self.poll_hz, 1),
            "ev_per_sec": round(ev_per_sec, 1),
        }
