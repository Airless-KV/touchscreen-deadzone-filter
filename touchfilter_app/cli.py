"""CLI argument parser, headless commands, and uinput daemon runner for `tdf`."""

import argparse
import atexit
import errno
import math
import os
import select
import shutil
import signal
import sys
import time
from collections import deque

from evdev import UInput, ecodes

from touchfilter_app.core import (
    DEFAULT_CONFIG_PATH,
    DEFAULT_STATS_PATH,
    DaemonTelemetryTracker,
    Deadzone,
    DeadzoneCircle,
    DebouncedConfigReloader,
    KillSwitchWatcher,
    SERVICE_PATH,
    STYLE,
    TouchFilterMT,
    TouchFilterST,
    build_deadzones,
    classify_cluster_behavior,
    classify_spot_behavior,
    cluster_hits,
    find_filtered_virtual_device,
    find_keyboard_devices,
    find_target_device,
    format_zone,
    format_zone_real_size,
    get_axis_ranges,
    get_device_bounds_safe,
    get_device_capabilities_summary,
    grab_device_safely,
    heal_stale_device_config,
    is_stale_device_config,
    list_devices,
    list_profiles,
    load_config,
    parse_index_selection,
    print_device_list,
    read_daemon_stats,
    save_config,
    save_profile,
    to_pct,
    vis_fit,
    vis_len,
    write_daemon_stats,
)
from touchfilter_app.grid import print_terminal_grid, render_terminal_grid, run_grid_test
from touchfilter_app.service import (
    ProcResourceSampler,
    ensure_service_uses_config,
    format_daemon_telemetry,
    format_display_specs,
    generate_systemd_service,
    get_service_status,
    install_service,
    load_profile_into_config,
    load_zones_and_source,
    probe_drm_display,
    reload_or_restart_service,
    run_cmd,
    save_zones_to_config,
    should_restart_service,
    signal_service,
    uninstall_service,
)
from touchfilter_app.tui import run_tui


def _draw_cli_box(title, body_lines, width, height, footer=None):
    """Draws a Unicode box panel (`width` x `height`) with truncated/padded rows."""
    width = max(10, width)
    height = max(3, height)
    inner_w = width - 2

    title_str = f" {title} " if title else ""
    if vis_len(title_str) > inner_w - 2:
        title_str = vis_fit(title_str, max(0, inner_w - 2)).rstrip()
    top_fill = max(0, inner_w - vis_len(title_str) - 1)
    top_border = "┌─" + STYLE.bold(title_str) + ("─" * top_fill) + "┐"

    inner_rows = height - 2
    rows = [top_border]
    for i in range(inner_rows):
        line = body_lines[i] if i < len(body_lines) else ""
        rows.append("│" + vis_fit(line, inner_w) + "│")

    if footer:
        f_str = f" {footer} "
        if vis_len(f_str) > inner_w - 2:
            f_str = vis_fit(f_str, max(0, inner_w - 2)).rstrip()
        bot_fill = max(0, inner_w - vis_len(f_str) - 1)
        bot_border = "└" + ("─" * bot_fill) + STYLE.dim(f_str) + "─┘"
    else:
        bot_border = "└" + ("─" * inner_w) + "┘"
    rows.append(bot_border)
    return rows


def _join_horizontal(left_rows, right_rows, gap=1):
    """Combines two equal-height string lists side-by-side."""
    spacer = " " * gap
    n = max(len(left_rows), len(right_rows))
    left_w = vis_len(left_rows[0]) if left_rows else 0
    right_w = vis_len(right_rows[0]) if right_rows else 0
    joined = []
    for i in range(n):
        l = left_rows[i] if i < len(left_rows) else (" " * left_w)
        r = right_rows[i] if i < len(right_rows) else (" " * right_w)
        joined.append(l + spacer + r)
    return joined


