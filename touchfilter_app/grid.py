"""2D terminal screen tile grid/heatmap renderer and local browser touch-grid tester."""

import json
import os
import threading
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from touchfilter_app.core import (
    DEFAULT_CONFIG_PATH,
    DEFAULT_STATS_PATH,
    Deadzone,
    DeadzoneCircle,
    STYLE,
    get_device_bounds_safe,
    load_config,
    read_daemon_stats,
)
from touchfilter_app.service import (
    get_service_status,
    save_zones_to_config,
    should_restart_service,
    signal_service,
)

GRID_BIND_HOST = "127.0.0.1"

_BRAILLE_BITS = (
    (0x01, 0x08),
    (0x02, 0x10),
    (0x04, 0x20),
    (0x40, 0x80),
)

_STATE_ACTIVE = 0
_STATE_BLOCKED = 1
_STATE_HEAT_LOW = 2
_STATE_HEAT_MED = 3
_STATE_HEAT_HIGH = 4
_STATE_ALLOW = 5
_STATE_SELECTED = 6
_STATE_CURSOR = 7

_STATE_NAMES = {
    _STATE_ACTIVE: "active_dot",
    _STATE_BLOCKED: "blocked",
    _STATE_HEAT_LOW: "heat_low",
    _STATE_HEAT_MED: "heat_med",
    _STATE_HEAT_HIGH: "heat_high",
    _STATE_ALLOW: "allow_hole",
    _STATE_SELECTED: "selected",
    _STATE_CURSOR: "cursor",
}