def _render_detect_dashboard(device, using_virtual, xmin, xmax, ymin, ymax,
                             spot_stats, recent_events, total_hits, elapsed,
                             duration, min_hits, term_size=None):
    """Renders the 3-section full-terminal --detect dashboard."""
    term_cols, term_rows = term_size or shutil.get_terminal_size((120, 40))
    w = max(72, term_cols)
    h = max(22, term_rows - 1)

    rate = total_hits / max(0.1, elapsed)
    mins, secs = divmod(int(elapsed), 60)
    elapsed_str = f"{mins:02d}:{secs:02d}"
    if duration:
        rem = max(0, int(math.ceil(duration - elapsed)))
        elapsed_str += f" / {duration:g}s (left: {rem}s)"

    coord_counts = {k: v['hits'] for k, v in spot_stats.items()}
    hot_spots = sum(1 for st in spot_stats.values() if st['hits'] >= min_hits)
    mode_str = STYLE.ok("FILTERED VIRTUAL (new ghosts)") if using_virtual else STYLE.accent("RAW PHYSICAL")

    stats_body = [
        f" Device:   {device.name} ({device.path})",
        f" Mode:     {mode_str}",
        f" Elapsed:  {elapsed_str}  |  Rate: {rate:.1f}/s",
        f" Hits:     {STYLE.bold(str(total_hits))}  |  Spots: {len(spot_stats)} ({hot_spots} >= min)",
        f" Min Hits: {min_hits}  |  Bounds: [{xmin}..{xmax}] x [{ymin}..{ymax}]",
    ]

    bot_h = max(5, min(8, h // 5))
    if w >= 98:
        left_w = max(44, min(62, int(w * 0.42)))
        right_w = w - left_w - 1
        top_h = max(10, min(16, int(h * 0.36)))
        grid_rows = max(5, top_h - 4)
        grid_cols = max(10, min(36, (right_w - 8) // 3))
        grid_lines = render_terminal_grid(
            xmin, xmax, ymin, ymax, coord_counts=coord_counts,
            min_hits=min_hits, cols=grid_cols, rows=grid_rows
        )
        left_box = _draw_cli_box("1. GENERAL STATS", stats_body, left_w, top_h)
        right_box = _draw_cli_box("LIVE SCREEN HEATMAP", grid_lines, right_w, top_h)
        top_section = _join_horizontal(left_box, right_box, gap=1)
    else:
        grid_lines = render_terminal_grid(
            xmin, xmax, ymin, ymax, coord_counts=coord_counts,
            min_hits=min_hits, cols=max(10, min(20, (w - 8) // 3)), rows=6
        )
        top_body = stats_body + [""] + grid_lines
        top_h = min(len(top_body) + 2, max(12, h - bot_h - 6))
        top_section = _draw_cli_box("1. GENERAL STATS & HEATMAP", top_body, w, top_h)

    mid_h = max(5, h - len(top_section) - bot_h)
    sorted_spots = sorted(spot_stats.items(), key=lambda kv: (kv[1]['hits'], kv[1]['last_ts']), reverse=True)
    spot_body = []
    if not sorted_spots:
        spot_body.append(STYLE.dim(" (waiting for touch events — leave screen untouched...)"))
    else:
        wide_table = w >= 105
        if wide_table:
            spot_body.append(STYLE.dim("  #   Raw (X, Y)       Screen %         Hits   Share   Activity Bar            Last Seen  Status"))
        else:
            spot_body.append(STYLE.dim("  #   Raw (X, Y)       Screen %         Hits   Share   Last"))

        avail_rows = max(1, (mid_h - 2) - 1)
        overflow = len(sorted_spots) > avail_rows
        show_count = max(1, avail_rows - 1) if overflow else len(sorted_spots)
        for idx, ((bx, by), st) in enumerate(sorted_spots[:show_count], start=1):
            rx, ry = st['last_raw']
            px, py = to_pct(rx, xmin, xmax), to_pct(ry, ymin, ymax)
            share = (st['hits'] / max(1, total_hits)) * 100.0
            last_str = time.strftime("%H:%M:%S", time.localtime(st['last_ts']))
            hit_str = f"{st['hits']:4d}"
            if st['hits'] >= min_hits:
                hit_str = STYLE.err(hit_str)

            if wide_table:
                bar_w = 18
                filled = max(1 if st['hits'] > 0 else 0, int(round((share / 100.0) * bar_w)))
                bar_txt = ("█" * filled) + ("░" * (bar_w - filled))
                bar_col = STYLE.err(bar_txt) if st['hits'] >= min_hits else STYLE.cyan(bar_txt)
                behav = classify_spot_behavior(st)
                if behav == "GHOST" and st['hits'] >= min_hits:
                    status = STYLE.err("HOT GHOST")
                elif behav == "GHOST":
                    status = STYLE.warn("GHOST")
                elif behav == "SWIPE":
                    status = STYLE.dim("SWIPE")
                else:
                    status = STYLE.dim(f"< {min_hits}")
                spot_body.append(
                    f"  {idx:<2d}  ({rx:5d}, {ry:5d})   [{px:5.1f}%, {py:5.1f}%]   {hit_str}  {share:5.1f}%  [{bar_col}]  {last_str}   {status}"
                )
            else:
                spot_body.append(
                    f"  {idx:<2d}  ({rx:5d}, {ry:5d})   [{px:5.1f}%, {py:5.1f}%]   {hit_str}  {share:5.1f}%  {last_str}"
                )
        if overflow:
            spot_body.append(STYLE.dim(f"  ... +{len(sorted_spots) - show_count} more spot(s) (all shown in summary)"))

    mid_box = _draw_cli_box(f"2. ALL HIT SPOTS & STATS ({len(spot_stats)})", spot_body, w, mid_h)

    live_avail = max(1, bot_h - 2)
    if not recent_events:
        live_body = [STYLE.dim(" (no live events yet — leave screen untouched)")]
    else:
        live_body = [f" {ev}" for ev in list(recent_events)[-live_avail:]]
    bot_box = _draw_cli_box("3. LIVE EVENTS", live_body, w, bot_h, footer="Ctrl+C: Stop & Review/Save Zones")

    return "\n".join(top_section + mid_box + bot_box)


def _zones_from_clusters(clusters, xmin, xmax, ymin, ymax, spot_stats=None):
    zones = []
    for idx, c in enumerate(clusters, start=1):
        pct_x = to_pct(c['cx'], xmin, xmax)
        pct_y = to_pct(c['cy'], ymin, ymax)
        behav_tag = ""
        if spot_stats is not None:
            behav = classify_cluster_behavior(c, spot_stats)
            behav_tag = f" [{behav}]"
        print(f"   Zone {idx:2d}: Center=({c['cx']:4d}, {c['cy']:4d}) [{pct_x:5.1f}%, {pct_y:5.1f}%], Radius={c['radius']:3d} ({c['hits']} hits){behav_tag}")
        zones.append(DeadzoneCircle(c['cx'], c['cy'], c['radius'], desc=f"detected-{pct_x}%,{pct_y}%"))
    return zones


def _prompt_detector_zone_selection(coord_counts, clusters, xmin, xmax, ymin, ymax,
                                    min_hits, config_path, phys_device_name, spot_stats=None):
    new_zones = _zones_from_clusters(clusters, xmin, xmax, ymin, ymax, spot_stats=spot_stats)
    flags = " ".join(f"--point-radius {int(z.cx)} {int(z.cy)} {int(z.radius)}" for z in new_zones)
    print(f"\n Manual command:")
    print(f"   sudo tdf {flags}")

    if os.geteuid() != 0:
        print(STYLE.dim("\n(Run with sudo to save these zones directly to config and restart the service.)"))
        return

    has_service = os.path.exists(SERVICE_PATH)
    while True:
        print()
        print(f" Save options ({len(new_zones)} zone(s) ready, config: {config_path}):")
        print("   [a] Add ALL detected zones")
        print("   [s] Select specific zones (e.g. 1,3-5)")
        print("   [m] Filter by higher --min-hits threshold")
        print("   [n] Cancel (do not save)")
        try:
            choice = input(" Choose [a/s/m/n]: ").strip().lower()
        except EOFError:
            return

        if choice in ("n", "no", "q", ""):
            print(" Cancelled without saving.")
            return

        selected_zones = None
        if choice in ("a", "all", "y", "yes"):
            selected_zones = new_zones
        elif choice in ("s", "select"):
            try:
                spec = input(f" Enter zone numbers/ranges (1..{len(new_zones)}, e.g. 1,3-5): ").strip()
                idxs = parse_index_selection(spec, len(new_zones), one_based=True)
                selected_zones = [new_zones[i] for i in idxs]
            except EOFError:
                return
            except ValueError as e:
                print(STYLE.warn(f" Invalid selection: {e}"))
                continue
        elif choice in ("m", "min", "min-hits"):
            try:
                new_min = int(input(f" Enter new min-hits threshold (current: {min_hits}): ").strip())
                if new_min < 1:
                    raise ValueError("must be >= 1")
            except EOFError:
                return
            except ValueError:
                print(STYLE.warn(" Please enter a positive integer >= 1."))
                continue
            min_hits = new_min
            clusters = cluster_hits(coord_counts, merge_dist=60, min_hits=min_hits)
            print(f"\n Re-filtered with min-hits >= {min_hits}: {len(clusters)} zone(s)")
            if not clusters:
                print(STYLE.warn(" No zones match that threshold. Try a lower value or cancel."))
                continue
            new_zones = _zones_from_clusters(clusters, xmin, xmax, ymin, ymax)
            continue
        else:
            print(STYLE.warn(" Unknown option. Enter a, s, m, or n."))
            continue

        total, added, skipped = save_zones_to_config(
            config_path, selected_zones, phys_device_name, bounds=(xmin, xmax, ymin, ymax)
        )
        msg = f"[✓] Added {added} zone(s) ({total} total in {config_path})"
        if skipped:
            msg += f", skipped {skipped} duplicate(s)"
        if has_service:
            msg += " and restarted service!"
        print(STYLE.ok(msg))
        return


def run_detector(device, config_path=DEFAULT_CONFIG_PATH, explicit_device=False,
                 min_hits=2, delay=3, duration=None):
    """CLI standalone full-screen ghost touch detector."""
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

    if delay and delay > 0:
        print(STYLE.warn(f"\n[!] Hands off the touchscreen! Starting capture on {device.name} ({device.path})..."))
        try:
            for rem in range(int(delay), 0, -1):
                print(f"\r    Starting in {rem}s (Ctrl+C to abort)... ", end="", flush=True)
                time.sleep(1)
            print("\r    Capturing now!                              ")
        except KeyboardInterrupt:
            print("\n[*] Detection cancelled before capture started.")
            return

    svc = get_service_status()
    try:
        grab_device_safely(device, context="detect", is_service_active=(svc["active"] == "active"))
    except RuntimeError as e:
        print(STYLE.err(f"Error: {e}"), file=sys.stderr)
        sys.exit(1)

    spot_stats = {}
    last_slot_pos = {}
    recent_coords = deque(maxlen=50)
    recent_events = deque(maxlen=10)
    total_hits = 0

    cur_slot = 0
    slot_x, slot_y, dirty_slots = {}, {}, set()
    st_x, st_y = None, None
    start_ts = time.time()
    last_render = 0.0
    is_tty = sys.stdout.isatty()

    if is_tty:
        sys.stdout.write("\x1b[?1049h\x1b[?25l\x1b[2J")
        sys.stdout.flush()
    else:
        print(f"Capturing on {device.name} ({device.path}), min_hits={min_hits}...")

    try:
        while True:
            now = time.time()
            elapsed = now - start_ts
            if duration is not None and elapsed >= duration:
                break

            timeout = 0.25 if duration is None else min(0.25, max(0.01, duration - elapsed))
            rlist, _, _ = select.select([device.fd], [], [], timeout)
            if rlist:
                try:
                    for event in device.read():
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
                                        reported.append((s_id, sx, sy))
                                dirty_slots.clear()
                            elif st_x is not None and st_y is not None:
                                reported.append((0, st_x, st_y))

                            ev_ts = time.time()
                            time_str = time.strftime("%H:%M:%S", time.localtime(ev_ts))
                            for s_id, cur_x, cur_y in reported:
                                bx, by = (cur_x // 5) * 5, (cur_y // 5) * 5
                                if (bx, by) not in spot_stats:
                                    spot_stats[(bx, by)] = {
                                        'hits': 0, 'first_ts': ev_ts, 'last_ts': ev_ts,
                                        'last_raw': (cur_x, cur_y),
                                        'stationary_hits': 0, 'moving_hits': 0,
                                    }
                                st = spot_stats[(bx, by)]
                                st['hits'] += 1
                                st['last_ts'] = ev_ts
                                st['last_raw'] = (cur_x, cur_y)
                                prev = last_slot_pos.get(s_id)
                                if prev is not None and (ev_ts - prev[2]) <= 0.35:
                                    if math.hypot(cur_x - prev[0], cur_y - prev[1]) <= 15:
                                        st['stationary_hits'] += 1
                                    else:
                                        st['moving_hits'] += 1
                                else:
                                    st['stationary_hits'] += 1
                                last_slot_pos[s_id] = (cur_x, cur_y, ev_ts)
                                recent_coords.append((cur_x, cur_y))
                                total_hits += 1
                                px, py = to_pct(cur_x, xmin, xmax), to_pct(cur_y, ymin, ymax)
                                ev_line = f"[{time_str}] Slot {s_id} -> ({cur_x:5d}, {cur_y:5d}) [{px:5.1f}%, {py:5.1f}%] (spot hits: {st['hits']})"
                                recent_events.append(ev_line)
                                if not is_tty:
                                    print(ev_line, flush=True)
                except BlockingIOError:
                    pass

            now = time.time()
            if is_tty and (last_render == 0.0 or now - last_render >= 0.25):
                frame = _render_detect_dashboard(
                    device, using_virtual, xmin, xmax, ymin, ymax,
                    spot_stats, recent_events, total_hits, now - start_ts,
                    duration, min_hits
                )
                sys.stdout.write("\x1b[H" + frame)
                sys.stdout.flush()
                last_render = now
    except KeyboardInterrupt:
        pass
    finally:
        if is_tty:
            sys.stdout.write("\x1b[?25h\x1b[?1049l")
            sys.stdout.flush()
        try:
            device.ungrab()
        except Exception:
            pass

    elapsed_final = time.time() - start_ts
    coord_counts = {k: v['hits'] for k, v in spot_stats.items()}

    print("\n" + "=" * 70)
    print(STYLE.bold(" DETECTION SUMMARY"))
    print("=" * 70)
    print(f" Total touch hits captured: {total_hits} in {elapsed_final:.1f}s ({len(spot_stats)} unique spots, min-hits={min_hits})")

    if spot_stats:
        print("\n Screen Hit Heatmap:")
        print_terminal_grid(xmin, xmax, ymin, ymax, coord_counts=coord_counts, min_hits=min_hits, cols=14, rows=8)
        print("\n All Captured Hit Spots:")
        print("   #   Raw (X, Y)       Screen %         Hits   Share   Type     Status")
        for idx, ((bx, by), st) in enumerate(sorted(spot_stats.items(), key=lambda kv: kv[1]['hits'], reverse=True), start=1):
            rx, ry = st['last_raw']
            px, py = to_pct(rx, xmin, xmax), to_pct(ry, ymin, ymax)
            share = (st['hits'] / max(1, total_hits)) * 100.0
            behav = classify_spot_behavior(st)
            behav_str = STYLE.err("GHOST") if behav == "GHOST" else (STYLE.warn("SWIPE") if behav == "SWIPE" else STYLE.dim("STRAY"))
            status = STYLE.err(">= min-hits") if st['hits'] >= min_hits else STYLE.dim(f"< {min_hits} (ignored)")
            print(f"   {idx:<2d}  ({rx:5d}, {ry:5d})   [{px:5.1f}%, {py:5.1f}%]   {st['hits']:4d}  {share:5.1f}%   {behav_str:<7s}  {status}")

    clusters = cluster_hits(coord_counts, merge_dist=60, min_hits=min_hits)
    print()
    if clusters:
        print(STYLE.warn(f" [!] Detected {len(clusters)} Ghost Touch Zone(s) (min-hits >= {min_hits}):\n"))
        _prompt_detector_zone_selection(coord_counts, clusters, xmin, xmax, ymin, ymax, min_hits, config_path, phys_device_name, spot_stats=spot_stats)
    else:
        print(f" No concentrated ghost touch cluster detected (need >= {min_hits} hits).")
        if recent_coords:
            print(f" Last observed touch points: {list(recent_coords)[-5:]}")
    print("=" * 70)


def run_calibrate(device, config_path=DEFAULT_CONFIG_PATH):
    """Interactive 2-tap calibration wizard (CLI mode)."""
    caps = device.capabilities()
    abs_codes = [c[0] if isinstance(c, tuple) else c for c in caps.get(ecodes.EV_ABS, [])]
    is_mt = ecodes.ABS_MT_POSITION_X in abs_codes
    xmin, xmax, ymin, ymax = get_axis_ranges(device, is_mt)

    print("\n" + "=" * 70)
    print(STYLE.bold(" MANUAL DEADZONE CALIBRATION WIZARD"))
    print(f" Device: {device.name} ({device.path})")
    print("=" * 70)

    svc = get_service_status()
    try:
        grab_device_safely(device, context="calibrate", is_service_active=(svc["active"] == "active"))
    except RuntimeError as e:
        print(STYLE.err(f"Error: {e}"), file=sys.stderr)
        sys.exit(1)

    points = []
    prompts = [
        "STEP 1: Tap the TOP-LEFT corner of the damaged area (then lift finger)...",
        "STEP 2: Tap the BOTTOM-RIGHT corner of the damaged area (then lift finger)..."
    ]

    try:
        for step_num, prompt in enumerate(prompts, start=1):
            print(f"\n[+] {prompt}")
            cur_x = cur_y = last_valid_x = last_valid_y = None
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
                        last_valid_x, last_valid_y = cur_x, cur_y
                        print(f"\r  Holding at: ({cur_x}, {cur_y}) -> ({to_pct(cur_x, xmin, xmax)}%, {to_pct(cur_y, ymin, ymax)}%)  ", end="", flush=True)
            pt_x, pt_y = points[-1]
            print(f"\n  [✓] Recorded Point {step_num}: ({pt_x}, {pt_y}) -> ({to_pct(pt_x, xmin, xmax)}%, {to_pct(pt_y, ymin, ymax)}%)")
            time.sleep(0.5)
    except KeyboardInterrupt:
        print("\n[*] Calibration cancelled.")
        return
    finally:
        try:
            device.ungrab()
        except Exception:
            pass

    p1, p2 = points[0], points[1]
    rx1, rx2 = min(p1[0], p2[0]), max(p1[0], p2[0])
    ry1, ry2 = min(p1[1], p2[1]), max(p1[1], p2[1])
    pad_x, pad_y = int((xmax - xmin) * 0.02), int((ymax - ymin) * 0.02)
    fx1, fx2 = max(xmin, rx1 - pad_x), min(xmax, rx2 + pad_x)
    fy1, fy2 = max(ymin, ry1 - pad_y), min(ymax, ry2 + pad_y)
    px1, px2 = max(0.0, to_pct(fx1, xmin, xmax)), min(100.0, to_pct(fx2, xmin, xmax))
    py1, py2 = max(0.0, to_pct(fy1, ymin, ymax)), min(100.0, to_pct(fy2, ymin, ymax))
    cal_zone = Deadzone(fx1, fy1, fx2, fy2, desc=f"calibrated-{px1}%..{px2}%x{py1}%..{py2}%")

    print("\n" + "=" * 70)
    print(STYLE.ok(" CALIBRATION COMPLETE!"))
    print(f" Deadzone: {format_zone(cal_zone, bounds=(xmin, xmax, ymin, ymax))}\n")
    print_terminal_grid(xmin, xmax, ymin, ymax, zones=[cal_zone], cols=14, rows=7)
    if os.geteuid() == 0:
        has_service = os.path.exists(SERVICE_PATH)
        try:
            ans = input("\nSave this deadzone to config? [Y/n]: ").strip().lower()
        except EOFError:
            ans = "n"
        if ans in ("", "y", "yes"):
            total, _, _ = save_zones_to_config(config_path, [cal_zone], device.name, bounds=(xmin, xmax, ymin, ymax))
            print(STYLE.ok(f"[✓] Saved {total} total zone(s) to {config_path}" + (" and restarted service!" if has_service else "")))
    print("=" * 70)


def print_status(config_path, device_arg=None, stats_path=DEFAULT_STATS_PATH):
    """Prints diagnostics for hardware devices, virtual filter device, systemd service, and saved config."""
    print("=" * 70)
    print(STYLE.bold(" TOUCHSCREEN DEADZONE FILTER — STATUS"))
    print("=" * 70)

    try:
        from touchfilter_app.core import list_devices
        touchscreens, _ = list_devices()
    except Exception as e:
        touchscreens = []
        print(STYLE.warn(f"  Could not scan /dev/input devices ({e}). Try running with sudo."))

    if touchscreens:
        print(STYLE.bold(f" Physical Touchscreens ({len(touchscreens)}):"))
        for item in touchscreens:
            dev = item['device']
            mt_label = "Multi-Touch (MT-B)" if item['is_mt'] else "Single-Touch"
            xmin, xmax, ymin, ymax = get_axis_ranges(dev, item['is_mt'])
            print(f"   • {dev.path}: {dev.name} [{mt_label}]  X=[{xmin}..{xmax}], Y=[{ymin}..{ymax}]")
    else:
        hint = " (run with sudo to inspect /dev/input devices)" if os.geteuid() != 0 else ""
        print(f" Physical Touchscreens: (none accessible or none detected){hint}")

    digitizer_mm = None
    if touchscreens:
        try:
            digitizer_mm = get_device_capabilities_summary(touchscreens[0]['device']).get("phys_mm")
        except Exception:
            pass
    disp = probe_drm_display(digitizer_mm=digitizer_mm)
    if disp is not None:
        print(f" Display Specs:         {format_display_specs(disp)}")

    vdev = find_filtered_virtual_device()
    if vdev is not None:
        print(f" Virtual Filtered Dev:  {STYLE.ok('ACTIVE')} -> {vdev.path} ({vdev.name})")
    else:
        print(f" Virtual Filtered Dev:  {STYLE.dim('not active')}")

    svc = get_service_status()
    if not svc["installed"]:
        svc_str = STYLE.dim("not installed")
    elif svc["active"] == "active":
        svc_str = STYLE.ok(f"active ({svc['enabled']})")
    else:
        svc_str = STYLE.warn(f"{svc['active']} ({svc['enabled']})")
    print(f" Systemd Service:       {svc_str}")

    cfg = load_config(config_path)
    if cfg is not None:
        mode = "strict (no pass-through)" if cfg.get("strict_deadzone") else "pass-through (default)"
        print(f" Config File:           {config_path} ({len(cfg['zones'])} zone(s), {mode})")
        if cfg.get("device"):
            print(f" Configured Device:     {cfg['device']}")
        is_stale, old_dev, suggested_name = is_stale_device_config(config_path)
        if is_stale:
            print(STYLE.warn(f" Config Device Notice:  {old_dev} looks stale -> recommended '{suggested_name}' (auto-heals on root run)"))
    else:
        print(f" Config File:           {STYLE.dim(f'{config_path} (not created yet)')}")

    stats = read_daemon_stats(stats_path)
    if stats is not None:
        blk = int(stats.get("blocked_count", 0) or 0)
        pas = int(stats.get("passed_count", 0) or 0)
        byp = bool(stats.get("bypass_active", False))
        byp_txt = STYLE.warn(" [BYPASSED!]") if byp else ""
        last_xy = stats.get("last_blocked_xy")
        last_ts = stats.get("last_blocked_at")
        extra = ""
        if last_xy and last_ts:
            t_str = time.strftime("%H:%M:%S", time.localtime(float(last_ts)))
            extra = f" | last block ({last_xy[0]}, {last_xy[1]}) at {t_str}"
        proc_sample = None
        pid = svc.get("pid") or (stats.get("pid") if stats.get("active") else None)
        if pid:
            proc_sample = ProcResourceSampler().sample(pid)
        perf_str = format_daemon_telemetry(stats, proc_sample)
        perf_extra = f" | {perf_str}" if perf_str and stats.get("active") else ""
        print(f" Live Telemetry:        blocked={blk}, passed={pas}{byp_txt}{extra}{perf_extra}")

    bounds = get_device_bounds_safe(device_arg or (cfg.get("device") if cfg else None), cfg=cfg)
    if cfg and cfg["zones"]:
        b = bounds or (0, 4095, 0, 4095)
        print("\n Saved Deadzone Map:")
        print_terminal_grid(b[0], b[1], b[2], b[3], zones=cfg["zones"], cols=14, rows=7)
    print("=" * 70)


def print_zones_summary(config_path, device_arg=None):
    """Prints all saved deadzones with screen percentage hints and a 2D map."""
    cfg, src = load_zones_and_source(config_path)
    zones = cfg["zones"]
    bounds = get_device_bounds_safe(device_arg or cfg.get("device"), cfg=cfg)
    mode = "strict (no pass-through)" if cfg.get("strict_deadzone") else "pass-through"
    digitizer_mm = None
    try:
        ts_devs, _ = list_devices()
        if ts_devs:
            digitizer_mm = get_device_capabilities_summary(ts_devs[0]['device']).get("phys_mm")
    except Exception:
        pass
    disp = probe_drm_display(digitizer_mm=digitizer_mm)

    print("=" * 70)
    print(STYLE.bold(f" Saved Deadzones ({src}): {len(zones)} [{mode}]"))
    if disp is not None:
        print(f" Display: {format_display_specs(disp)}")
    print("=" * 70)
    if not zones:
        print("  (No deadzones saved yet.)")
    else:
        for idx, z in enumerate(zones):
            real_sz = format_zone_real_size(z, bounds, display_info=disp, digitizer_mm=digitizer_mm)
            sz_txt = f" ({real_sz})" if real_sz else ""
            print(f"  [{idx:2d}] {format_zone(z, bounds=bounds)}{sz_txt}")
        b = bounds or (0, 4095, 0, 4095)
        print("\n Visual Screen Map:")
        print_terminal_grid(b[0], b[1], b[2], b[3], zones=zones, cols=14, rows=7)
    print("=" * 70)


def handle_remove_zones(config_path, spec):
    """Removes one or more saved deadzones (e.g. '0' or '1,3-5') and restarts service."""
    if os.geteuid() != 0 and config_path == DEFAULT_CONFIG_PATH:
        print(STYLE.err("Error: Modifying config/service requires root (use sudo)."), file=sys.stderr)
        sys.exit(1)

    cfg, _ = load_zones_and_source(config_path)
    zones = list(cfg["zones"])
    if not zones:
        print(STYLE.warn("No saved zones to remove."))
        return

    try:
        indices = parse_index_selection(spec, len(zones), one_based=False)
    except ValueError as e:
        print(STYLE.err(f"Error: {e} Use --zones to view valid indices (0..{len(zones) - 1})."), file=sys.stderr)
        sys.exit(1)

    for idx in sorted(indices, reverse=True):
        removed = zones.pop(idx)
        print(STYLE.ok(f"[✓] Removed zone [{idx}]: {removed}"))

    save_config(config_path, cfg.get("device"), zones, cfg.get("strict_deadzone", False), bounds=cfg.get("bounds"))
    if should_restart_service(config_path):
        action = reload_or_restart_service(config_path)
        print(STYLE.ok(f"[✓] Service {action}."))


def handle_clear_zones(config_path, assume_yes=False):
    """Clears all saved deadzones (with TTY confirmation unless --yes)."""
    if os.geteuid() != 0 and config_path == DEFAULT_CONFIG_PATH:
        print(STYLE.err("Error: Modifying config/service requires root (use sudo)."), file=sys.stderr)
        sys.exit(1)

    cfg = load_config(config_path)
    zone_count = len(cfg["zones"]) if cfg else 0
    if zone_count > 0 and not assume_yes and sys.stdin.isatty():
        try:
            ans = input(f"Clear all {zone_count} saved zone(s) in {config_path}? [y/N]: ").strip().lower()
        except EOFError:
            ans = "n"
        if ans not in ("y", "yes"):
            print("Cancelled.")
            return

    dev_name = cfg.get("device") if cfg else None
    strict = cfg.get("strict_deadzone", False) if cfg else False
    bounds = cfg.get("bounds") if cfg else None
    save_config(config_path, dev_name, [], strict, bounds=bounds)
    print(STYLE.ok(f"[✓] Cleared all zones in {config_path}"))
    if should_restart_service(config_path):
        action = reload_or_restart_service(config_path)
        print(STYLE.ok(f"[✓] Service {action}."))


def build_parser():
    """Builds the grouped CLI argument parser."""
    parser = argparse.ArgumentParser(
        prog="tdf",
        description="Touchscreen Deadzone Filter (`tdf`): Full-screen TUI & Linux evdev ghost-touch filter.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  1. Launch full-screen interactive TUI (default when run in terminal):
     sudo tdf
     tdf                         # Read-only status, zones & web grid test

  2. Run headless diagnostics or live detector:
     tdf --status
     sudo tdf --detect --min-hits 20

  3. Save a pinpoint circular deadzone or edge margin directly to config:
     sudo tdf --point-radius 111 1862 78 --save
     sudo tdf --edge-left 15 --save

  4. Open the full-screen browser grid tester & deadzone overlay:
     tdf --grid-test
        """
    )

    diag_grp = parser.add_argument_group("Interactive TUI & Diagnostics")
    diag_grp.add_argument("--tui", "--menu", dest="tui", action="store_true", help="Launch full-screen interactive TUI (default in terminal)")
    diag_grp.add_argument("--run", action="store_true", help="Run foreground uinput filter loop directly (without TUI)")
    diag_grp.add_argument("--status", action="store_true", help="Show device, service, config, and deadzone map status")
    diag_grp.add_argument("--list", action="store_true", help="List all input devices and identify touchscreens")
    diag_grp.add_argument("--detect", action="store_true", help="Live 3-section ghost touch detector & heatmap")
    diag_grp.add_argument("--calibrate", action="store_true", help="Manual 2-tap calibration wizard for damaged regions")
    diag_grp.add_argument("--map", action="store_true", help="Display 2D terminal screen map of deadzones")
    diag_grp.add_argument("--grid-test", action="store_true", help="Launch local full-screen touch grid & deadzone overlay in browser")

    zone_grp = parser.add_argument_group("Deadzone Definitions")
    zone_grp.add_argument("--deadzone", nargs=4, type=int, action="append", metavar=("X1", "Y1", "X2", "Y2"), help="Raw coordinate deadzone bounding box (repeatable)")
    zone_grp.add_argument("--deadzone-pct", nargs=4, type=float, action="append", metavar=("X1", "Y1", "X2", "Y2"), help="Percentage-based deadzone [0..100] (repeatable)")
    zone_grp.add_argument("--point-radius", nargs=3, type=float, action="append", metavar=("X", "Y", "RADIUS"), help="Circular micro-deadzone in raw units (Center X, Center Y, Radius)")
    zone_grp.add_argument("--point-radius-pct", nargs=3, type=float, action="append", metavar=("X", "Y", "RADIUS_PCT"), help="Circular micro-deadzone in screen %% (e.g. 50 50 1.5)")
    zone_grp.add_argument("--strict-deadzone", action="store_true", help="Disable pass-through: drop drags/swipes crossing into deadzones")
    zone_grp.add_argument("--edge-left", type=float, metavar="PCT", help="Ignore left margin percentage (e.g. 10 for left 10%%)")
    zone_grp.add_argument("--edge-right", type=float, metavar="PCT", help="Ignore right margin percentage")
    zone_grp.add_argument("--edge-top", type=float, metavar="PCT", help="Ignore top margin percentage")
    zone_grp.add_argument("--edge-bottom", type=float, metavar="PCT", help="Ignore bottom margin percentage")
    zone_grp.add_argument("--exclude-pct", nargs=4, type=float, action="append", metavar=("X1", "Y1", "X2", "Y2"), help="Allowlist hole rect in %% inside a blocked zone (repeatable)")
    zone_grp.add_argument("--exclude-circle-pct", nargs=3, type=float, action="append", metavar=("X", "Y", "R_PCT"), help="Allowlist hole circle in %% inside a blocked zone (repeatable)")
    zone_grp.add_argument("--min-pressure", type=int, metavar="N", help="Conditional: only drop touches in CLI zones when pressure < N")
    zone_grp.add_argument("--min-touch-major", type=int, metavar="N", help="Conditional: only drop touches in CLI zones when touch_major < N")
    zone_grp.add_argument("--max-duration", type=float, metavar="SECS", help="Conditional: drop touches in CLI zones held longer than SECS")

    cfg_grp = parser.add_argument_group("Config & Zone Management")
    cfg_grp.add_argument("--config", type=str, default=DEFAULT_CONFIG_PATH, help=f"Path to JSON config file (default: {DEFAULT_CONFIG_PATH})")
    cfg_grp.add_argument("--zones", action="store_true", help="List saved deadzones with percentages and visual map")
    cfg_grp.add_argument("--save", action="store_true", help="Save CLI deadzone flags into --config and restart service if installed")
    cfg_grp.add_argument("--replace", action="store_true", help="With --save, replace existing saved zones instead of appending")
    cfg_grp.add_argument("--remove-zone", type=str, metavar="INDEX[,RANGE]", help="Remove saved deadzone(s) by index or range (e.g. 0 or 1,3-5)")
    cfg_grp.add_argument("--clear-zones", action="store_true", help="Clear all saved deadzones")
    cfg_grp.add_argument("-y", "--yes", action="store_true", help="Skip confirmation prompts (e.g. for --clear-zones)")
    cfg_grp.add_argument("--save-profile", type=str, metavar="NAME", help="Save current config zones as a named profile preset")
    cfg_grp.add_argument("--load-profile", type=str, metavar="NAME", help="Load a named profile preset into --config")
    cfg_grp.add_argument("--list-profiles", action="store_true", help="List saved zone profile presets")

    svc_grp = parser.add_argument_group("Background Service")
    svc_grp.add_argument("--install-service", action="store_true", help="Install and enable systemd background service")
    svc_grp.add_argument("--uninstall-service", action="store_true", help="Uninstall systemd service")
    svc_grp.add_argument("--print-service", action="store_true", help="Print systemd service file and exit")
    svc_grp.add_argument("--reload", action="store_true", help="Hot-reload running service config (SIGHUP)")
    svc_grp.add_argument("--bypass-toggle", action="store_true", help="Toggle live filter bypass on running service (SIGUSR1)")

    run_grp = parser.add_argument_group("Runtime & Output Options")
    run_grp.add_argument("--device", type=str, help="Touchscreen path (e.g. /dev/input/event5) or name substring")
    run_grp.add_argument("--min-hits", type=int, default=2, metavar="N", help="Minimum hits required for --detect to report a zone (default: 2)")
    run_grp.add_argument("--delay", type=float, default=3.0, metavar="SECS", help="Countdown seconds before --detect starts capturing (default: 3)")
    run_grp.add_argument("--duration", type=float, metavar="SECS", help="Auto-stop --detect after N seconds")
    run_grp.add_argument("--port", type=int, default=0, metavar="PORT", help="HTTP port for --grid-test (default: auto)")
    run_grp.add_argument("--killswitch-device", type=str, help="Keyboard path/name for Ctrl+Alt+F12 bypass chord")
    run_grp.add_argument("--no-killswitch", action="store_true", help="Disable hardware Ctrl+Alt+F12 bypass chord listener")
    run_grp.add_argument("--stats-file", type=str, default=DEFAULT_STATS_PATH, help=f"Daemon telemetry JSON path (default: {DEFAULT_STATS_PATH})")
    run_grp.add_argument("--verbose", action="store_true", help="Print debug logs of filtered and passed events")
    run_grp.add_argument("--no-color", action="store_true", help="Disable ANSI colors in terminal output")

    return parser


def _has_cli_zone_flags(args):
    return any([
        args.deadzone, args.deadzone_pct, args.point_radius, args.point_radius_pct,
        args.edge_left, args.edge_right, args.edge_top, args.edge_bottom,
        args.exclude_pct, args.exclude_circle_pct,
    ])


def _has_cli_action_flags(args):
    return any([
        args.tui, args.run, args.status, args.list, args.detect, args.calibrate,
        args.map, args.grid_test, args.zones, args.save,
        args.remove_zone is not None, args.clear_zones,
        args.install_service, args.uninstall_service, args.print_service,
        args.reload, args.bypass_toggle,
        args.save_profile, args.load_profile, args.list_profiles,
    ])


def _poll_keyboard_watcher(fd, kb_watchers, watch_fds, filter_engine, emit_stats):
    """Reads kill-switch key events from `fd`; detaches and closes disconnected keyboards on OSError."""
    entry = kb_watchers.get(fd)
    if entry is None:
        return False
    kb, watcher = entry
    try:
        for kev in kb.read():
            if watcher.process_key_event(kev.type, kev.code, kev.value):
                filter_engine.bypass = not filter_engine.bypass
                print(
                    f"[BYPASS] Hardware chord Ctrl+Alt+F12 -> {'ENABLED (all touches pass)' if filter_engine.bypass else 'DISABLED (filtering active)'}",
                    flush=True,
                )
                emit_stats(active=True)
    except BlockingIOError:
        pass
    except OSError:
        kb_watchers.pop(fd, None)
        while fd in watch_fds:
            watch_fds.remove(fd)
        try:
            kb.close()
        except Exception:
            pass
        print(f"[KILLSWITCH] Keyboard {getattr(kb, 'name', fd)} disconnected; watcher detached.", file=sys.stderr, flush=True)
        return False
    return True


def main(script_path=None):
    parser = build_parser()
    args = parser.parse_args()

    if args.no_color:
        STYLE.enabled = False
    if args.min_hits < 1:
        parser.error("--min-hits must be at least 1")
    if args.delay < 0:
        parser.error("--delay must be >= 0")
    if args.duration is not None and args.duration <= 0:
        parser.error("--duration must be > 0")

    # Zero-flag interactive launch -> full-screen TUI (like btop++ / superfile)
    if args.tui or (
        not _has_cli_action_flags(args)
        and not _has_cli_zone_flags(args)
        and sys.stdin.isatty()
        and sys.stdout.isatty()
    ):
        run_tui(
            config_path=args.config,
            device_arg=args.device,
            min_hits=args.min_hits,
            delay=args.delay,
            duration=args.duration,
        )
        return

    # Auto-heal stale /dev/input/eventN config entries when running as root
    if os.geteuid() == 0 and args.device is None and args.config and os.path.exists(args.config):
        healed, heal_msg = heal_stale_device_config(args.config)
        if healed and not (args.tui or (not _has_cli_action_flags(args) and not _has_cli_zone_flags(args) and sys.stdin.isatty() and sys.stdout.isatty())):
            print(STYLE.ok(f"[AUTO-HEAL] {heal_msg}"))

    if args.status:
        print_status(args.config, device_arg=args.device, stats_path=args.stats_file)
        return

    if args.list:
        print_device_list()
        return

    if args.zones:
        print_zones_summary(args.config, device_arg=args.device)
        return

    if args.map:
        cfg, _ = load_zones_and_source(args.config)
        bounds = get_device_bounds_safe(args.device or cfg.get("device"), cfg=cfg) or (0, 4095, 0, 4095)
        zones = list(cfg["zones"]) + build_deadzones(args, *bounds)
        print("=" * 70)
        print(STYLE.bold(f" DEADZONE SCREEN MAP ({len(zones)} zone(s))"))
        print("=" * 70)
        print_terminal_grid(bounds[0], bounds[1], bounds[2], bounds[3], zones=zones, cols=16, rows=9)
        print("=" * 70)
        return

    if args.grid_test:
        cfg = load_config(args.config)
        bounds = get_device_bounds_safe(args.device or (cfg.get("device") if cfg else None), cfg=cfg) or (0, 4095, 0, 4095)
        extra_zones = build_deadzones(args, *bounds)
        run_grid_test(args.config, extra_zones=extra_zones, device_arg=args.device, port=args.port)
        return

    if args.remove_zone is not None:
        handle_remove_zones(args.config, args.remove_zone)
        return

    if args.clear_zones:
        handle_clear_zones(args.config, assume_yes=args.yes)
        return

    if args.uninstall_service:
        uninstall_service()
        return

    if args.print_service:
        print(generate_systemd_service(sys.argv[1:], script_path=script_path))
        return

    if args.install_service:
        install_service(sys.argv[1:], script_path=script_path)
        return

    if args.reload:
        ok, msg = signal_service("HUP")
        print(STYLE.ok(f"[✓] {msg}") if ok else STYLE.err(f"Error: {msg}"), file=sys.stdout if ok else sys.stderr)
        sys.exit(0 if ok else 1)

    if args.bypass_toggle:
        ok, msg = signal_service("USR1")
        print(STYLE.ok(f"[✓] {msg}") if ok else STYLE.err(f"Error: {msg}"), file=sys.stdout if ok else sys.stderr)
        sys.exit(0 if ok else 1)

    if args.list_profiles:
        profs = list_profiles(args.config)
        print(f"Saved Profiles ({len(profs)}): " + (", ".join(profs) if profs else "(none)"))
        return

    if args.save_profile:
        if os.geteuid() != 0 and args.config == DEFAULT_CONFIG_PATH:
            print(STYLE.err("Error: Saving profiles under /etc requires root (use sudo)."), file=sys.stderr)
            sys.exit(1)
        cfg_cur, _ = load_zones_and_source(args.config)
        out_path = save_profile(
            args.config, args.save_profile, cfg_cur.get("device"),
            cfg_cur["zones"], strict_deadzone=cfg_cur.get("strict_deadzone", False),
            bounds=cfg_cur.get("bounds"),
        )
        print(STYLE.ok(f"[✓] Saved profile '{args.save_profile}' -> {out_path}"))
        return

    if args.load_profile:
        if os.geteuid() != 0 and args.config == DEFAULT_CONFIG_PATH:
            print(STYLE.err("Error: Loading profile into /etc config requires root (use sudo)."), file=sys.stderr)
            sys.exit(1)
        try:
            cnt = load_profile_into_config(args.config, args.load_profile)
            print(STYLE.ok(f"[✓] Loaded profile '{args.load_profile}' ({cnt} zone(s)) into {args.config}"))
        except FileNotFoundError as e:
            print(STYLE.err(f"Error: {e}"), file=sys.stderr)
            sys.exit(1)
        return

    if args.save:
        if os.geteuid() != 0 and args.config == DEFAULT_CONFIG_PATH:
            print(STYLE.err("Error: Saving to /etc requires root privileges (use sudo)."), file=sys.stderr)
            sys.exit(1)
        cfg = load_config(args.config)
        bounds = get_device_bounds_safe(args.device or (cfg.get("device") if cfg else None), cfg=cfg) or (0, 4095, 0, 4095)
        cli_zones = build_deadzones(args, *bounds)
        if not cli_zones and not args.strict_deadzone:
            print(STYLE.err("Error: --save requires at least one deadzone flag (e.g. --point-radius, --edge-left) or --strict-deadzone."), file=sys.stderr)
            sys.exit(1)
        dev_name = args.device or (cfg.get("device") if cfg else None)
        strict_arg = True if args.strict_deadzone else None
        total, added, skipped = save_zones_to_config(
            args.config, cli_zones, dev_name, replace=args.replace, strict_deadzone=strict_arg, bounds=bounds
        )
        msg = f"[✓] Saved {total} zone(s) to {args.config} (added {added}"
        if skipped:
            msg += f", skipped {skipped} duplicate(s)"
        msg += ")"
        if os.path.exists(SERVICE_PATH):
            msg += " and restarted service!"
        print(STYLE.ok(msg))
        return

    cfg = load_config(args.config)
    target_device_arg = args.device or (cfg["device"] if cfg else None)
    try:
        device = find_target_device(target_device_arg, from_config=(args.device is None and cfg is not None))
    except RuntimeError as e:
        print(STYLE.err(f"Error: {e}"), file=sys.stderr)
        sys.exit(1)

    if args.detect:
        run_detector(device, config_path=args.config, explicit_device=(args.device is not None),
                     min_hits=args.min_hits, delay=args.delay, duration=args.duration)
        return

    if args.calibrate:
        run_calibrate(device, config_path=args.config)
        return

    # Foreground / systemd filter daemon
    caps = device.capabilities()
    abs_codes = [c[0] if isinstance(c, tuple) else c for c in caps.get(ecodes.EV_ABS, [])]
    is_mt = ecodes.ABS_MT_POSITION_X in abs_codes
    xmin, xmax, ymin, ymax = get_axis_ranges(device, is_mt)

    deadzones = build_deadzones(args, xmin, xmax, ymin, ymax)
    if cfg and cfg["zones"] and not deadzones:
        deadzones = cfg["zones"]
    elif cfg and cfg["zones"]:
        deadzones = cfg["zones"] + deadzones

    if not deadzones:
        print(STYLE.warn("Warning: No deadzone specified! All touches will be forwarded unchanged."), file=sys.stderr)

    print("=" * 70)
    print(STYLE.bold(" TOUCHSCREEN DEADZONE FILTER ACTIVE"))
    print(f" Source Device:    {device.name} ({device.path})")
    print(f" Protocol:         {'Multi-Touch (Type B)' if is_mt else 'Single-Touch'}")
    print(f" Coordinate Space: X=[{xmin}..{xmax}], Y=[{ymin}..{ymax}]")
    print(f" Active Deadzones: {len(deadzones)}")
    for dz in deadzones:
        print(f"   • {format_zone(dz, bounds=(xmin, xmax, ymin, ymax))}")
    print("=" * 70)
    print(" Press Ctrl+C to stop filtering and release device.")
    print("=" * 70)

    if is_mt:
        has_st_compat = (ecodes.ABS_X in abs_codes and ecodes.ABS_Y in abs_codes)
        allow_pass_through = not (args.strict_deadzone or (cfg and cfg.get("strict_deadzone", False)))
        filter_engine = TouchFilterMT(deadzones, has_st_compat=has_st_compat, allow_pass_through=allow_pass_through, verbose=args.verbose)
    else:
        filter_engine = TouchFilterST(deadzones, verbose=args.verbose)

    if not os.path.exists("/dev/uinput"):
        try:
            run_cmd(["modprobe", "uinput"])
        except Exception:
            pass
        if not os.path.exists("/dev/uinput"):
            print(STYLE.err("Error: /dev/uinput not found. Run 'sudo modprobe uinput'."), file=sys.stderr)
            sys.exit(1)

    virt_name = f"{device.name} (Deadzone Filtered)"
    try:
        vdev = UInput.from_device(device, name=virt_name)
    except PermissionError:
        print(STYLE.err("Error: Permission denied accessing /dev/uinput. Please run with sudo."), file=sys.stderr)
        sys.exit(1)
    except Exception as e:
        print(STYLE.err(f"Error creating virtual uinput device: {e}"), file=sys.stderr)
        sys.exit(1)

    svc = get_service_status()
    try:
        grab_device_safely(device, context="filter", is_service_active=(svc["active"] == "active"))
    except RuntimeError as e:
        print(STYLE.err(f"Error: {e}"), file=sys.stderr)
        vdev.close()
        sys.exit(1)

    kb_watchers = {}
    if not getattr(args, "no_killswitch", False):
        for kb in find_keyboard_devices(getattr(args, "killswitch_device", None)):
            kb_watchers[kb.fd] = (kb, KillSwitchWatcher())
        if kb_watchers:
            print(f"[*] Kill-switch enabled: press Ctrl+Alt+F12 on keyboard to toggle bypass ({len(kb_watchers)} keyboard(s))")

    stats_path = getattr(args, "stats_file", DEFAULT_STATS_PATH)
    tel = DaemonTelemetryTracker()

    def _emit_stats(active=True):
        snap = tel.snapshot()
        write_daemon_stats(stats_path, {
            "active": active,
            "pid": os.getpid(),
            "device": device.name,
            "device_path": device.path,
            "zones": len(filter_engine.deadzones),
            "bypass_active": bool(filter_engine.bypass),
            "blocked_count": filter_engine.blocked_count,
            "passed_count": filter_engine.passed_count,
            "last_blocked_at": filter_engine.last_blocked_at,
            "last_blocked_xy": list(filter_engine.last_blocked_xy) if filter_engine.last_blocked_xy else None,
            "latency_ms": snap["latency_ms"],
            "poll_hz": snap["poll_hz"],
            "ev_per_sec": snap["ev_per_sec"],
            "updated_at": time.time(),
        })

    cleaned = {"done": False}

    def cleanup():
        if cleaned["done"]:
            return
        cleaned["done"] = True
        _emit_stats(active=False)
        for kb, _ in list(kb_watchers.values()):
            try:
                kb.close()
            except Exception:
                pass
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

    reloader = DebouncedConfigReloader(args.config, debounce_sec=0.4)
    bypass_flag = {"pending": False}

    def sig_reload(sig, frame):
        reloader.request_reload()

    def sig_bypass(sig, frame):
        bypass_flag["pending"] = True

    signal.signal(signal.SIGINT, sig_exit)
    signal.signal(signal.SIGTERM, sig_exit)
    signal.signal(signal.SIGHUP, sig_reload)
    signal.signal(signal.SIGUSR1, sig_bypass)

    last_mtime_check = time.time()
    last_stats_write = 0.0
    last_stats_tuple = (-1, -1, False, -1, False)

    def _apply_hot_reload():
        try:
            new_cfg = load_config(args.config)
            if new_cfg is not None:
                cli_extra = build_deadzones(args, xmin, xmax, ymin, ymax)
                filter_engine.deadzones = list(new_cfg["zones"]) + cli_extra
                if hasattr(filter_engine, "allow_pass_through"):
                    filter_engine.allow_pass_through = not (args.strict_deadzone or new_cfg.get("strict_deadzone", False))
                print(f"[HOT-RELOAD] Reloaded {len(filter_engine.deadzones)} zone(s) from {args.config}", flush=True)
                _emit_stats(active=True)
        except Exception as e:
            print(f"[HOT-RELOAD] Failed to reload {args.config}: {e}", file=sys.stderr, flush=True)

    _emit_stats(active=True)
    current_frame = []
    watch_fds = [device.fd] + list(kb_watchers.keys())
    try:
        while True:
            if bypass_flag["pending"]:
                bypass_flag["pending"] = False
                filter_engine.bypass = not filter_engine.bypass
                print(f"[BYPASS] Filter bypass {'ENABLED (all touches pass)' if filter_engine.bypass else 'DISABLED (filtering active)'}", flush=True)
                _emit_stats(active=True)

            now = time.time()
            if now - last_mtime_check >= 0.5:
                last_mtime_check = now
                reloader.poll_mtime()

            if reloader.pop_if_ready():
                _apply_hot_reload()

            is_idle = tel.is_idle()
            cur_tuple = (
                filter_engine.blocked_count,
                filter_engine.passed_count,
                filter_engine.bypass,
                len(filter_engine.deadzones),
                is_idle,
            )
            if cur_tuple != last_stats_tuple and (now - last_stats_write >= 0.75):
                _emit_stats(active=True)
                last_stats_write = now
                last_stats_tuple = cur_tuple

            select_timeout = 0.05 if reloader.has_pending() else 0.5
            rlist, _, _ = select.select(watch_fds, [], [], select_timeout)
            if not rlist:
                continue
            for fd in rlist:
                if fd == device.fd:
                    try:
                        for event in device.read():
                            current_frame.append((event.type, event.code, event.value))
                            if event.type == ecodes.EV_SYN and event.code == ecodes.SYN_REPORT:
                                t0_ns = time.perf_counter_ns()
                                filtered_events = filter_engine.process_frame(current_frame)
                                for f_type, f_code, f_val in filtered_events:
                                    vdev.write(f_type, f_code, f_val)
                                tel.record_frame(time.perf_counter_ns() - t0_ns, len(current_frame))
                                current_frame = []
                    except BlockingIOError:
                        pass
                elif fd in kb_watchers:
                    _poll_keyboard_watcher(fd, kb_watchers, watch_fds, filter_engine, _emit_stats)
    except KeyboardInterrupt:
        pass
    finally:
        cleanup()