def compute_braille_map(xmin, xmax, ymin, ymax, cols=24, rows=8, zones=None, coord_counts=None,
                        min_hits=2, highlight_zone=None, live_point=None):
    """
    Computes a `rows x cols` matrix of `(char, state, cell_hits)` using 2x4 Unicode Braille
    sub-pixel rendering (`\\u2800`..`\\u28ff`) and a transparent dim-dot (`·`) for clear cells.
    Priority per sub-pixel:
      cursor > selected > allow_hole > heat_high > heat_med > heat_low > blocked > active_dot
    """
    cols = max(1, int(cols))
    rows = max(1, int(rows))
    zones = zones or []
    coord_counts = coord_counts or {}
    span_x = max(1, xmax - xmin)
    span_y = max(1, ymax - ymin)
    sub_w = cols * 2
    sub_h = rows * 4

    wx_list = [xmin + ((sc + 0.5) / sub_w) * span_x for sc in range(sub_w)]
    wy_list = [ymin + ((sr + 0.5) / sub_h) * span_y for sr in range(sub_h)]

    sub_state = [[_STATE_ACTIVE] * sub_w for _ in range(sub_h)]
    sub_hits = [[0] * sub_w for _ in range(sub_h)]

    def _to_sub_x(val):
        return min(sub_w - 1, max(0, int(((val - xmin) / span_x) * sub_w)))

    def _to_sub_y(val):
        return min(sub_h - 1, max(0, int(((val - ymin) / span_y) * sub_h)))

    def _paint_zone(z, state_id):
        if isinstance(z, DeadzoneCircle):
            sc0 = _to_sub_x(z.cx - z.radius)
            sc1 = _to_sub_x(z.cx + z.radius)
            sr0 = _to_sub_y(z.cy - z.radius)
            sr1 = _to_sub_y(z.cy + z.radius)
            sc_c = _to_sub_x(z.cx)
            sr_c = _to_sub_y(z.cy)
        else:
            sc0 = _to_sub_x(z.x1)
            sc1 = _to_sub_x(z.x2)
            sr0 = _to_sub_y(z.y1)
            sr1 = _to_sub_y(z.y2)
            sc_c = _to_sub_x((z.x1 + z.x2) * 0.5)
            sr_c = _to_sub_y((z.y1 + z.y2) * 0.5)

        if state_id > sub_state[sr_c][sc_c]:
            sub_state[sr_c][sc_c] = state_id
        for sr in range(sr0, sr1 + 1):
            wy = wy_list[sr]
            row_st = sub_state[sr]
            for sc in range(sc0, sc1 + 1):
                if state_id > row_st[sc] and z.contains(wx_list[sc], wy):
                    row_st[sc] = state_id

    # 1. Blocked zones
    for dz in zones:
        if not getattr(dz, "allow", False):
            _paint_zone(dz, _STATE_BLOCKED)

    # 2. Sub-pixel heatmap buckets
    max_sub_hits = 0
    for (hx, hy), cnt in coord_counts.items():
        if cnt <= 0:
            continue
        sc = _to_sub_x(hx)
        sr = _to_sub_y(hy)
        sub_hits[sr][sc] += int(cnt)
        if sub_hits[sr][sc] > max_sub_hits:
            max_sub_hits = sub_hits[sr][sc]

    if max_sub_hits > 0:
        med_thresh = max(2, min_hits // 2)
        for sr in range(sub_h):
            row_hits = sub_hits[sr]
            row_st = sub_state[sr]
            for sc in range(sub_w):
                h = row_hits[sc]
                if h <= 0:
                    continue
                if h >= min_hits and (max_sub_hits <= min_hits or h >= max(min_hits, max_sub_hits * 0.6)):
                    row_st[sc] = _STATE_HEAT_HIGH
                elif h >= med_thresh or (max_sub_hits >= 4 and h >= max_sub_hits * 0.25):
                    row_st[sc] = _STATE_HEAT_MED
                else:
                    row_st[sc] = _STATE_HEAT_LOW

    # 3. Allowlist holes
    for dz in zones:
        if getattr(dz, "allow", False):
            _paint_zone(dz, _STATE_ALLOW)

    # 4. Highlighted / selected zone
    if highlight_zone is not None:
        _paint_zone(highlight_zone, _STATE_SELECTED)

    # 5. Live calibration cursor crosshair
    if live_point and live_point[0] is not None and live_point[1] is not None:
        csc = _to_sub_x(live_point[0])
        csr = _to_sub_y(live_point[1])
        for dr in range(-2, 3):
            rr = csr + dr
            if 0 <= rr < sub_h:
                sub_state[rr][csc] = _STATE_CURSOR
        for dc in range(-1, 2):
            cc = csc + dc
            if 0 <= cc < sub_w:
                sub_state[csr][cc] = _STATE_CURSOR

    # Collapse 2x4 sub-pixel blocks into Braille / dim-dot cells
    matrix = []
    for r in range(rows):
        sr_base = r * 4
        row_cells = []
        for c in range(cols):
            sc_base = c * 2
            best_st = _STATE_ACTIVE
            cell_hits = 0
            for dy in range(4):
                row_st = sub_state[sr_base + dy]
                row_h = sub_hits[sr_base + dy]
                for dx in range(2):
                    st = row_st[sc_base + dx]
                    if st > best_st:
                        best_st = st
                    cell_hits += row_h[sc_base + dx]

            if best_st == _STATE_ACTIVE:
                row_cells.append(("·", "active_dot", 0))
                continue

            mask = 0
            is_heat = best_st in (_STATE_HEAT_LOW, _STATE_HEAT_MED, _STATE_HEAT_HIGH)
            for dy in range(4):
                row_st = sub_state[sr_base + dy]
                bits_row = _BRAILLE_BITS[dy]
                for dx in range(2):
                    st = row_st[sc_base + dx]
                    if is_heat:
                        if st in (_STATE_HEAT_LOW, _STATE_HEAT_MED, _STATE_HEAT_HIGH):
                            mask |= bits_row[dx]
                    elif st == best_st:
                        mask |= bits_row[dx]
            row_cells.append((chr(0x2800 + mask), _STATE_NAMES[best_st], cell_hits))
        matrix.append(row_cells)
    return matrix


def compute_grid_matrix(xmin, xmax, ymin, ymax, zones=None, coord_counts=None,
                        min_hits=2, cols=14, rows=8, highlight_zone=None, live_point=None):
    """
    Computes a `rows x cols` matrix of `(state, cell_hits)` tuples for both
    the CLI ANSI grid and the curses TUI grid.
    States: 'cursor', 'hot', 'med', 'low', 'selected', 'allow', 'blocked', 'clear'.
    """
    zones = zones or []
    coord_counts = coord_counts or {}
    span_x = max(1, xmax - xmin)
    span_y = max(1, ymax - ymin)

    cursor_cell = None
    if live_point and live_point[0] is not None and live_point[1] is not None:
        cc = min(cols - 1, max(0, int(((live_point[0] - xmin) / span_x) * cols)))
        cr = min(rows - 1, max(0, int(((live_point[1] - ymin) / span_y) * rows)))
        cursor_cell = (cr, cc)

    hit_grid = [[0 for _ in range(cols)] for _ in range(rows)]
    for (hx, hy), cnt in coord_counts.items():
        c = min(cols - 1, max(0, int(((hx - xmin) / span_x) * cols)))
        r = min(rows - 1, max(0, int(((hy - ymin) / span_y) * rows)))
        hit_grid[r][c] += cnt

    max_cell_hits = max((max(row) for row in hit_grid), default=0)
    matrix = []
    for r in range(rows):
        y0 = ymin + (r / rows) * span_y
        y1 = ymin + ((r + 1) / rows) * span_y
        row_cells = []
        for c in range(cols):
            x0 = xmin + (c / cols) * span_x
            x1 = xmin + ((c + 1) / cols) * span_x
            cell_hits = hit_grid[r][c]
            samples = (
                ((x0 + x1) * 0.5, (y0 + y1) * 0.5),
                (x0 + (x1 - x0) * 0.2, y0 + (y1 - y0) * 0.2),
                (x0 + (x1 - x0) * 0.8, y0 + (y1 - y0) * 0.2),
                (x0 + (x1 - x0) * 0.2, y0 + (y1 - y0) * 0.8),
                (x0 + (x1 - x0) * 0.8, y0 + (y1 - y0) * 0.8),
            )
            in_highlight = bool(highlight_zone and any(highlight_zone.contains(sx, sy) for sx, sy in samples))
            in_allow = bool(zones and any(getattr(dz, "allow", False) and any(dz.contains(sx, sy) for sx, sy in samples) for dz in zones))
            in_zone = bool(zones and any(not getattr(dz, "allow", False) and any(dz.contains(sx, sy) for sx, sy in samples) for dz in zones))

            if cursor_cell == (r, c):
                state = "cursor"
            elif cell_hits > 0:
                if cell_hits >= min_hits and (max_cell_hits <= min_hits or cell_hits >= max(min_hits, max_cell_hits * 0.4)):
                    state = "hot"
                elif cell_hits >= max(2, min_hits // 2):
                    state = "med"
                else:
                    state = "low"
            elif in_highlight:
                state = "selected"
            elif in_allow:
                state = "allow"
            elif in_zone:
                state = "blocked"
            else:
                state = "clear"
            row_cells.append((state, cell_hits))
        matrix.append(row_cells)
    return matrix


def render_terminal_grid(xmin, xmax, ymin, ymax, zones=None, coord_counts=None, min_hits=2,
                         cols=14, rows=8, use_color=None, highlight_zone=None):
    """Renders a proportional 2D tile grid of the touchscreen in the terminal."""
    if use_color is None:
        use_color = STYLE.enabled

    matrix = compute_grid_matrix(
        xmin, xmax, ymin, ymax, zones=zones, coord_counts=coord_counts,
        min_hits=min_hits, cols=cols, rows=rows, highlight_zone=highlight_zone,
    )

    def color_tile(code, ch):
        return f"\x1b[{code}m{ch}\x1b[0m" if use_color else ch

    grid_inner_w = cols * 3 - 1
    ruler = [" "] * grid_inner_w
    for pos, lbl in ((0, "0%"), (grid_inner_w // 2 - 1, "50%"), (max(0, grid_inner_w - 4), "100%")):
        for i, ch in enumerate(lbl):
            if 0 <= pos + i < grid_inner_w:
                ruler[pos + i] = ch
    lines = ["     " + "".join(ruler)]

    tile_map = {
        "cursor": ("93", "<>"),
        "hot": ("91", "##"),
        "med": ("93", "OO"),
        "low": ("96", "oo"),
        "selected": ("95", "**"),
        "allow": ("92", "++"),
        "blocked": ("91", "XX"),
        "clear": ("34", ".."),
    }

    for r, row_cells in enumerate(matrix):
        if r == 0:
            y_lbl = "  0%"
        elif r == rows // 2:
            y_lbl = " 50%"
        elif r == rows - 1:
            y_lbl = "100%"
        else:
            y_lbl = "    "
        cells = []
        for state, _ in row_cells:
            code, ascii_ch = tile_map[state]
            cells.append(color_tile(code, "██" if use_color else ascii_ch))
        lines.append(f"{y_lbl} " + " ".join(cells))

    if coord_counts and not zones:
        legend = (
            f"     {color_tile('34', '██' if use_color else '..')} 0 hits  "
            f"{color_tile('96', '██' if use_color else 'oo')} low  "
            f"{color_tile('93', '██' if use_color else 'OO')} med  "
            f"{color_tile('91', '██' if use_color else '##')} hotspot (>={min_hits})"
        )
    elif zones and coord_counts:
        legend = (
            f"     {color_tile('34', '██' if use_color else '..')} clear  "
            f"{color_tile('96', '██' if use_color else 'oo')} low hits  "
            f"{color_tile('91', '██' if use_color else 'XX')} blocked/hotspot"
        )
    else:
        legend = (
            f"     {color_tile('34', '██' if use_color else '..')} active touch  "
            f"{color_tile('91', '██' if use_color else 'XX')} deadzone blocked"
        )
    lines.append(legend)
    return lines


def print_terminal_grid(xmin, xmax, ymin, ymax, zones=None, coord_counts=None, min_hits=2, cols=14, rows=8):
    """Prints a 2D terminal screen tile grid."""
    for line in render_terminal_grid(xmin, xmax, ymin, ymax, zones=zones, coord_counts=coord_counts,
                                     min_hits=min_hits, cols=cols, rows=rows):
        print(line)


def _zone_extra_fields(z):
    extra = {}
    if getattr(z, "min_pressure", None) is not None:
        extra["min_pressure"] = z.min_pressure
    if getattr(z, "min_touch_major", None) is not None:
        extra["min_touch_major"] = z.min_touch_major
    if getattr(z, "max_duration", None) is not None:
        extra["max_duration"] = z.max_duration
    return extra


def zones_to_pct_payload(zones, bounds):
    """Converts Deadzone/DeadzoneCircle objects into 0..100 percentage descriptors for the web grid test."""
    xmin, xmax, ymin, ymax = bounds
    span_x = max(1, xmax - xmin)
    span_y = max(1, ymax - ymin)
    scale = max(1.0, (span_x + span_y) / 200.0)
    out = []
    for idx, z in enumerate(zones):
        if isinstance(z, DeadzoneCircle):
            item = {
                "index": idx,
                "type": "circle",
                "cx": round(((z.cx - xmin) / span_x) * 100.0, 2),
                "cy": round(((z.cy - ymin) / span_y) * 100.0, 2),
                "r": round((z.radius / scale), 2),
                "allow": bool(getattr(z, "allow", False)),
                "desc": z.desc,
            }
        else:
            item = {
                "index": idx,
                "type": "rect",
                "x1": round(((z.x1 - xmin) / span_x) * 100.0, 2),
                "y1": round(((z.y1 - ymin) / span_y) * 100.0, 2),
                "x2": round(((z.x2 - xmin) / span_x) * 100.0, 2),
                "y2": round(((z.y2 - ymin) / span_y) * 100.0, 2),
                "allow": bool(getattr(z, "allow", False)),
                "desc": z.desc,
            }
        item.update(_zone_extra_fields(z))
        out.append(item)
    return out


def pct_payload_to_zones(items, bounds):
    """Converts percentage zone dicts from the web visual editor into Deadzone/DeadzoneCircle objects."""
    xmin, xmax, ymin, ymax = bounds
    span_x = max(1, xmax - xmin)
    span_y = max(1, ymax - ymin)
    scale = max(1.0, (span_x + span_y) / 200.0)
    zones = []
    for item in items:
        allow = bool(item.get("allow", False))
        cond_kw = {
            "min_pressure": item.get("min_pressure"),
            "min_touch_major": item.get("min_touch_major"),
            "max_duration": item.get("max_duration"),
        }
        if item.get("type") == "circle":
            cx = int(round(xmin + (float(item["cx"]) / 100.0) * span_x))
            cy = int(round(ymin + (float(item["cy"]) / 100.0) * span_y))
            r = max(5, int(round(float(item["r"]) * scale)))
            desc = item.get("desc") or (f"allow-{item['cx']}%,{item['cy']}%" if allow else f"drawn-{item['cx']}%,{item['cy']}%")
            zones.append(DeadzoneCircle(cx, cy, r, desc=desc, allow=allow, **cond_kw))
        else:
            x1 = int(round(xmin + (float(item["x1"]) / 100.0) * span_x))
            y1 = int(round(ymin + (float(item["y1"]) / 100.0) * span_y))
            x2 = int(round(xmin + (float(item["x2"]) / 100.0) * span_x))
            y2 = int(round(ymin + (float(item["y2"]) / 100.0) * span_y))
            desc = item.get("desc") or ("allow-hole" if allow else "drawn-rect")
            zones.append(Deadzone(x1, y1, x2, y2, desc=desc, allow=allow, **cond_kw))
    return zones


def _find_blocked_zone_index(zones, x, y):
    """Returns index of the blocking zone containing `(x, y)` (unless inside an allow hole), or None."""
    if x is None or y is None:
        return None
    for dz in zones:
        if getattr(dz, "allow", False) and dz.contains(x, y):
            return None
    for idx, dz in enumerate(zones):
        if not getattr(dz, "allow", False) and dz.contains(x, y):
            return idx
    return None


def _build_cli_save_command(items, replace=True):
    flags = ["--replace"] if replace else []
    for item in items:
        if item.get("allow"):
            if item.get("type") == "circle":
                flags.append(f"--exclude-circle-pct {item['cx']} {item['cy']} {item['r']}")
            else:
                flags.append(f"--exclude-pct {item['x1']} {item['y1']} {item['x2']} {item['y2']}")
        else:
            if item.get("type") == "circle":
                flags.append(f"--point-radius-pct {item['cx']} {item['cy']} {item['r']}")
            else:
                flags.append(f"--deadzone-pct {item['x1']} {item['y1']} {item['x2']} {item['y2']}")
    flags.append("--save")
    return "sudo tdf " + " ".join(flags)


_GRID_HTML_TEMPLATE = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,user-scalable=no">
<title>Touchscreen Grid Test &amp; Visual Zone Editor</title>
<style>
  * { box-sizing: border-box; user-select: none; -webkit-user-select: none; }
  html, body {
    margin: 0; padding: 0; width: 100%; height: 100%;
    background: #07090f; color: #e5e7eb;
    font-family: system-ui, -apple-system, sans-serif;
    overflow: hidden; touch-action: none;
  }
  #canvas {
    position: fixed; inset: 0; width: 100vw; height: 100vh;
    display: block; touch-action: none; user-select: none; -webkit-user-select: none;
  }
  #touchHud {
    position: fixed; top: 10px; left: 10px; z-index: 25;
    pointer-events: none;
    background: rgba(15, 23, 42, 0.82);
    border: 1px solid rgba(71, 85, 105, 0.65);
    border-radius: 10px; padding: 5px 10px;
    font-size: 11px; line-height: 1.35; color: #cbd5e1;
    font-variant-numeric: tabular-nums;
    backdrop-filter: blur(6px);
  }
  #touchHud .dim { color: #64748b; }
  #hud {
    position: fixed; left: 50%; transform: translateX(-50%);
    z-index: 30; display: flex; flex-wrap: nowrap; align-items: center;
    gap: 4px; white-space: nowrap; max-width: 98vw;
    overflow-x: auto; scrollbar-width: none;
    background: rgba(17, 24, 39, 0.92);
    border: 1px solid #374151; border-radius: 999px;
    padding: 4px 10px; font-size: 12px;
    backdrop-filter: blur(8px);
    box-shadow: 0 8px 24px rgba(0, 0, 0, 0.5);
    touch-action: none;
  }
  #hud::-webkit-scrollbar { display: none; }
  #hud.dock-bottom { bottom: 10px; top: auto; }
  #hud.dock-top { top: 10px; bottom: auto; }
  #hud.free-drag { transform: none; }
  #hudGrip {
    cursor: grab; color: #6b7280; padding: 0 3px; font-weight: 700; letter-spacing: -1px;
  }
  #hudGrip:active { cursor: grabbing; color: #e5e7eb; }
  .sep { width: 1px; height: 18px; background: #374151; margin: 0 2px; flex-shrink: 0; }
  .pill {
    display: inline-flex; align-items: center; gap: 5px;
    padding: 3px 8px; border-radius: 999px;
    background: rgba(31, 41, 55, 0.85); border: 1px solid #374151;
    font-size: 11px; font-variant-numeric: tabular-nums; color: #d1d5db;
  }
  .dot { width: 7px; height: 7px; border-radius: 50%; background: #6b7280; flex-shrink: 0; }
  .dot.on { background: #22c55e; box-shadow: 0 0 6px #22c55e; }
  .dot.bypass { background: #f59e0b; box-shadow: 0 0 6px #f59e0b; }
  button, select {
    background: #1f2937; color: #f3f4f6;
    border: 1px solid #4b5563; border-radius: 999px;
    padding: 3px 9px; cursor: pointer; font-size: 11.5px; line-height: 1.3;
    flex-shrink: 0; transition: background 0.12s, border-color 0.12s, opacity 0.12s;
  }
  select { padding: 3px 6px; outline: none; }
  button:hover:not(:disabled), select:hover { border-color: #9ca3af; }
  button.active { background: #2563eb; border-color: #60a5fa; color: #fff; }
  button.warn { background: #991b1b; border-color: #f87171; color: #fff; }
  button.bypass-on { background: #b45309; border-color: #fbbf24; color: #fff; }
  button.ok { background: #166534; border-color: #4ade80; color: #fff; }
  button.dirty { background: #15803d; border-color: #86efac; box-shadow: 0 0 0 1px rgba(74, 222, 128, 0.45); }
  button:disabled { opacity: 0.38; cursor: not-allowed; }
  .seg {
    display: inline-flex; border: 1px solid #4b5563; border-radius: 999px; overflow: hidden; flex-shrink: 0;
  }
  .seg button {
    border: none; border-radius: 0; padding: 3px 8px; background: #1f2937;
  }
  .seg button + button { border-left: 1px solid #4b5563; }
  .seg button.active-block { background: #b91c1c; color: #fff; }
  .seg button.active-allow { background: #15803d; color: #fff; }
  #hudHandle {
    position: fixed; bottom: 10px; right: 10px; z-index: 35; display: none;
  }
  #hudHandle button {
    background: rgba(17, 24, 39, 0.9); border-color: #4b5563;
    padding: 4px 10px; font-size: 11px; box-shadow: 0 4px 14px rgba(0, 0, 0, 0.45);
  }
  #toast {
    position: fixed; left: 50%; transform: translateX(-50%); z-index: 40;
    background: rgba(17, 24, 39, 0.95); border: 1px solid #4b5563;
    border-radius: 10px; padding: 7px 14px; font-size: 12.5px;
    display: none; max-width: 90vw; user-select: text; -webkit-user-select: text;
    box-shadow: 0 8px 24px rgba(0, 0, 0, 0.55);
  }
  #toast.pos-top { top: 52px; bottom: auto; }
  #toast.pos-bottom { bottom: 52px; top: auto; }
</style>
</head>
<body>
<canvas id="canvas"></canvas>
<div id="touchHud">
  <span id="touchSummary">Ready | Fingers: 0</span>
  <span class="dim" id="tileSummary"></span>
</div>
<div id="hud" class="dock-bottom">
  <span id="hudGrip" title="Drag toolbar">⋮⋮</span>
  <span id="svcPill" class="pill" title="Daemon service &amp; filter telemetry">
    <span id="svcDot" class="dot"></span>
    <span id="svcText">SVC: ... | Blocked: 0</span>
  </span>
  <button id="bypassBtn" title="Toggle live daemon bypass (SIGUSR1)">Bypass</button>
  <span class="sep"></span>
  <select id="densitySelect" title="Grid density preset">
    <option value="standard">Standard (27×15)</option>
    <option value="fine">Fine (48×27)</option>
    <option value="micro">Micro (64×36)</option>
    <option value="freehand">Freehand</option>
  </select>
  <span class="sep"></span>
  <button id="modeTest" class="active" title="Test multi-touch &amp; pass-through swipes">Test Touch</button>
  <button id="modeSelect" title="Select, move, resize, or delete zones">Select / Edit</button>
  <button id="modeRect" title="Draw rectangular zone">Rect</button>
  <button id="modeCircle" title="Draw circular zone">Circle</button>
  <button id="modeEdge" title="Snap flush edge deadzone along nearest border">Edge</button>
  <div class="seg" title="Drawing polarity: Block touches vs Allow hole">
    <button id="polBlock" class="active-block">Block</button>
    <button id="polAllow">Allow</button>
  </div>
  <span class="sep"></span>
  <button id="delBtn" class="warn" disabled title="Delete selected zone (Del/Backspace)">Delete</button>
  <button id="undoBtn" disabled title="Undo last edit (Ctrl+Z)">Undo</button>
  <button id="saveBtn" class="ok" disabled title="Save changes to config &amp; hot-reload">Save Changes</button>
  <span class="sep"></span>
  <button id="toggleOverlay" class="active" title="Toggle zone overlay">Overlay</button>
  <button id="resetBtn" title="Clear touched tiles and swipe trails">Reset</button>
  <button id="dockBtn" title="Flip toolbar between Bottom and Top">Top</button>
  <button id="hideBtn" title="Collapse toolbar (H)">Hide</button>
  <button id="fsBtn" title="Toggle fullscreen (F11)">Fullscreen</button>
</div>
<div id="hudHandle">
  <button id="showHudBtn" title="Show toolbar (H)">Toolbar [H]</button>
</div>
<div id="toast" class="pos-bottom"></div>
<script>
const DATA = __DATA_PAYLOAD__;
const canvas = document.getElementById('canvas');
const ctx = canvas.getContext('2d');
const hud = document.getElementById('hud');
const hudHandle = document.getElementById('hudHandle');
const touchSummaryEl = document.getElementById('touchSummary');
const tileSummaryEl = document.getElementById('tileSummary');
const svcDot = document.getElementById('svcDot');
const svcText = document.getElementById('svcText');
const svcPill = document.getElementById('svcPill');
const bypassBtn = document.getElementById('bypassBtn');
const densitySelect = document.getElementById('densitySelect');
const polBlockBtn = document.getElementById('polBlock');
const polAllowBtn = document.getElementById('polAllow');
const delBtn = document.getElementById('delBtn');
const undoBtn = document.getElementById('undoBtn');
const saveBtn = document.getElementById('saveBtn');
const toggleOverlayBtn = document.getElementById('toggleOverlay');
const dockBtn = document.getElementById('dockBtn');
const toastEl = document.getElementById('toast');

const DENSITY_TARGETS = { standard: 405, fine: 1296, micro: 2304, freehand: 0 };
const POINTER_COLORS = ['#38bdf8', '#a78bfa', '#34d399', '#fbbf24', '#f472b6', '#fb7185', '#22d3ee', '#c084fc'];
const TRAIL_TTL_MS = 1500;
const FLASH_TTL_MS = 650;

let viewW = Math.max(1, window.innerWidth);
let viewH = Math.max(1, window.innerHeight);
let preset = 'standard';
let cols = 27;
let rows = 15;
let tileHits = new Uint8Array(cols * rows);
let hitCount = 0;

let mode = 'test'; // test | select | rect | circle | edge
let allowMode = false;
let showOverlay = true;
let dockPos = 'bottom'; // bottom | top
let hudCollapsed = false;

let nextUid = 1;
let savedZones = [];
let zones = [];
let undoStack = [];
let selectedIndex = -1;
let hoverIndex = -1;

let activePointers = new Map();
let fadingTrails = [];
let pointerTimestamps = [];
let lastPointerInfo = null;
let drawDrag = null;
let editDrag = null;
let geoHud = null;

let prevBlockedCount = null;
let zoneFlashUntil = new Map();
let statusState = {
  daemon_active: false,
  mode: 'PASS-THROUGH',
  bypass_active: false,
  blocked: 0,
  passed: 0,
  can_write: true
};

function clamp(v, lo, hi) { return Math.min(hi, Math.max(lo, v)); }

function drawRoundRectPath(x, y, w, h, r) {
  const rad = Math.min(r, w * 0.5, h * 0.5);
  ctx.beginPath();
  if (typeof ctx.roundRect === 'function') {
    ctx.roundRect(x, y, w, h, rad);
  } else {
    ctx.moveTo(x + rad, y);
    ctx.arcTo(x + w, y, x + w, y + h, rad);
    ctx.arcTo(x + w, y + h, x, y + h, rad);
    ctx.arcTo(x, y + h, x, y, rad);
    ctx.arcTo(x, y, x + w, y, rad);
    ctx.closePath();
  }
}

function cloneZone(z, keepUid = true) {
  const c = Object.assign({}, z);
  if (!keepUid || !c.uid) c.uid = nextUid++;
  return c;
}

function zoneSignature(z) {
  if (z.type === 'circle') {
    return `c:${(+z.cx).toFixed(2)}:${(+z.cy).toFixed(2)}:${(+z.r).toFixed(2)}:${!!z.allow}`;
  }
  const x1 = Math.min(z.x1, z.x2), x2 = Math.max(z.x1, z.x2);
  const y1 = Math.min(z.y1, z.y2), y2 = Math.max(z.y1, z.y2);
  return `r:${x1.toFixed(2)}:${y1.toFixed(2)}:${x2.toFixed(2)}:${y2.toFixed(2)}:${!!z.allow}`;
}

function initZonesFromSaved(list) {
  savedZones = (list || []).map(z => {
    const c = cloneZone(z, false);
    c.savedSig = zoneSignature(c);
    return c;
  });
  zones = savedZones.map(z => cloneZone(z, true));
  undoStack = [];
  selectedIndex = -1;
  hoverIndex = -1;
  syncActionButtons();
}

function isZoneDirty(z) {
  if (!z.savedSig) return true;
  return zoneSignature(z) !== z.savedSig;
}

function isEditorDirty() {
  if (zones.length !== savedZones.length) return true;
  for (let i = 0; i < zones.length; i++) {
    if (isZoneDirty(zones[i]) || zones[i].uid !== savedZones[i].uid) return true;
  }
  return false;
}

function pushUndoSnapshot() {
  undoStack.push(zones.map(z => cloneZone(z, true)));
  if (undoStack.length > 50) undoStack.shift();
}

function syncActionButtons() {
  const dirty = isEditorDirty();
  undoBtn.disabled = undoStack.length === 0;
  saveBtn.disabled = !dirty;
  saveBtn.classList.toggle('dirty', dirty);
  delBtn.disabled = !(selectedIndex >= 0 && selectedIndex < zones.length);
  updateHudReadout();
}

function showToast(msg) {
  toastEl.textContent = msg;
  toastEl.className = dockPos === 'top' ? 'pos-top' : 'pos-bottom';
  toastEl.style.display = 'block';
  clearTimeout(showToast._timer);
  showToast._timer = setTimeout(() => {
    if (toastEl.textContent === msg) toastEl.style.display = 'none';
  }, 6000);
}

function computeGridDims(presetKey, w, h) {
  const target = DENSITY_TARGETS[presetKey] || 0;
  if (!target) return { cols: 0, rows: 0 };
  const aspect = Math.max(0.2, w / Math.max(1, h));
  const r = Math.max(4, Math.round(Math.sqrt(target / aspect)));
  const c = Math.max(4, Math.round(r * aspect));
  return { cols: c, rows: r };
}

function rebuildTileGrid(preserveIfSame = false) {
  const dims = computeGridDims(preset, viewW, viewH);
  if (preserveIfSame && dims.cols === cols && dims.rows === rows && tileHits.length === cols * rows) {
    updateHudReadout();
    return;
  }
  cols = dims.cols;
  rows = dims.rows;
  tileHits = new Uint8Array(cols * rows);
  hitCount = 0;
  updateHudReadout();
}

function resizeCanvas() {
  viewW = Math.max(1, window.innerWidth);
  viewH = Math.max(1, window.innerHeight);
  const dpr = window.devicePixelRatio || 1;
  canvas.width = Math.round(viewW * dpr);
  canvas.height = Math.round(viewH * dpr);
  canvas.style.width = viewW + 'px';
  canvas.style.height = viewH + 'px';
  ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  rebuildTileGrid(true);
}

function getBoundsSpan() {
  const b = DATA.bounds || { xmin: 0, xmax: 4095, ymin: 0, ymax: 4095 };
  const spanX = Math.max(1, b.xmax - b.xmin);
  const spanY = Math.max(1, b.ymax - b.ymin);
  const scale = Math.max(1, (spanX + spanY) / 200);
  return { spanX, spanY, scale };
}

function zoneCirclePx(z) {
  const { spanX, spanY, scale } = getBoundsSpan();
  return {
    cx: (z.cx / 100) * viewW,
    cy: (z.cy / 100) * viewH,
    rx: Math.max(4, ((z.r * scale) / spanX) * viewW),
    ry: Math.max(4, ((z.r * scale) / spanY) * viewH),
  };
}

function zoneRectPx(z) {
  const x1 = (Math.min(z.x1, z.x2) / 100) * viewW;
  const y1 = (Math.min(z.y1, z.y2) / 100) * viewH;
  const x2 = (Math.max(z.x1, z.x2) / 100) * viewW;
  const y2 = (Math.max(z.y1, z.y2) / 100) * viewH;
  return { x1, y1, x2, y2, w: Math.max(1, x2 - x1), h: Math.max(1, y2 - y1) };
}

function pxDeltaToCircleRPct(dxPx, dyPx) {
  const { spanX, spanY, scale } = getBoundsSpan();
  const dxRaw = (dxPx / viewW) * spanX;
  const dyRaw = (dyPx / viewH) * spanY;
  return Math.max(0.5, Math.hypot(dxRaw, dyRaw) / scale);
}

function toPct(x, y) {
  return {
    px: clamp((x / viewW) * 100, 0, 100),
    py: clamp((y / viewH) * 100, 0, 100)
  };
}

function clientToCell(x, y) {
  if (cols <= 0 || rows <= 0) return null;
  return {
    c: clamp(Math.floor((x / viewW) * cols), 0, cols - 1),
    r: clamp(Math.floor((y / viewH) * rows), 0, rows - 1)
  };
}

function markCell(c, r) {
  if (c < 0 || c >= cols || r < 0 || r >= rows) return;
  const idx = r * cols + c;
  if (!tileHits[idx]) {
    tileHits[idx] = 1;
    hitCount++;
  }
}

function markBresenham(c0, r0, c1, r1) {
  let x = c0, y = r0;
  const dx = Math.abs(c1 - c0), dy = Math.abs(r1 - r0);
  const sx = c0 < c1 ? 1 : -1, sy = r0 < r1 ? 1 : -1;
  let err = dx - dy;
  while (true) {
    markCell(x, y);
    if (x === c1 && y === r1) break;
    const e2 = 2 * err;
    if (e2 > -dy) { err -= dy; x += sx; }
    if (e2 < dx) { err += dx; y += sy; }
  }
}

function recordPointerSample(now) {
  pointerTimestamps.push(now);
  const cutoff = now - 1000;
  while (pointerTimestamps.length && pointerTimestamps[0] < cutoff) {
    pointerTimestamps.shift();
  }
}

function computePointerHz(now) {
  const cutoff = now - 1000;
  while (pointerTimestamps.length && pointerTimestamps[0] < cutoff) {
    pointerTimestamps.shift();
  }
  if (activePointers.size === 0 && pointerTimestamps.length < 2) return 0;
  if (pointerTimestamps.length < 2) return 0;
  const spanSec = Math.max(0.1, (now - pointerTimestamps[0]) / 1000);
  return Math.round((pointerTimestamps.length - 1) / spanSec);
}

function updateHudReadout(now = performance.now()) {
  const fingers = activePointers.size;
  const hz = computePointerHz(now);
  let ptrPart = '';
  if (lastPointerInfo) {
    ptrPart = ` | (${Math.round(lastPointerInfo.x)}px, ${Math.round(lastPointerInfo.y)}px) [${lastPointerInfo.px.toFixed(1)}%, ${lastPointerInfo.py.toFixed(1)}%]`;
  }
  const hzPart = fingers > 0 || hz > 0 ? ` | ${hz} Hz` : '';
  touchSummaryEl.textContent = `Fingers: ${fingers}${ptrPart}${hzPart}`;
  if (cols > 0 && rows > 0) {
    tileSummaryEl.textContent = ` | Tiles: ${hitCount}/${cols * rows} (${cols}×${rows})`;
  } else {
    tileSummaryEl.textContent = ' | Freehand';
  }
}

function describeZoneHud(z) {
  const pol = z.allow ? 'ALLOW' : 'BLOCK';
  if (z.type === 'circle') {
    const c = zoneCirclePx(z);
    const rPx = Math.round((c.rx + c.ry) * 0.5);
    return `X: ${(+z.cx).toFixed(1)}%, Y: ${(+z.cy).toFixed(1)}%, r: ${(+z.r).toFixed(1)}% (~${rPx} px) [${pol}]`;
  }
  const x1 = Math.min(z.x1, z.x2), x2 = Math.max(z.x1, z.x2);
  const y1 = Math.min(z.y1, z.y2), y2 = Math.max(z.y1, z.y2);
  const wPx = Math.round(((x2 - x1) / 100) * viewW);
  const hPx = Math.round(((y2 - y1) / 100) * viewH);
  return `X: ${x1.toFixed(1)}%..${x2.toFixed(1)}%, Y: ${y1.toFixed(1)}%..${y2.toFixed(1)}% (${wPx}×${hPx} px) [${pol}]`;
}

function makeDrawPreviewZone() {
  if (!drawDrag) return null;
  const { kind, start, cur, edgeSide } = drawDrag;
  if (kind === 'circle') {
    const r = pxDeltaToCircleRPct(cur.x - start.x, cur.y - start.y);
    return {
      type: 'circle',
      cx: +start.px.toFixed(2),
      cy: +start.py.toFixed(2),
      r: +r.toFixed(2),
      allow: allowMode,
      desc: ''
    };
  }
  if (kind === 'edge') {
    if (edgeSide === 'left') {
      return { type: 'rect', x1: 0, y1: 0, x2: +clamp(cur.px, 0.5, 50).toFixed(2), y2: 100, allow: allowMode, desc: 'edge-left' };
    }
    if (edgeSide === 'right') {
      return { type: 'rect', x1: +clamp(cur.px, 50, 99.5).toFixed(2), y1: 0, x2: 100, y2: 100, allow: allowMode, desc: 'edge-right' };
    }
    if (edgeSide === 'top') {
      return { type: 'rect', x1: 0, y1: 0, x2: 100, y2: +clamp(cur.py, 0.5, 50).toFixed(2), allow: allowMode, desc: 'edge-top' };
    }
    return { type: 'rect', x1: 0, y1: +clamp(cur.py, 50, 99.5).toFixed(2), x2: 100, y2: 100, allow: allowMode, desc: 'edge-bottom' };
  }
  return {
    type: 'rect',
    x1: +Math.min(start.px, cur.px).toFixed(2),
    y1: +Math.min(start.py, cur.py).toFixed(2),
    x2: +Math.max(start.px, cur.px).toFixed(2),
    y2: +Math.max(start.py, cur.py).toFixed(2),
    allow: allowMode,
    desc: ''
  };
}

function nearestScreenEdge(px, py) {
  const dists = [
    ['left', px],
    ['right', 100 - px],
    ['top', py],
    ['bottom', 100 - py]
  ];
  dists.sort((a, b) => a[1] - b[1]);
  return dists[0][0];
}

function hitTestSelectedHandle(x, y) {
  if (selectedIndex < 0 || selectedIndex >= zones.length) return null;
  const z = zones[selectedIndex];
  if (z.type === 'circle') {
    const c = zoneCirclePx(z);
    if (Math.hypot(x - (c.cx + c.rx), y - c.cy) <= 18) return 'radius';
    const normD = Math.hypot((x - c.cx) / c.rx, (y - c.cy) / c.ry);
    const avgR = (c.rx + c.ry) * 0.5;
    if (Math.abs(normD - 1.0) * avgR <= 14) return 'radius';
    return null;
  }
  const r = zoneRectPx(z);
  const corners = [
    ['nw', r.x1, r.y1],
    ['ne', r.x2, r.y1],
    ['sw', r.x1, r.y2],
    ['se', r.x2, r.y2]
  ];
  for (const [key, cx, cy] of corners) {
    if (Math.hypot(x - cx, y - cy) <= 16) return key;
  }
  return null;
}

function hitTestZone(x, y) {
  for (let i = zones.length - 1; i >= 0; i--) {
    const z = zones[i];
    if (z.type === 'circle') {
      const c = zoneCirclePx(z);
      const norm = Math.pow((x - c.cx) / c.rx, 2) + Math.pow((y - c.cy) / c.ry, 2);
      if (norm <= 1.0) return i;
    } else {
      const r = zoneRectPx(z);
      if (x >= r.x1 && x <= r.x2 && y >= r.y1 && y <= r.y2) return i;
    }
  }
  return -1;
}

function updateSelectCursor(x, y) {
  if (mode !== 'select') {
    canvas.style.cursor = mode === 'test' ? 'default' : 'crosshair';
    return;
  }
  const h = hitTestSelectedHandle(x, y);
  if (h === 'nw' || h === 'se') { canvas.style.cursor = 'nwse-resize'; return; }
  if (h === 'ne' || h === 'sw') { canvas.style.cursor = 'nesw-resize'; return; }
  if (h === 'radius') { canvas.style.cursor = 'ew-resize'; return; }
  canvas.style.cursor = hitTestZone(x, y) >= 0 ? 'move' : 'default';
}

function setMode(m) {
  mode = m;
  drawDrag = null;
  editDrag = null;
  geoHud = null;
  if (m !== 'select') selectedIndex = -1;
  for (const [id, val] of [
    ['modeTest', 'test'], ['modeSelect', 'select'], ['modeRect', 'rect'], ['modeCircle', 'circle'], ['modeEdge', 'edge']
  ]) {
    document.getElementById(id).classList.toggle('active', mode === val);
  }
  updateSelectCursor(viewW * 0.5, viewH * 0.5);
  syncActionButtons();
}

function setPolarity(isAllow) {
  allowMode = !!isAllow;
  polBlockBtn.classList.toggle('active-block', !allowMode);
  polAllowBtn.classList.toggle('active-allow', allowMode);
}

function toggleHudCollapsed(forceState) {
  hudCollapsed = typeof forceState === 'boolean' ? forceState : !hudCollapsed;
  hud.style.display = hudCollapsed ? 'none' : 'flex';
  hudHandle.style.display = hudCollapsed ? 'block' : 'none';
}

function flipDock() {
  dockPos = dockPos === 'bottom' ? 'top' : 'bottom';
  hud.classList.remove('free-drag', 'dock-top', 'dock-bottom');
  hud.classList.add(dockPos === 'top' ? 'dock-top' : 'dock-bottom');
  hud.style.left = '50%';
  hud.style.top = '';
  hud.style.bottom = '';
  dockBtn.textContent = dockPos === 'top' ? 'Bottom' : 'Top';
}

function deleteSelectedZone() {
  if (selectedIndex < 0 || selectedIndex >= zones.length) return;
  pushUndoSnapshot();
  zones.splice(selectedIndex, 1);
  selectedIndex = -1;
  hoverIndex = -1;
  geoHud = null;
  syncActionButtons();
}

function undoLastEdit() {
  if (!undoStack.length) return;
  zones = undoStack.pop();
  if (selectedIndex >= zones.length) selectedIndex = -1;
  hoverIndex = -1;
  geoHud = null;
  syncActionButtons();
}

canvas.addEventListener('pointerdown', e => {
  e.preventDefault();
  try { canvas.setPointerCapture(e.pointerId); } catch (_) {}
  const now = performance.now();
  const pt = toPct(e.clientX, e.clientY);
  lastPointerInfo = { x: e.clientX, y: e.clientY, px: pt.px, py: pt.py };
  recordPointerSample(now);

  if (mode === 'test') {
    const color = POINTER_COLORS[Math.abs(e.pointerId) % POINTER_COLORS.length];
    const cell = clientToCell(e.clientX, e.clientY);
    if (cell) markCell(cell.c, cell.r);
    activePointers.set(e.pointerId, {
      id: e.pointerId,
      x: e.clientX,
      y: e.clientY,
      prevCell: cell,
      color,
      trail: [{ x: e.clientX, y: e.clientY, t: now }]
    });
    updateHudReadout(now);
    return;
  }

  if (mode === 'select') {
    const handle = hitTestSelectedHandle(e.clientX, e.clientY);
    if (handle) {
      const z = zones[selectedIndex];
      editDrag = {
        pointerId: e.pointerId,
        action: handle,
        startX: e.clientX,
        startY: e.clientY,
        startPx: pt.px,
        startPy: pt.py,
        orig: cloneZone(z, true),
        preSnapshot: zones.map(item => cloneZone(item, true))
      };
      geoHud = { x: e.clientX, y: e.clientY, text: describeZoneHud(z) };
      return;
    }
    const hitIdx = hitTestZone(e.clientX, e.clientY);
    selectedIndex = hitIdx;
    syncActionButtons();
    if (hitIdx >= 0) {
      const z = zones[hitIdx];
      editDrag = {
        pointerId: e.pointerId,
        action: 'move',
        startX: e.clientX,
        startY: e.clientY,
        startPx: pt.px,
        startPy: pt.py,
        orig: cloneZone(z, true),
        preSnapshot: zones.map(item => cloneZone(item, true))
      };
      geoHud = { x: e.clientX, y: e.clientY, text: `#${hitIdx} ` + describeZoneHud(z) };
    } else {
      geoHud = null;
    }
    return;
  }

  const edgeSide = mode === 'edge' ? nearestScreenEdge(pt.px, pt.py) : null;
  drawDrag = {
    pointerId: e.pointerId,
    kind: mode,
    edgeSide,
    start: { x: e.clientX, y: e.clientY, px: pt.px, py: pt.py },
    cur: { x: e.clientX, y: e.clientY, px: pt.px, py: pt.py }
  };
  const preview = makeDrawPreviewZone();
  if (preview) geoHud = { x: e.clientX, y: e.clientY, text: describeZoneHud(preview) };
});

canvas.addEventListener('pointermove', e => {
  const now = performance.now();
  const events = (e.getCoalescedEvents ? e.getCoalescedEvents() : null);
  const list = (events && events.length) ? events : [e];

  if (mode === 'test') {
    const ptr = activePointers.get(e.pointerId);
    if (!ptr) {
      const pt = toPct(e.clientX, e.clientY);
      lastPointerInfo = { x: e.clientX, y: e.clientY, px: pt.px, py: pt.py };
      hoverIndex = showOverlay ? hitTestZone(e.clientX, e.clientY) : -1;
      updateHudReadout(now);
      return;
    }
    for (const ev of list) {
      const t = performance.now();
      recordPointerSample(t);
      const cell = clientToCell(ev.clientX, ev.clientY);
      if (cell && ptr.prevCell) {
        markBresenham(ptr.prevCell.c, ptr.prevCell.r, cell.c, cell.r);
      } else if (cell) {
        markCell(cell.c, cell.r);
      }
      ptr.prevCell = cell;
      ptr.x = ev.clientX;
      ptr.y = ev.clientY;
      ptr.trail.push({ x: ev.clientX, y: ev.clientY, t });
    }
    const pt = toPct(e.clientX, e.clientY);
    lastPointerInfo = { x: e.clientX, y: e.clientY, px: pt.px, py: pt.py };
    updateHudReadout(now);
    return;
  }

  const pt = toPct(e.clientX, e.clientY);
  lastPointerInfo = { x: e.clientX, y: e.clientY, px: pt.px, py: pt.py };
  updateHudReadout(now);

  if (mode === 'select' && editDrag && editDrag.pointerId === e.pointerId) {
    const z = zones[selectedIndex];
    const orig = editDrag.orig;
    if (editDrag.action === 'move') {
      const dpx = pt.px - editDrag.startPx;
      const dpy = pt.py - editDrag.startPy;
      if (z.type === 'circle') {
        z.cx = +clamp(orig.cx + dpx, 0, 100).toFixed(2);
        z.cy = +clamp(orig.cy + dpy, 0, 100).toFixed(2);
      } else {
        const w = Math.abs(orig.x2 - orig.x1);
        const h = Math.abs(orig.y2 - orig.y1);
        const nx1 = clamp(Math.min(orig.x1, orig.x2) + dpx, 0, 100 - w);
        const ny1 = clamp(Math.min(orig.y1, orig.y2) + dpy, 0, 100 - h);
        z.x1 = +nx1.toFixed(2);
        z.y1 = +ny1.toFixed(2);
        z.x2 = +(nx1 + w).toFixed(2);
        z.y2 = +(ny1 + h).toFixed(2);
      }
    } else if (editDrag.action === 'radius' && z.type === 'circle') {
      const c = zoneCirclePx(orig);
      z.r = +pxDeltaToCircleRPct(e.clientX - c.cx, e.clientY - c.cy).toFixed(2);
    } else if (z.type !== 'circle') {
      const ox1 = Math.min(orig.x1, orig.x2), ox2 = Math.max(orig.x1, orig.x2);
      const oy1 = Math.min(orig.y1, orig.y2), oy2 = Math.max(orig.y1, orig.y2);
      let nx1 = ox1, ny1 = oy1, nx2 = ox2, ny2 = oy2;
      if (editDrag.action.includes('w')) nx1 = clamp(pt.px, 0, ox2 - 0.5);
      if (editDrag.action.includes('e')) nx2 = clamp(pt.px, ox1 + 0.5, 100);
      if (editDrag.action.includes('n')) ny1 = clamp(pt.py, 0, oy2 - 0.5);
      if (editDrag.action.includes('s')) ny2 = clamp(pt.py, oy1 + 0.5, 100);
      z.x1 = +nx1.toFixed(2);
      z.y1 = +ny1.toFixed(2);
      z.x2 = +nx2.toFixed(2);
      z.y2 = +ny2.toFixed(2);
    }
    geoHud = { x: e.clientX, y: e.clientY, text: `#${selectedIndex} ` + describeZoneHud(z) };
    syncActionButtons();
    return;
  }

  if (drawDrag && drawDrag.pointerId === e.pointerId) {
    drawDrag.cur = { x: e.clientX, y: e.clientY, px: pt.px, py: pt.py };
    const preview = makeDrawPreviewZone();
    if (preview) geoHud = { x: e.clientX, y: e.clientY, text: describeZoneHud(preview) };
    return;
  }

  hoverIndex = showOverlay ? hitTestZone(e.clientX, e.clientY) : -1;
  updateSelectCursor(e.clientX, e.clientY);
  if (mode === 'select' && hoverIndex >= 0) {
    geoHud = { x: e.clientX, y: e.clientY, text: `#${hoverIndex} ` + describeZoneHud(zones[hoverIndex]) };
  } else if (!drawDrag && !editDrag) {
    geoHud = null;
  }
});

function finishPointer(e) {
  if (mode === 'test') {
    const ptr = activePointers.get(e.pointerId);
    if (ptr) {
      if (ptr.trail.length > 0) {
        fadingTrails.push({ color: ptr.color, points: ptr.trail });
      }
      activePointers.delete(e.pointerId);
      updateHudReadout();
    }
    return;
  }

  if (editDrag && editDrag.pointerId === e.pointerId) {
    const z = zones[selectedIndex];
    if (z && zoneSignature(z) !== zoneSignature(editDrag.orig)) {
      undoStack.push(editDrag.preSnapshot);
      if (undoStack.length > 50) undoStack.shift();
    }
    editDrag = null;
    geoHud = null;
    syncActionButtons();
    return;
  }

  if (drawDrag && drawDrag.pointerId === e.pointerId) {
    const z = makeDrawPreviewZone();
    if (z) {
      let valid = true;
      if (z.type === 'circle') {
        if (Math.hypot(drawDrag.cur.x - drawDrag.start.x, drawDrag.cur.y - drawDrag.start.y) < 3) {
          z.r = 2.5;
        }
      } else if (drawDrag.kind === 'edge') {
        if (drawDrag.edgeSide === 'left' && z.x2 < 1.2) z.x2 = 2.5;
        if (drawDrag.edgeSide === 'right' && z.x1 > 98.8) z.x1 = 97.5;
        if (drawDrag.edgeSide === 'top' && z.y2 < 1.2) z.y2 = 2.5;
        if (drawDrag.edgeSide === 'bottom' && z.y1 > 98.8) z.y1 = 97.5;
      } else {
        if (Math.abs(z.x2 - z.x1) < 0.4 && Math.abs(z.y2 - z.y1) < 0.4) {
          valid = false;
        }
      }
      if (valid) {
        pushUndoSnapshot();
        zones.push(cloneZone(z, false));
      }
    }
    drawDrag = null;
    geoHud = null;
    syncActionButtons();
  }
}

window.addEventListener('pointerup', finishPointer);
window.addEventListener('pointercancel', finishPointer);

function drawZoneOnCanvas(z, idx, options) {
  const { isSelected, isHovered, isPreview, flashAlpha } = options;
  const isAllow = !!z.allow;
  const dirty = isPreview || isZoneDirty(z);

  let fillStyle;
  let strokeStyle;
  if (isAllow) {
    fillStyle = 'rgba(34, 197, 94, 0.28)';
    strokeStyle = dirty ? 'rgba(250, 204, 21, 0.95)' : 'rgba(74, 222, 128, 0.95)';
  } else {
    fillStyle = dirty ? 'rgba(245, 158, 11, 0.26)' : 'rgba(239, 68, 68, 0.30)';
    strokeStyle = dirty ? 'rgba(250, 204, 21, 0.96)' : 'rgba(248, 113, 113, 0.95)';
  }

  ctx.save();
  if (dirty) ctx.setLineDash([7, 5]);
  ctx.lineWidth = isSelected ? 2.5 : (isHovered ? 2.2 : 1.75);
  ctx.fillStyle = fillStyle;
  ctx.strokeStyle = strokeStyle;

  let badgeX = 0, badgeY = 0;
  if (z.type === 'circle') {
    const c = zoneCirclePx(z);
    ctx.beginPath();
    ctx.ellipse(c.cx, c.cy, c.rx, c.ry, 0, 0, Math.PI * 2);
    ctx.fill();
    ctx.stroke();

    if (flashAlpha > 0) {
      ctx.save();
      ctx.setLineDash([]);
      ctx.strokeStyle = `rgba(251, 146, 60, ${flashAlpha})`;
      ctx.lineWidth = 6 * flashAlpha + 2;
      ctx.beginPath();
      ctx.ellipse(c.cx, c.cy, c.rx + 4, c.ry + 4, 0, 0, Math.PI * 2);
      ctx.stroke();
      ctx.restore();
    }

    if (isSelected) {
      ctx.setLineDash([]);
      ctx.strokeStyle = '#38bdf8';
      ctx.lineWidth = 2;
      ctx.beginPath();
      ctx.ellipse(c.cx, c.cy, c.rx + 2, c.ry + 2, 0, 0, Math.PI * 2);
      ctx.stroke();
      // Perimeter radius handle
      ctx.fillStyle = '#38bdf8';
      ctx.strokeStyle = '#0f172a';
      ctx.lineWidth = 1.5;
      ctx.beginPath();
      ctx.arc(c.cx + c.rx, c.cy, 6, 0, Math.PI * 2);
      ctx.fill();
      ctx.stroke();
    }
    badgeX = c.cx;
    badgeY = Math.max(14, c.cy - c.ry - 10);
  } else {
    const r = zoneRectPx(z);
    ctx.fillRect(r.x1, r.y1, r.w, r.h);
    ctx.strokeRect(r.x1, r.y1, r.w, r.h);

    if (flashAlpha > 0) {
      ctx.save();
      ctx.setLineDash([]);
      ctx.strokeStyle = `rgba(251, 146, 60, ${flashAlpha})`;
      ctx.lineWidth = 6 * flashAlpha + 2;
      ctx.strokeRect(r.x1 - 2, r.y1 - 2, r.w + 4, r.h + 4);
      ctx.restore();
    }

    if (isSelected) {
      ctx.setLineDash([]);
      ctx.strokeStyle = '#38bdf8';
      ctx.lineWidth = 2;
      ctx.strokeRect(r.x1 - 1, r.y1 - 1, r.w + 2, r.h + 2);
      const handles = [
        [r.x1, r.y1], [r.x2, r.y1], [r.x1, r.y2], [r.x2, r.y2]
      ];
      ctx.fillStyle = '#38bdf8';
      ctx.strokeStyle = '#0f172a';
      ctx.lineWidth = 1.5;
      for (const [hx, hy] of handles) {
        ctx.fillRect(hx - 5, hy - 5, 10, 10);
        ctx.strokeRect(hx - 5, hy - 5, 10, 10);
      }
    }
    badgeX = clamp(r.x1 + 18, 18, viewW - 24);
    badgeY = clamp(r.y1 + 14, 14, viewH - 14);
  }

  if (idx >= 0 && (isSelected || isHovered || zones.length <= 16)) {
    ctx.setLineDash([]);
    const lbl = `#${idx}` + (dirty ? '*' : '');
    ctx.font = '600 11px system-ui, sans-serif';
    const tw = ctx.measureText(lbl).width;
    const bw = tw + 10, bh = 18;
    const bx = clamp(badgeX - bw * 0.5, 4, viewW - bw - 4);
    const by = clamp(badgeY - bh * 0.5, 4, viewH - bh - 4);
    ctx.fillStyle = isSelected ? 'rgba(2, 132, 199, 0.92)' : 'rgba(15, 23, 42, 0.85)';
    ctx.strokeStyle = isSelected ? '#7dd3fc' : strokeStyle;
    ctx.lineWidth = 1;
    drawRoundRectPath(bx, by, bw, bh, 5);
    ctx.fill();
    ctx.stroke();
    ctx.fillStyle = '#f8fafc';
    ctx.textAlign = 'center';
    ctx.textBaseline = 'middle';
    ctx.fillText(lbl, bx + bw * 0.5, by + bh * 0.5 + 0.5);
  }
  ctx.restore();
}

function drawTrail(points, color, now) {
  if (points.length < 2) return;
  ctx.save();
  ctx.lineCap = 'round';
  ctx.lineJoin = 'round';
  for (let i = 1; i < points.length; i++) {
    const p0 = points[i - 1], p1 = points[i];
    const age = now - p1.t;
    if (age > TRAIL_TTL_MS) continue;
    const alpha = Math.max(0, 1 - age / TRAIL_TTL_MS);
    ctx.strokeStyle = color;
    ctx.globalAlpha = alpha * 0.85;
    ctx.lineWidth = 3.5 * (0.4 + 0.6 * alpha);
    ctx.beginPath();
    ctx.moveTo(p0.x, p0.y);
    ctx.lineTo(p1.x, p1.y);
    ctx.stroke();
  }
  ctx.restore();
}

function renderFrame(now) {
  ctx.clearRect(0, 0, viewW, viewH);
  ctx.fillStyle = '#07090f';
  ctx.fillRect(0, 0, viewW, viewH);

  // 1. Tile Grid
  if (cols > 0 && rows > 0) {
    const pad = cols > 40 ? 1.5 : 3;
    const cellW = viewW / cols;
    const cellH = viewH / rows;
    const gap = cols > 40 ? 1 : 2.5;
    for (let r = 0; r < rows; r++) {
      const ty = r * cellH + gap * 0.5;
      const th = Math.max(1, cellH - gap);
      for (let c = 0; c < cols; c++) {
        const hit = tileHits[r * cols + c] === 1;
        const tx = c * cellW + gap * 0.5;
        const tw = Math.max(1, cellW - gap);
        ctx.fillStyle = hit ? 'rgba(59, 130, 246, 0.92)' : 'rgba(30, 58, 138, 0.24)';
        if (pad >= 2.5 && tw > 6 && th > 6) {
          drawRoundRectPath(tx, ty, tw, th, 4);
          ctx.fill();
        } else {
          ctx.fillRect(tx, ty, tw, th);
        }
        if (hit && tw > 6 && th > 6) {
          ctx.strokeStyle = 'rgba(147, 197, 253, 0.75)';
          ctx.lineWidth = 1;
          ctx.strokeRect(tx + 0.5, ty + 0.5, tw - 1, th - 1);
        }
      }
    }
  }

  // 2. Saved & Edited Zones Overlay
  if (showOverlay) {
    for (let i = 0; i < zones.length; i++) {
      const z = zones[i];
      const flashEnd = zoneFlashUntil.get(i) || 0;
      const flashAlpha = flashEnd > now ? (flashEnd - now) / FLASH_TTL_MS : 0;
      if (flashEnd && flashEnd <= now) zoneFlashUntil.delete(i);
      drawZoneOnCanvas(z, i, {
        isSelected: i === selectedIndex,
        isHovered: i === hoverIndex,
        isPreview: false,
        flashAlpha
      });
    }
    const prev = makeDrawPreviewZone();
    if (prev) {
      drawZoneOnCanvas(prev, -1, { isSelected: false, isHovered: false, isPreview: true, flashAlpha: 0 });
    }
  }

  // 3. Fading & Active Swipe Trails
  for (let i = fadingTrails.length - 1; i >= 0; i--) {
    const tr = fadingTrails[i];
    tr.points = tr.points.filter(p => (now - p.t) <= TRAIL_TTL_MS);
    if (tr.points.length < 2) {
      fadingTrails.splice(i, 1);
      continue;
    }
    drawTrail(tr.points, tr.color, now);
  }
  for (const ptr of activePointers.values()) {
    ptr.trail = ptr.trail.filter(p => (now - p.t) <= TRAIL_TTL_MS);
    drawTrail(ptr.trail, ptr.color, now);
  }

  // 4. Active Multi-Touch Rings + pointerId Tags
  for (const ptr of activePointers.values()) {
    ctx.save();
    ctx.strokeStyle = ptr.color;
    ctx.lineWidth = 2.5;
    ctx.beginPath();
    ctx.arc(ptr.x, ptr.y, 20, 0, Math.PI * 2);
    ctx.stroke();

    ctx.globalAlpha = 0.25;
    ctx.fillStyle = ptr.color;
    ctx.beginPath();
    ctx.arc(ptr.x, ptr.y, 12, 0, Math.PI * 2);
    ctx.fill();

    ctx.globalAlpha = 1;
    ctx.font = '600 11px system-ui, sans-serif';
    const tag = `ID:${ptr.id}`;
    ctx.fillStyle = 'rgba(15, 23, 42, 0.88)';
    const tw = ctx.measureText(tag).width + 8;
    const tx = clamp(ptr.x - tw * 0.5, 4, viewW - tw - 4);
    const ty = clamp(ptr.y - 38, 4, viewH - 22);
    drawRoundRectPath(tx, ty, tw, 17, 4);
    ctx.fill();
    ctx.fillStyle = ptr.color;
    ctx.textAlign = 'center';
    ctx.textBaseline = 'middle';
    ctx.fillText(tag, tx + tw * 0.5, ty + 9);
    ctx.restore();
  }

  // 5. Floating Live Geometry HUD
  if (geoHud && geoHud.text) {
    ctx.save();
    ctx.font = '600 11.5px system-ui, sans-serif';
    const padX = 8;
    const boxW = ctx.measureText(geoHud.text).width + padX * 2;
    const boxH = 22;
    let gx = geoHud.x + 16;
    let gy = geoHud.y - 30;
    if (gx + boxW > viewW - 8) gx = geoHud.x - boxW - 14;
    if (gy < 8) gy = geoHud.y + 18;
    gx = clamp(gx, 6, viewW - boxW - 6);
    gy = clamp(gy, 6, viewH - boxH - 6);
    ctx.fillStyle = 'rgba(15, 23, 42, 0.92)';
    ctx.strokeStyle = 'rgba(96, 165, 250, 0.8)';
    ctx.lineWidth = 1;
    drawRoundRectPath(gx, gy, boxW, boxH, 6);
    ctx.fill();
    ctx.stroke();
    ctx.fillStyle = '#f8fafc';
    ctx.textAlign = 'left';
    ctx.textBaseline = 'middle';
    ctx.fillText(geoHud.text, gx + padX, gy + boxH * 0.5 + 0.5);
    ctx.restore();
  }

  requestAnimationFrame(renderFrame);
}

// Toolbar Dragging (free positioning)
let hudDrag = null;
document.getElementById('hudGrip').addEventListener('pointerdown', e => {
  e.stopPropagation();
  const rect = hud.getBoundingClientRect();
  hudDrag = {
    pointerId: e.pointerId,
    offsetX: e.clientX - rect.left,
    offsetY: e.clientY - rect.top
  };
  hud.classList.remove('dock-top', 'dock-bottom');
  hud.classList.add('free-drag');
  hud.style.left = rect.left + 'px';
  hud.style.top = rect.top + 'px';
  hud.style.bottom = 'auto';
});
window.addEventListener('pointermove', e => {
  if (!hudDrag || hudDrag.pointerId !== e.pointerId) return;
  const maxX = Math.max(0, viewW - hud.offsetWidth);
  const maxY = Math.max(0, viewH - hud.offsetHeight);
  hud.style.left = clamp(e.clientX - hudDrag.offsetX, 0, maxX) + 'px';
  hud.style.top = clamp(e.clientY - hudDrag.offsetY, 0, maxY) + 'px';
});
window.addEventListener('pointerup', e => {
  if (hudDrag && hudDrag.pointerId === e.pointerId) hudDrag = null;
});

for (const el of [hud, hudHandle]) {
  el.addEventListener('pointerdown', e => e.stopPropagation());
}

document.getElementById('modeTest').addEventListener('click', () => setMode('test'));
document.getElementById('modeSelect').addEventListener('click', () => setMode('select'));
document.getElementById('modeRect').addEventListener('click', () => setMode('rect'));
document.getElementById('modeCircle').addEventListener('click', () => setMode('circle'));
document.getElementById('modeEdge').addEventListener('click', () => setMode('edge'));
polBlockBtn.addEventListener('click', () => setPolarity(false));
polAllowBtn.addEventListener('click', () => setPolarity(true));
delBtn.addEventListener('click', deleteSelectedZone);
undoBtn.addEventListener('click', undoLastEdit);
dockBtn.addEventListener('click', flipDock);
document.getElementById('hideBtn').addEventListener('click', () => toggleHudCollapsed(true));
document.getElementById('showHudBtn').addEventListener('click', () => toggleHudCollapsed(false));

densitySelect.addEventListener('change', () => {
  preset = densitySelect.value;
  rebuildTileGrid(false);
});

toggleOverlayBtn.addEventListener('click', () => {
  showOverlay = !showOverlay;
  toggleOverlayBtn.classList.toggle('active', showOverlay);
});

document.getElementById('resetBtn').addEventListener('click', () => {
  tileHits.fill(0);
  hitCount = 0;
  fadingTrails = [];
  for (const ptr of activePointers.values()) ptr.trail = [];
  updateHudReadout();
});

document.getElementById('fsBtn').addEventListener('click', () => {
  if (!document.fullscreenElement) document.documentElement.requestFullscreen().catch(() => {});
  else document.exitFullscreen().catch(() => {});
});

saveBtn.addEventListener('click', async () => {
  if (!isEditorDirty()) return;
  const payloadZones = zones.map(z => {
    const out = { type: z.type, allow: !!z.allow, desc: z.desc || '' };
    if (z.type === 'circle') {
      out.cx = z.cx; out.cy = z.cy; out.r = z.r;
    } else {
      out.x1 = Math.min(z.x1, z.x2);
      out.y1 = Math.min(z.y1, z.y2);
      out.x2 = Math.max(z.x1, z.x2);
      out.y2 = Math.max(z.y1, z.y2);
    }
    if (z.min_pressure !== undefined && z.min_pressure !== null) out.min_pressure = z.min_pressure;
    if (z.min_touch_major !== undefined && z.min_touch_major !== null) out.min_touch_major = z.min_touch_major;
    if (z.max_duration !== undefined && z.max_duration !== null) out.max_duration = z.max_duration;
    return out;
  });
  try {
    const res = await fetch('/api/zones', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ zones: payloadZones, replace: true })
    });
    const data = await res.json();
    if (res.ok && data.saved) {
      initZonesFromSaved(data.zones || payloadZones);
      showToast(data.message || 'Saved zones & hot-reloaded!');
    } else if (data.command) {
      showToast((data.error || 'Root required.') + ' Run: ' + data.command);
    } else {
      showToast(data.error || 'Could not save zones.');
    }
  } catch (err) {
    showToast('Error saving zones: ' + err);
  }
});

bypassBtn.addEventListener('click', async () => {
  try {
    const res = await fetch('/api/bypass', { method: 'POST' });
    const data = await res.json();
    if (res.ok && data.ok) {
      statusState.bypass_active = !!data.bypass_active;
      renderStatusPill();
      showToast(data.bypass_active ? 'Bypass ENABLED (all touches pass)' : 'Bypass DISABLED (filtering active)');
    } else {
      showToast(data.error || 'Could not toggle bypass.');
    }
  } catch (err) {
    showToast('Error toggling bypass: ' + err);
  }
});

function renderStatusPill() {
  const active = !!statusState.daemon_active;
  const byp = !!statusState.bypass_active;
  svcDot.className = 'dot' + (byp ? ' bypass' : (active ? ' on' : ''));
  const label = active ? 'SVC: ACTIVE' : 'SVC: INACTIVE';
  const bypTag = byp ? ' [BYPASS]' : '';
  svcText.textContent = `${label}${bypTag} | Blk: ${statusState.blocked || 0}`;
  const latStr = statusState.latency_ms != null ? ` | ${statusState.latency_ms}ms` : '';
  const hzStr = statusState.poll_hz != null ? ` | ${statusState.poll_hz}Hz` : '';
  svcPill.title = `Mode: ${statusState.mode || 'PASS-THROUGH'} | Passed: ${statusState.passed || 0}${latStr}${hzStr}`;
  bypassBtn.classList.toggle('bypass-on', byp);
  bypassBtn.textContent = byp ? 'Bypass: ON' : 'Bypass';
}

let statusPolling = false;
async function pollStatus() {
  if (statusPolling) return;
  statusPolling = true;
  try {
    const res = await fetch('/api/status');
    if (!res.ok) return;
    const data = await res.json();
    if (!data.ok) return;
    const newBlocked = Number(data.blocked || 0);
    if (prevBlockedCount !== null && newBlocked > prevBlockedCount) {
      const until = performance.now() + FLASH_TTL_MS;
      if (data.last_blocked_zone !== null && data.last_blocked_zone !== undefined && zones[data.last_blocked_zone]) {
        zoneFlashUntil.set(data.last_blocked_zone, until);
      } else {
        for (let i = 0; i < zones.length; i++) {
          if (!zones[i].allow) zoneFlashUntil.set(i, until);
        }
      }
    }
    prevBlockedCount = newBlocked;
    statusState = data;
    renderStatusPill();
  } catch (_) {
  } finally {
    statusPolling = false;
  }
}

window.addEventListener('keydown', e => {
  if (e.key === 'h' || e.key === 'H') {
    toggleHudCollapsed();
  } else if ((e.key === 'Delete' || e.key === 'Backspace') && selectedIndex >= 0) {
    e.preventDefault();
    deleteSelectedZone();
  } else if (e.key === 'Escape') {
    if (drawDrag || editDrag) {
      drawDrag = null; editDrag = null; geoHud = null;
    } else if (selectedIndex >= 0) {
      selectedIndex = -1;
      syncActionButtons();
    }
  } else if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === 'z') {
    e.preventDefault();
    undoLastEdit();
  }
});

window.addEventListener('resize', resizeCanvas);
document.addEventListener('fullscreenchange', resizeCanvas);

initZonesFromSaved(DATA.zones);
resizeCanvas();
renderStatusPill();
pollStatus();
setInterval(pollStatus, 1000);
requestAnimationFrame(renderFrame);
</script>
</body>
</html>"""


def build_grid_test_html(zones_pct, bounds, config_path):
    """Builds a self-contained HTML5 canvas touch-grid tester and interactive visual zone editor."""
    payload = json.dumps({
        "zones": zones_pct,
        "bounds": {"xmin": bounds[0], "xmax": bounds[1], "ymin": bounds[2], "ymax": bounds[3]},
        "configPath": config_path,
    }).replace("</", "<\\/")
    return _GRID_HTML_TEMPLATE.replace("__DATA_PAYLOAD__", payload)


def start_grid_server(config_path, extra_zones=None, device_arg=None, port=0, stats_path=DEFAULT_STATS_PATH):
    """Starts the grid-test HTTP server in a daemon thread and returns `(server, url, zone_count)`."""
    cfg = load_config(config_path)
    initial_zones = list(cfg["zones"]) if cfg else []
    if extra_zones:
        initial_zones.extend(extra_zones)
    bounds = get_device_bounds_safe(device_arg or (cfg.get("device") if cfg else None), cfg=cfg) or (0, 4095, 0, 4095)
    initial_zones_pct = zones_to_pct_payload(initial_zones, bounds)
    state_lock = threading.Lock()
    server_state = {"zones": list(initial_zones)}

    def _can_write_config():
        return (os.geteuid() == 0) or (
            os.path.abspath(config_path) != os.path.abspath(DEFAULT_CONFIG_PATH)
        )

    class GridHandler(BaseHTTPRequestHandler):
        def _send_json(self, status_code, obj):
            out = json.dumps(obj).encode("utf-8")
            self.send_response(status_code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(out)))
            self.end_headers()
            self.wfile.write(out)

        def do_GET(self):
            path = self.path.split("?", 1)[0]
            if path in ("/", "/index.html"):
                with state_lock:
                    cur_pct = zones_to_pct_payload(server_state["zones"], bounds)
                html_bytes = build_grid_test_html(cur_pct, bounds, config_path).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(html_bytes)))
                self.end_headers()
                self.wfile.write(html_bytes)
                return

            if path == "/api/status":
                svc = get_service_status()
                stats = read_daemon_stats(stats_path)
                cfg_now = load_config(config_path) or cfg
                strict_mode = bool(cfg_now.get("strict_deadzone", False)) if cfg_now else False
                svc_active = (svc.get("active") == "active")
                stats_dict = stats if isinstance(stats, dict) else {}
                daemon_active = svc_active or bool(stats_dict.get("active"))
                last_xy = stats_dict.get("last_blocked_xy")
                last_zone = stats_dict.get("last_blocked_zone")
                if last_zone is None and isinstance(last_xy, (list, tuple)) and len(last_xy) == 2:
                    with state_lock:
                        last_zone = _find_blocked_zone_index(server_state["zones"], last_xy[0], last_xy[1])
                self._send_json(200, {
                    "ok": True,
                    "service_active": svc_active,
                    "daemon_active": daemon_active,
                    "service_state": svc.get("active", "unknown"),
                    "status_label": "SVC: ACTIVE" if daemon_active else "SVC: INACTIVE",
                    "mode": "STRICT" if strict_mode else "PASS-THROUGH",
                    "strict_deadzone": strict_mode,
                    "bypass_active": bool(stats_dict.get("bypass_active", False)),
                    "blocked": int(stats_dict.get("blocked_count", 0) or 0),
                    "passed": int(stats_dict.get("passed_count", 0) or 0),
                    "latency_ms": stats_dict.get("latency_ms"),
                    "poll_hz": stats_dict.get("poll_hz"),
                    "last_blocked_xy": last_xy,
                    "last_blocked_zone": last_zone,
                    "can_write": _can_write_config(),
                    "can_signal": (os.geteuid() == 0),
                })
                return

            self.send_error(404)

        def do_POST(self):
            path = self.path.split("?", 1)[0]
            if path == "/api/bypass":
                stats = read_daemon_stats(stats_path)
                stats_dict = stats if isinstance(stats, dict) else {}
                prev_bypass = bool(stats_dict.get("bypass_active", False))
                if os.geteuid() != 0:
                    self._send_json(403, {
                        "ok": False,
                        "error": "Root privileges required to toggle bypass (run with sudo).",
                        "bypass_active": prev_bypass,
                    })
                    return
                svc = get_service_status()
                if svc.get("active") != "active" and not stats_dict.get("active"):
                    self._send_json(409, {
                        "ok": False,
                        "error": "Service touchscreen-deadzone.service is not active.",
                        "service_active": False,
                        "bypass_active": prev_bypass,
                    })
                    return
                ok, msg = signal_service("USR1")
                if not ok:
                    code = 403 if ("root" in msg.lower() or "permission" in msg.lower()) else 409
                    self._send_json(code, {
                        "ok": False,
                        "error": msg,
                        "bypass_active": prev_bypass,
                    })
                    return
                time.sleep(0.03)
                after = read_daemon_stats(stats_path)
                if isinstance(after, dict) and "bypass_active" in after and bool(after["bypass_active"]) != prev_bypass:
                    new_bypass = bool(after["bypass_active"])
                else:
                    new_bypass = not prev_bypass
                self._send_json(200, {
                    "ok": True,
                    "message": msg,
                    "bypass_active": new_bypass,
                })
                return

            if path != "/api/zones":
                self.send_error(404)
                return

            length = int(self.headers.get("Content-Length", "0"))
            body = self.rfile.read(length)
            try:
                data = json.loads(body.decode("utf-8"))
                items = data.get("zones", [])
                if not isinstance(items, list):
                    raise ValueError("'zones' must be a list.")
                replace = bool(data.get("replace", True))
                new_zones = pct_payload_to_zones(items, bounds)
                cmd = _build_cli_save_command(items, replace=replace)

                if not _can_write_config():
                    self._send_json(403, {
                        "ok": False,
                        "saved": False,
                        "error": f"Permission denied writing {config_path}. Run with sudo.",
                        "command": cmd,
                    })
                    return

                dev_name = device_arg or (cfg.get("device") if cfg else None)
                total, added, _skipped = save_zones_to_config(
                    config_path, new_zones, dev_name, replace=replace, bounds=bounds
                )
                reloaded_cfg = load_config(config_path)
                updated_zones = list(reloaded_cfg["zones"]) if reloaded_cfg else list(new_zones)
                with state_lock:
                    server_state["zones"] = updated_zones
                reloaded = should_restart_service(config_path)
                msg = (
                    f"Saved {total} zone(s) & hot-reloaded!"
                    if reloaded
                    else f"Saved {total} zone(s) to {config_path}!"
                )
                self._send_json(200, {
                    "ok": True,
                    "saved": True,
                    "reloaded": reloaded,
                    "total": total,
                    "added": added,
                    "zones": zones_to_pct_payload(updated_zones, bounds),
                    "message": msg,
                })
            except PermissionError as e:
                self._send_json(403, {
                    "ok": False,
                    "saved": False,
                    "error": f"Permission denied: {e}",
                })
            except Exception as e:
                self._send_json(400, {"ok": False, "error": str(e)})

        def log_message(self, fmt, *args):
            pass

    server = ThreadingHTTPServer((GRID_BIND_HOST, port), GridHandler)
    actual_port = server.server_address[1]
    url = f"http://{GRID_BIND_HOST}:{actual_port}/"
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, url, len(initial_zones_pct)


def run_grid_test(config_path, extra_zones=None, device_arg=None, port=0):
    """Starts a local HTTP server hosting an interactive full-screen touch grid & deadzone overlay."""
    server, url, zone_count = start_grid_server(config_path, extra_zones=extra_zones, device_arg=device_arg, port=port)
    cfg = load_config(config_path)

    print("=" * 70)
    print(STYLE.bold(" FULL-SCREEN TOUCH GRID TESTER"))
    print("=" * 70)
    print(f" URL:             {STYLE.accent(url)}")
    print(f" Loaded Zones:    {zone_count} (from {config_path if cfg else 'CLI'})")
    print(" Instructions:    Open the URL in your browser and click 'Fullscreen' (F11).")
    print("                  Swipe across the grid to test touches & verify deadzone overlay.")
    print(" Press Ctrl+C to stop the server.")
    print("=" * 70)

    if os.geteuid() != 0 and (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")):
        try:
            webbrowser.open(url)
        except Exception:
            pass

    try:
        threading.Event().wait()
    except KeyboardInterrupt:
        print("\n[*] Stopped grid test server.")
    finally:
        server.shutdown()
        server.server_close()
