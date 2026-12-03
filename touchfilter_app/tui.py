"""Full-screen curses TUI application (`tdf`) modeled after btop++ and superfile."""

import curses
import math
import os
import select
import textwrap
import time
import webbrowser
from collections import deque

from evdev import ecodes

from touchfilter_app.core import (
    DEFAULT_CONFIG_PATH,
    Deadzone,
    DeadzoneCircle,
    SERVICE_PATH,
    classify_cluster_behavior,
    classify_spot_behavior,
    cluster_hits,
    consolidate_zones,
    estimate_blocked_coverage,
    evaluate_zones,
    find_duplicate_zone,
    find_filtered_virtual_device,
    find_subsumed_zones,
    find_target_device,
    format_zone,
    format_zone_real_size,
    get_axis_ranges,
    get_device_bounds_safe,
    get_device_capabilities_summary,
    grab_device_safely,
    heal_stale_device_config,
    is_stale_device_config,
    is_zone_subsumed,
    list_devices,
    list_profiles,
    read_daemon_stats,
    resolve_stable_device_name,
    save_config,
    save_profile,
    to_pct,
    zone_from_dict,
)
from touchfilter_app.grid import compute_braille_map, start_grid_server
from touchfilter_app.service import (
    ProcResourceSampler,
    control_service,
    ensure_service_uses_config,
    format_daemon_telemetry,
    format_display_specs,
    get_service_logs,
    get_service_status,
    load_profile_into_config,
    load_zones_and_source,
    probe_drm_display,
    reload_or_restart_service,
    save_zones_to_config,
    signal_service,
    uninstall_service,
)


TABS = [
    ("1", "Dashboard"),
    ("2", "Detect"),
    ("3", "Zones & Map"),
    ("4", "Calibrate"),
    ("5", "Service"),
]


class TdfState:
    """Testable application state for the `tdf` TUI."""

    def __init__(self, config_path=DEFAULT_CONFIG_PATH, device_arg=None, min_hits=2, delay=3.0, duration=None):
        self.config_path = config_path
        self.device_arg = device_arg
        self.active_tab = 1
        self.is_root = (os.geteuid() == 0)

        self.zones = []
        self.strict_deadzone = False
        self.configured_device = None
        self.bounds = (0, 4095, 0, 4095)
        self.touchscreens = []
        self.others = []
        self.virtual_dev = None
        self.service_status = {
            "installed": False, "active": "unknown", "enabled": "unknown",
            "pid": None, "since": None, "uptime": "stopped",
        }
        self.hw_caps = None
        self.display_info = None
        self.coverage = {"blocked_pct": 0.0, "rect_count": 0, "circle_count": 0, "allow_count": 0, "cond_count": 0}
        self.daemon_stats = None
        self.proc_sampler = ProcResourceSampler()
        self.daemon_proc = {"rss_mb": None, "cpu_pct": None}
        self.stale_msg = None
        self.profiles = []
        self.logs = []

        # View 1: Dashboard scroll & focus
        self.dash_focus = "zones"  # zones | logs
        self.dash_zone_scroll = 0
        self.dash_log_scroll = 0
        self.dash_log_hscroll = 0
        self.dash_log_max_hscroll = 0
        self.dash_log_follow = True
        self.dash_log_vis = 8

        self.toast_msg = ""
        self.toast_is_err = False
        self.toast_until = 0.0

        # Grid server (View 5)
        self.grid_server = None
        self.grid_url = None
        self.grid_zone_count = 0

        # View 2: Live Detect state
        self.detect_phase = "idle"  # idle | countdown | capturing | review
        self.detect_delay = max(0, int(round(delay)))
        self.detect_min_hits = max(1, int(min_hits))
        self.detect_duration = duration
        self.detect_use_virtual = True
        self.detect_ghosts_only = False
        self.detect_status_msg = ""
        self.detect_status_until = 0.0
        self.detect_countdown_end = 0.0
        self.detect_start_ts = 0.0
        self.detect_device = None
        self.detect_phys_name = None
        self.detect_is_mt = True
        self.detect_using_virtual = False
        self.detect_bounds = (0, 4095, 0, 4095)
        self.detect_spot_stats = {}
        self.detect_recent_events = deque(maxlen=15)
        self.detect_total_hits = 0
        self.detect_peak_rate = 0.0
        self.detect_spot_scroll = 0
        self.detect_clusters = []
        self.detect_candidate_zones = []
        self.detect_selected = set()
        self.detect_cursor = 0
        self.detect_review_scroll = 0
        self._cur_slot = 0
        self._slot_x = {}
        self._slot_y = {}
        self._dirty_slots = set()
        self._last_slot_pos = {}
        self._st_x = None
        self._st_y = None

        # View 3: Zones & Map state
        self.zone_cursor = 0
        self.zone_scroll = 0
        self.zone_marked = set()
        self.zone_filter = ""
        self.zone_editing = False
        self.zone_edit_index = None
        self.zone_edit_backup = None
        self.zone_edit_fine = False

        # View 4: Calibrate state
        self.cal_phase = "idle"  # idle | step1 | step2 | preview
        self.cal_device = None
        self.cal_is_mt = True
        self.cal_bounds = (0, 4095, 0, 4095)
        self.cal_points = []
        self.cal_live_xy = None
        self.cal_live_pressure = None
        self.cal_cur_x = None
        self.cal_cur_y = None
        self.cal_cur_pressure = None
        self.cal_last_x = None
        self.cal_last_y = None
        self.cal_is_down = False
        self.cal_zone = None
        self.cal_padding_pct = 2.0
        self.cal_paused_service = False

        # View 5: Service/Devices state
        self.svc_focus = "devices"  # devices | logs
        self.dev_cursor = 0
        self.dev_scroll = 0
        self.dev_filter = ""
        self.show_all_devices = False
        self._dev_cursor_initialized = False
        self.svc_log_scroll = 0
        self.svc_log_hscroll = 0
        self.svc_log_max_hscroll = 0
        self.svc_log_follow = True
        self.svc_log_vis = 8
        self.help_scroll = 0

        # Modals: None | help | confirm_clear | confirm_uninstall
        self.modal = None
        self.last_refresh = 0.0
        self._last_layout = {}

    def set_toast(self, msg, is_err=False, ttl=4.0):
        self.toast_msg = msg
        self.toast_is_err = is_err
        self.toast_until = time.time() + ttl

    @staticmethod
    def clamp_scroll(cursor, scroll, total, visible):
        if total <= visible or visible <= 0:
            return 0
        scroll = max(0, min(scroll, total - visible))
        if cursor < scroll:
            scroll = cursor
        elif cursor >= scroll + visible:
            scroll = cursor - visible + 1
        return max(0, min(scroll, total - visible))

    @staticmethod
    def update_log_scroll(scroll, follow, delta, total, visible):
        """
        Computes `(new_scroll, new_follow)` for log panes.
        Auto-tails to newest lines when `follow=True`, pauses when scrolled up,
        and resumes auto-tail when scrolled back down to the bottom.
        """
        if total <= visible or visible <= 0:
            return 0, True
        max_off = total - visible
        cur = max_off if follow else max(0, min(scroll, max_off))
        nxt = max(0, min(max_off, cur + delta))
        return nxt, (nxt >= max_off)

    @staticmethod
    def sync_log_viewport(scroll, follow, total, visible):
        """
        Recomputes `(scroll, follow)` for a log viewport of `visible` rows and `total` lines,
        preserving auto-tail when `follow=True` or clamping cleanly on resize/new lines.
        """
        visible = max(1, int(visible))
        max_off = max(0, int(total) - visible)
        if follow:
            return max_off, True
        clamped = max(0, min(int(scroll), max_off))
        return clamped, (clamped >= max_off)

    def filtered_zones(self):
        """Returns list of `(real_index, zone)` matching `self.zone_filter`."""
        q = self.zone_filter.strip().lower()
        indexed = list(enumerate(self.zones))
        if not q:
            return indexed
        return [(idx, z) for idx, z in indexed if q in format_zone(z, bounds=self.bounds).lower()]

    def filtered_devices(self):
        """
        Returns list of `(item_dict, is_touchscreen)` matching `self.dev_filter`.
        Hides `[OTHER]` non-touch devices by default unless `self.show_all_devices` is True.
        """
        all_devs = [(item, True) for item in self.touchscreens] + [
            (item, False) for item in self.others
            if self.show_all_devices or item.get("category") == "VIRTUAL"
        ]
        q = self.dev_filter.strip().lower()
        if not q:
            return all_devs
        return [(item, is_ts) for item, is_ts in all_devs if q in item['device'].name.lower() or q in item['device'].path.lower()]

    def refresh(self, include_logs=False):
        """Refreshes config, hardware device list, telemetry stats, profiles, and systemd status."""
        if self.is_root and os.path.exists(self.config_path):
            healed, msg = heal_stale_device_config(self.config_path)
            if healed:
                self.set_toast(f"Auto-healed config: {msg}")
        stale, old_dev, suggested = is_stale_device_config(self.config_path)
        self.stale_msg = f"Stale '{old_dev}' -> '{suggested}'" if stale else None

        cfg, _ = load_zones_and_source(self.config_path)
        if not self.zone_editing:
            self.zones = list(cfg["zones"])
        self.strict_deadzone = bool(cfg.get("strict_deadzone", False))
        self.configured_device = cfg.get("device")
        self.profiles = list_profiles(self.config_path)
        self.daemon_stats = read_daemon_stats()

        try:
            self.touchscreens, self.others = list_devices()
        except Exception:
            self.touchscreens, self.others = [], []

        self.virtual_dev = find_filtered_virtual_device()
        self.service_status = get_service_status()
        self.bounds = get_device_bounds_safe(self.device_arg or self.configured_device, cfg=cfg) or (0, 4095, 0, 4095)
        self.coverage = estimate_blocked_coverage(self.zones, self.bounds)

        self.hw_caps = None
        if self.touchscreens:
            try:
                self.hw_caps = get_device_capabilities_summary(self.touchscreens[0]['device'])
            except Exception:
                pass

        digitizer_mm = self.hw_caps.get("phys_mm") if self.hw_caps else None
        self.display_info = probe_drm_display(digitizer_mm=digitizer_mm)
        pid = self.service_status.get("pid") or (
            self.daemon_stats.get("pid") if self.daemon_stats and self.daemon_stats.get("active") else None
        )
        self.daemon_proc = self.proc_sampler.sample(pid)

        fz = self.filtered_zones()
        if self.zone_cursor >= len(fz):
            self.zone_cursor = max(0, len(fz) - 1)
        fd = self.filtered_devices()
        if not self._dev_cursor_initialized and fd:
            self._dev_cursor_initialized = True
            target = (self.device_arg or self.configured_device or "").lower()
            picked = 0
            for idx, (item, is_ts) in enumerate(fd):
                if is_ts and target and (target in item['device'].name.lower() or target in item['device'].path.lower()):
                    picked = idx
                    break
            self.dev_cursor = picked
        elif self.dev_cursor >= len(fd):
            self.dev_cursor = max(0, len(fd) - 1)
        self.zone_marked = {i for i in self.zone_marked if 0 <= i < len(self.zones)}

        if include_logs:
            self.logs = get_service_logs(60)
        self.last_refresh = time.time()

    def active_device_label(self):
        if self.touchscreens:
            d = self.touchscreens[0]['device']
            return f"{d.name} ({d.path})"
        if self.configured_device:
            return str(self.configured_device)
        return "None accessible (use sudo)"

    def recluster_detect(self, new_min_hits):
        """Re-clusters captured spot stats using `new_min_hits`, preserving selection sensibly."""
        self.detect_min_hits = max(1, int(new_min_hits))
        counts = {k: v['hits'] for k, v in self.detect_spot_stats.items()}
        self.detect_clusters = cluster_hits(counts, merge_dist=60, min_hits=self.detect_min_hits)
        xmin, xmax, ymin, ymax = self.detect_bounds
        self.detect_candidate_zones = []
        for c in self.detect_clusters:
            px, py = to_pct(c['cx'], xmin, xmax), to_pct(c['cy'], ymin, ymax)
            self.detect_candidate_zones.append(
                DeadzoneCircle(c['cx'], c['cy'], c['radius'], desc=f"detected-{px}%,{py}%")
            )
        if self.detect_ghosts_only:
            self.select_ghost_clusters_only()
        else:
            self.detect_selected = set(range(len(self.detect_candidate_zones)))
        self.detect_cursor = 0

    def toggle_detect_cluster(self, idx):
        if 0 <= idx < len(self.detect_candidate_zones):
            if idx in self.detect_selected:
                self.detect_selected.remove(idx)
            else:
                self.detect_selected.add(idx)

    def select_ghost_clusters_only(self):
        """Auto-selects only clusters classified as 'GHOST' (deselecting moving swipes)."""
        self.detect_selected = {
            idx for idx, c in enumerate(self.detect_clusters)
            if classify_cluster_behavior(c, self.detect_spot_stats) == "GHOST"
        }

    def toggle_detect_ghosts_only(self):
        """Toggles `detect_ghosts_only` pre-filter/review filter and updates cluster checkboxes."""
        self.detect_ghosts_only = not self.detect_ghosts_only
        if self.detect_clusters:
            if self.detect_ghosts_only:
                self.select_ghost_clusters_only()
                msg = f"Selected {len(self.detect_selected)} GHOST cluster(s)"
            else:
                self.detect_selected = set(range(len(self.detect_candidate_zones)))
                msg = f"Filter: All ({len(self.detect_selected)} cluster(s) checked)"
        else:
            msg = "Ghosts-only pre-filter ON" if self.detect_ghosts_only else "Ghosts-only pre-filter OFF (All)"
        self.detect_status_msg = msg
        self.detect_status_until = time.time() + 3.5
        self.set_toast(msg)
        return msg

    def save_selected_detect_zones(self):
        if not self.is_root and os.path.abspath(self.config_path) == os.path.abspath(DEFAULT_CONFIG_PATH):
            self.set_toast("Root required to save /etc config. Run: sudo tdf", is_err=True)
            return False
        picked = [self.detect_candidate_zones[i] for i in sorted(self.detect_selected)]
        if not picked:
            self.set_toast("No zones checked (press Space to select).", is_err=True)
            return False
        total, added, skipped = save_zones_to_config(
            self.config_path, picked, self.detect_phys_name, bounds=self.detect_bounds
        )
        self.refresh(include_logs=True)
        msg = f"Saved +{added} zone(s) ({total} total)"
        if skipped:
            msg += f", skipped {skipped} dup/covered"
        if self.service_status["installed"]:
            msg += " & reloaded service"
        self.set_toast(msg)
        return True

    def _save_and_reload_zones(self, new_zones):
        dev_name = resolve_stable_device_name(self.configured_device)
        if not dev_name and self.touchscreens:
            dev_name = self.touchscreens[0]['device'].name
        save_config(self.config_path, dev_name, new_zones, strict_deadzone=self.strict_deadzone, bounds=self.bounds)
        if os.path.abspath(self.config_path) == os.path.abspath(DEFAULT_CONFIG_PATH) and os.path.exists(SERVICE_PATH):
            reload_or_restart_service(self.config_path)

    def delete_zones(self, indices):
        if not self.is_root and os.path.abspath(self.config_path) == os.path.abspath(DEFAULT_CONFIG_PATH):
            self.set_toast("Root required to edit /etc config. Run: sudo tdf", is_err=True)
            return False
        valid = sorted({i for i in indices if 0 <= i < len(self.zones)}, reverse=True)
        if not valid:
            return False
        new_zones = list(self.zones)
        for idx in valid:
            new_zones.pop(idx)
        self._save_and_reload_zones(new_zones)
        self.zone_marked.clear()
        self.refresh(include_logs=True)
        self.set_toast(f"Removed {len(valid)} zone(s) ({len(self.zones)} remaining)")
        return True

    def merge_zones(self):
        """Deduplicates subsumed zones and merges heavily overlapping circles."""
        if not self.is_root and os.path.abspath(self.config_path) == os.path.abspath(DEFAULT_CONFIG_PATH):
            self.set_toast("Root required to edit /etc config. Run: sudo tdf", is_err=True)
            return False
        if not self.zones:
            self.set_toast("No zones to merge.")
            return False
        merged, stats = consolidate_zones(self.zones)
        rem = stats["removed_subsumed"]
        mrg = stats["merged_circles"]
        if rem == 0 and mrg == 0:
            self.set_toast("No redundant or heavily overlapping zones found.")
            return False
        self._save_and_reload_zones(merged)
        self.zone_marked.clear()
        self.zone_cursor = min(self.zone_cursor, max(0, len(merged) - 1))
        self.refresh(include_logs=True)
        self.set_toast(f"Merged: -{rem} redundant, {mrg} circle merge(s) ({len(self.zones)} total)")
        return True

    def start_zone_edit(self):
        """Enters in-place edit mode for the currently selected zone on Tab 3."""
        if not self.is_root and os.path.abspath(self.config_path) == os.path.abspath(DEFAULT_CONFIG_PATH):
            self.set_toast("Root required to edit /etc config. Run: sudo tdf", is_err=True)
            return False
        filtered = self.filtered_zones()
        if not filtered or not (0 <= self.zone_cursor < len(filtered)):
            return False
        real_idx, z = filtered[self.zone_cursor]
        self.zone_filter = ""
        self.zone_cursor = real_idx
        self.zone_edit_index = real_idx
        self.zone_edit_backup = z.to_dict()
        self.zone_editing = True
        self.set_toast("Edit mode: Arrows/hjkl move, +/- resize, Enter save, Esc revert")
        return True

    def nudge_editing_zone(self, dx_dir, dy_dir, fine=False):
        """Nudges the currently edited zone by 1% (or 0.25% when fine=True)."""
        if not self.zone_editing or self.zone_edit_index is None:
            return False
        z = self.zones[self.zone_edit_index]
        xmin, xmax, ymin, ymax = self.bounds
        span_x, span_y = max(1, xmax - xmin), max(1, ymax - ymin)
        frac = 0.0025 if (fine or self.zone_edit_fine) else 0.01
        step_x = max(1, int(round(span_x * frac))) * dx_dir
        step_y = max(1, int(round(span_y * frac))) * dy_dir
        if isinstance(z, DeadzoneCircle):
            z.cx = max(xmin, min(xmax, int(round(z.cx + step_x))))
            z.cy = max(ymin, min(ymax, int(round(z.cy + step_y))))
        else:
            zw = z.x2 - z.x1
            zh = z.y2 - z.y1
            nx1 = max(xmin, min(xmax - zw, z.x1 + step_x))
            ny1 = max(ymin, min(ymax - zh, z.y1 + step_y))
            z.x1, z.x2 = nx1, nx1 + zw
            z.y1, z.y2 = ny1, ny1 + zh
        return True

    def resize_editing_zone(self, grow=True, fine=False):
        """Grows or shrinks the edited zone's radius (circle) or bounds (rect)."""
        if not self.zone_editing or self.zone_edit_index is None:
            return False
        z = self.zones[self.zone_edit_index]
        xmin, xmax, ymin, ymax = self.bounds
        span_x, span_y = max(1, xmax - xmin), max(1, ymax - ymin)
        frac = 0.0025 if (fine or self.zone_edit_fine) else 0.01
        if isinstance(z, DeadzoneCircle):
            dr = max(1, int(round(((span_x + span_y) / 2.0) * frac)))
            z.radius = max(5, int(z.radius + (dr if grow else -dr)))
        else:
            dx_s = max(1, int(round(span_x * frac * 0.5)))
            dy_s = max(1, int(round(span_y * frac * 0.5)))
            if grow:
                z.x1 = max(xmin, z.x1 - dx_s)
                z.x2 = min(xmax, z.x2 + dx_s)
                z.y1 = max(ymin, z.y1 - dy_s)
                z.y2 = min(ymax, z.y2 + dy_s)
            else:
                if (z.x2 - z.x1) > (2 * dx_s + 10):
                    z.x1 += dx_s
                    z.x2 -= dx_s
                if (z.y2 - z.y1) > (2 * dy_s + 10):
                    z.y1 += dy_s
                    z.y2 -= dy_s
        return True

    def commit_zone_edit(self):
        if not self.zone_editing:
            return False
        self.zone_editing = False
        self.zone_edit_index = None
        self.zone_edit_backup = None
        self._save_and_reload_zones(self.zones)
        self.refresh(include_logs=True)
        self.set_toast("Saved edited zone & hot-reloaded.")
        return True

    def cancel_zone_edit(self):
        if not self.zone_editing:
            return False
        if self.zone_edit_index is not None and self.zone_edit_backup is not None:
            self.zones[self.zone_edit_index] = zone_from_dict(self.zone_edit_backup)
        self.zone_editing = False
        self.zone_edit_index = None
        self.zone_edit_backup = None
        self.set_toast("Reverted zone edits.")
        return True

    def build_cal_zone(self, p1, p2, bounds):
        xmin, xmax, ymin, ymax = bounds
        rx1, rx2 = min(p1[0], p2[0]), max(p1[0], p2[0])
        ry1, ry2 = min(p1[1], p2[1]), max(p1[1], p2[1])
        frac = self.cal_padding_pct / 100.0
        pad_x = int(round((xmax - xmin) * frac))
        pad_y = int(round((ymax - ymin) * frac))
        fx1, fx2 = max(xmin, rx1 - pad_x), min(xmax, rx2 + pad_x)
        fy1, fy2 = max(ymin, ry1 - pad_y), min(ymax, ry2 + pad_y)
        px1, px2 = max(0.0, to_pct(fx1, xmin, xmax)), min(100.0, to_pct(fx2, xmin, xmax))
        py1, py2 = max(0.0, to_pct(fy1, ymin, ymax)), min(100.0, to_pct(fy2, ymin, ymax))
        return Deadzone(fx1, fy1, fx2, fy2, desc=f"calibrated-{px1}%..{px2}%x{py1}%..{py2}%")

    def adjust_cal_padding(self, delta):
        self.cal_padding_pct = round(max(0.0, min(10.0, self.cal_padding_pct + delta)), 1)
        if self.cal_phase == "preview" and len(self.cal_points) == 2:
            self.cal_zone = self.build_cal_zone(self.cal_points[0], self.cal_points[1], self.cal_bounds)

    def toggle_strict_mode(self):
        if not self.is_root and os.path.abspath(self.config_path) == os.path.abspath(DEFAULT_CONFIG_PATH):
            self.set_toast("Root required to edit /etc config.", is_err=True)
            return False
        new_strict = not self.strict_deadzone
        dev_name = resolve_stable_device_name(self.configured_device)
        if not dev_name and self.touchscreens:
            dev_name = self.touchscreens[0]['device'].name
        save_config(self.config_path, dev_name, self.zones, strict_deadzone=new_strict, bounds=self.bounds)
        if os.path.abspath(self.config_path) == os.path.abspath(DEFAULT_CONFIG_PATH) and os.path.exists(SERVICE_PATH):
            reload_or_restart_service(self.config_path)
        self.refresh(include_logs=True)
        self.set_toast(f"Mode switched to {'STRICT' if new_strict else 'PASS-THROUGH'}")
        return True


def _safe_addstr(win, y, x, text, attr=0):
    try:
        max_y, max_x = win.getmaxyx()
        if y < 0 or y >= max_y or x >= max_x:
            return
        if x < 0:
            text = text[-x:]
            x = 0
        avail = max_x - x
        if avail <= 0:
            return
        if y == max_y - 1 and x + len(text) >= max_x:
            text = text[: max(0, avail - 1)]
        else:
            text = text[:avail]
        if text:
            win.addstr(y, x, text, attr)
    except curses.error:
        pass


def _draw_box(stdscr, y, x, h, w, title="", border_attr=0, title_attr=0, footer=""):
    if h < 3 or w < 6:
        return
    top_title = f" {title} " if title else ""
    if len(top_title) > w - 4:
        top_title = top_title[: max(0, w - 5)] + " "
    fill = max(0, w - 3 - len(top_title))
    _safe_addstr(stdscr, y, x, "┌─", border_attr)
    if top_title:
        _safe_addstr(stdscr, y, x + 2, top_title, title_attr or border_attr | curses.A_BOLD)
    _safe_addstr(stdscr, y, x + 2 + len(top_title), ("─" * fill) + "┐", border_attr)

    for row in range(y + 1, y + h - 1):
        _safe_addstr(stdscr, row, x, "│" + (" " * (w - 2)) + "│", border_attr)

    if footer:
        f_txt = f" {footer} "
        if len(f_txt) > w - 4:
            f_txt = f_txt[: max(0, w - 5)] + " "
        f_fill = max(0, w - 3 - len(f_txt))
        _safe_addstr(stdscr, y + h - 1, x, "└" + ("─" * f_fill), border_attr)
        _safe_addstr(stdscr, y + h - 1, x + 1 + f_fill, f_txt, curses.A_DIM)
        _safe_addstr(stdscr, y + h - 1, x + 1 + f_fill + len(f_txt), "─┘", border_attr)
    else:
        _safe_addstr(stdscr, y + h - 1, x, "└" + ("─" * (w - 2)) + "┘", border_attr)


def _draw_scrollbar(stdscr, y, x, height, total, visible, offset):
    """Draws a vertical scrollbar track (`░`) and proportional thumb (`█`) at column `x`."""
    if height < 2 or total <= visible or visible <= 0:
        return
    max_off = max(1, total - visible)
    offset = max(0, min(offset, max_off))
    thumb_h = max(1, min(height, int(round((visible / total) * height))))
    thumb_y = y + int(round((offset / max_off) * (height - thumb_h)))
    for row in range(height):
        ch = "█" if thumb_y <= (y + row) < (thumb_y + thumb_h) else "░"
        attr = curses.color_pair(1) | curses.A_BOLD if ch == "█" else curses.A_DIM
        _safe_addstr(stdscr, y + row, x, ch, attr)


def truncate_with_ellipsis(text, max_len):
    """Truncates `text` to at most `max_len` characters, ending with `…` cleanly at a word boundary when possible."""
    if max_len <= 0:
        return ""
    if len(text) <= max_len:
        return text
    if max_len == 1:
        return "…"
    cut = text[: max_len - 1]
    sp = cut.rfind(" ")
    if sp >= max(1, (max_len - 1) // 2):
        cut = cut[:sp]
    return cut.rstrip() + "…"


def compute_hscroll_bounds(lines, inner_width):
    """Returns `(max_line_len, max_hscroll)` for horizontally scrollable log panes."""
    w = max(1, int(inner_width))
    max_len = max((len(ln) for ln in lines), default=0)
    return max_len, max(0, max_len - w)


def slice_horizontal_log_line(line, hscroll, width):
    """
    Slices `line` horizontally at `hscroll` for `width` columns, adding a leading `…`
    when scrolled right and a trailing `…` when characters remain off the right edge.
    """
    w = int(width)
    if w <= 0:
        return ""
    if len(line) <= w:
        return line
    max_off = max(0, len(line) - w)
    off = max(0, min(int(hscroll), max_off))
    seg = line[off : off + w]
    if off > 0 and len(seg) >= 1:
        seg = "…" + seg[1:]
    if off + w < len(line) and len(seg) >= 1:
        seg = seg[:-1] + "…"
    return seg


def build_help_modal_lines():
    """Returns structured Keyboard Reference lines using clean separators (never `/` between keys)."""
    return [
        "Global:",
        "  1-5, Tab               Switch tabs (Dashboard, Detect, Zones, Calibrate, Service)",
        "  Up/Dn, PgUp/PgDn, Hm   Scroll lists & logs (w switches focused pane on Tab 1 & 5)",
        "  h, l  (<, >, S-Left/R) Pan focused logs horizontally (0 resets to col 0)",
        "  Mouse, Shift+Drag      Click tabs/rows, wheel scroll (Shift+Drag to copy text)",
        "  ?, q                   Toggle this help modal, Quit cleanly",
        "",
        "Dashboard [1]:",
        "  D, C, G, P, R          Detect, Calibrate, Web Grid, Bypass toggle, Restart service",
        "",
        "Detect [2]:",
        "  Space, Enter           Start countdown+capture, or stop capture early",
        "  -/+  and  [ ]          Adjust pre-capture delay / min-hits threshold",
        "  v, g, s                Target (Virt/Phys), Toggle GhostsOnly, Save checked",
        "",
        "Zones [3]:",
        "  Up/Dn, jk, /           Navigate zones (highlights on map), Search filter",
        "  +, e, m, c, p          Add, Inline edit/nudge, Merge, Conditions, Profiles",
        "  Space, d, X, t         Mark, Delete, Clear all, Pass-Through vs Strict",
        "",
        "Calibrate [4]:",
        "  Enter, Space           Start 2-tap calibration or confirm/save zone",
        "  -/+, r, s, Esc         Safety padding (0.0%..10.0%, 0.5%), Redo, Save, Cancel",
        "",
        "Service [5]:",
        "  a, /, e                Toggle AllDevs, Filter devices, Use selected device",
        "  i, r, x, u             Install/update, Restart, Stop, Uninstall service",
        "  h, p, g                Hot-reload (H when logs focused), Bypass, Web Grid",
    ]


def layout_help_modal(raw_lines, term_h, term_w):
    """
    Computes dynamic modal `(wrapped_lines, box_w, box_h)` from `raw_lines` and terminal
    dimensions `(term_h, term_w)`, wrapping lines only if narrower than `term_w - 4`.
    """
    max_line = max((len(ln) for ln in raw_lines), default=20)
    bw = min(max(20, term_w - 4), max(40, max_line + 4))
    inner_w = max(12, bw - 4)
    wrapped = []
    for ln in raw_lines:
        if not ln:
            wrapped.append("")
        elif len(ln) <= inner_w:
            wrapped.append(ln)
        else:
            wrapped.extend(textwrap.wrap(
                ln, width=inner_w, subsequent_indent="    ",
                break_long_words=False, break_on_hyphens=False,
            ) or [ln[:inner_w]])
    bh = min(max(5, term_h - 2), len(wrapped) + 2)
    return wrapped, bw, bh


def build_hscrollbar_widget(max_len, visible_w, offset, track_w=10):
    """Builds a compact horizontal slider like `[━━━───────]` when `max_len > visible_w`."""
    if max_len <= visible_w or visible_w <= 0 or track_w < 3:
        return ""
    max_off = max(1, max_len - visible_w)
    off = max(0, min(int(offset), max_off))
    thumb_w = max(1, min(track_w, int(round((visible_w / max_len) * track_w))))
    thumb_x = int(round((off / max_off) * (track_w - thumb_w)))
    bar = "".join("━" if thumb_x <= i < thumb_x + thumb_w else "─" for i in range(track_w))
    return f"[{bar}]"


def compute_aspect_map_size(avail_w, avail_h, bounds, min_cols=10, min_rows=4, display_info=None):
    """
    Computes `(cols, rows)` for the Braille screen map locked to the real screen
    aspect ratio (using `display_info` when available, otherwise `bounds` `span_x / span_y`),
    accounting for ~2:1 monospace cell proportions (`cols / rows ≈ 2 * aspect`) clamped to `(avail_w, avail_h)`.
    """
    avail_w = max(1, int(avail_w))
    avail_h = max(1, int(avail_h))
    xmin, xmax, ymin, ymax = bounds
    span_x = max(1, xmax - xmin)
    span_y = max(1, ymax - ymin)
    aspect = None
    if display_info:
        if display_info.get("w_mm") and display_info.get("h_mm"):
            aspect = float(display_info["w_mm"]) / float(display_info["h_mm"])
        elif display_info.get("h_active") and display_info.get("v_active"):
            aspect = float(display_info["h_active"]) / float(display_info["v_active"])
    if aspect is None or aspect <= 0:
        aspect = span_x / span_y
    target_ratio = 2.0 * aspect
    if (avail_w / avail_h) >= target_ratio:
        rows = avail_h
        cols = int(round(rows * target_ratio))
    else:
        cols = avail_w
        rows = int(round(cols / target_ratio))
    cols = max(min(avail_w, min_cols), min(avail_w, cols))
    rows = max(min(avail_h, min_rows), min(avail_h, rows))
    return cols, rows


def _draw_curses_grid(stdscr, y, x, h, w, bounds, zones=None, coord_counts=None,
                      min_hits=2, highlight_zone=None, live_point=None,
                      heatmap_mode=False, show_selected=False, display_info=None):
    """
    Draws a high-resolution 2x4 Braille sub-pixel 2D screen map inside `(y, x, h, w)`
    locked to the screen/digitizer true aspect ratio, framed by a crisp box border with
    50% tick marks, aligned 0%/50%/100% axis rulers, and a bright active dot grid (`·`).
    """
    if h < 5 or w < 18:
        return
    xmin, xmax, ymin, ymax = bounds
    avail_w = max(4, w - 7)  # 4-char Y-label + 1 space + 2 box borders
    avail_h = max(3, h - 4)  # top ruler + top border + bottom border + legend
    cols, rows = compute_aspect_map_size(avail_w, avail_h, bounds, display_info=display_info)

    box_x = x + 5 + max(0, (avail_w - cols) // 2)
    box_y = y + 1 + max(0, (avail_h - rows) // 2)
    lbl_x = box_x - 5

    matrix = compute_braille_map(
        xmin, xmax, ymin, ymax, cols=cols, rows=rows, zones=zones,
        coord_counts=coord_counts, min_hits=min_hits, highlight_zone=highlight_zone,
        live_point=live_point,
    )

    ruler = [" "] * cols
    for pos, lbl in ((0, "0%"), (max(0, cols // 2 - 1), "50%"), (max(0, cols - 4), "100%")):
        for i, ch in enumerate(lbl):
            if 0 <= pos + i < cols:
                ruler[pos + i] = ch
    _safe_addstr(stdscr, box_y - 1, box_x + 1, "".join(ruler), curses.A_DIM)

    is_256 = getattr(curses, "COLORS", 8) >= 256
    frame_attr = curses.color_pair(13) if is_256 else curses.A_DIM
    mid_col = cols // 2
    mid_row = rows // 2

    top_bar = list("─" * cols)
    bot_bar = list("─" * cols)
    if cols >= 6:
        top_bar[mid_col] = "┬"
        bot_bar[mid_col] = "┴"
    _safe_addstr(stdscr, box_y, box_x, "┌" + "".join(top_bar) + "┐", frame_attr)

    attr_map = {
        "cursor": curses.color_pair(3) | curses.A_BOLD,
        "selected": curses.color_pair(6) | curses.A_BOLD,
        "allow_hole": curses.color_pair(2) | curses.A_BOLD,
        "heat_high": curses.color_pair(4) | curses.A_BOLD,
        "heat_med": curses.color_pair(9) | (0 if is_256 else curses.A_BOLD),
        "heat_low": curses.color_pair(3),
        "blocked": (curses.color_pair(4) | curses.A_DIM) if heatmap_mode else curses.color_pair(4),
        "active_dot": curses.color_pair(13) if is_256 else (curses.color_pair(13) | curses.A_DIM),
    }

    for r, row_cells in enumerate(matrix):
        if r == 0:
            y_lbl = "  0%"
        elif r == mid_row:
            y_lbl = " 50%"
        elif r == rows - 1:
            y_lbl = "100%"
        else:
            y_lbl = "    "
        ry = box_y + 1 + r
        _safe_addstr(stdscr, ry, lbl_x, y_lbl, curses.A_DIM)
        l_edge = "├" if (rows >= 5 and r == mid_row) else "│"
        r_edge = "┤" if (rows >= 5 and r == mid_row) else "│"
        _safe_addstr(stdscr, ry, box_x, l_edge, frame_attr)

        # Coalesce adjacent characters sharing the same curses attribute
        cx = box_x + 1
        run_chars = []
        run_attr = None
        run_start = cx
        for ch, state, _ in row_cells:
            attr = attr_map[state]
            if attr == run_attr:
                run_chars.append(ch)
            else:
                if run_chars:
                    _safe_addstr(stdscr, ry, run_start, "".join(run_chars), run_attr)
                run_chars = [ch]
                run_attr = attr
                run_start = cx
            cx += 1
        if run_chars:
            _safe_addstr(stdscr, ry, run_start, "".join(run_chars), run_attr)
        _safe_addstr(stdscr, ry, box_x + 1 + cols, r_edge, frame_attr)

    _safe_addstr(stdscr, box_y + 1 + rows, box_x, "└" + "".join(bot_bar) + "┘", frame_attr)

    leg_y = box_y + 2 + rows
    if leg_y < y + h:
        cx = box_x
        if heatmap_mode:
            items = [
                ("·", attr_map["active_dot"], " active   "),
                ("⣿", attr_map["blocked"], " blocked   "),
                ("⣿", attr_map["heat_low"], " low   "),
                ("⣿", attr_map["heat_med"], " med   "),
                ("⣿", attr_map["heat_high"], " hot"),
            ]
        elif show_selected:
            items = [
                ("·", attr_map["active_dot"], " active   "),
                ("⣿", attr_map["blocked"], " blocked   "),
                ("⣿", attr_map["allow_hole"], " allow   "),
                ("⣿", attr_map["selected"], " selected"),
            ]
        else:
            items = [
                ("·", attr_map["active_dot"], " active   "),
                ("⣿", attr_map["blocked"], " blocked   "),
                ("⣿", attr_map["allow_hole"], " allow"),
            ]
        for sym, sym_attr, lbl in items:
            if cx >= x + w - 1:
                break
            _safe_addstr(stdscr, leg_y, cx, sym, sym_attr)
            cx += len(sym)
            _safe_addstr(stdscr, leg_y, cx, lbl, curses.A_DIM)
            cx += len(lbl)


class TdfApp:
    """Interactive curses TUI controller."""

    def __init__(self, stdscr, state):
        self.stdscr = stdscr
        self.state = state
        self.running = True

    def init_colors(self):
        if not curses.has_colors():
            return
        curses.start_color()
        if getattr(curses, "COLORS", 0) < 8:
            return
        try:
            curses.use_default_colors()
            bg = -1
        except curses.error:
            bg = curses.COLOR_BLACK
        is_256 = getattr(curses, "COLORS", 8) >= 256
        curses.init_pair(1, curses.COLOR_CYAN, bg)
        curses.init_pair(2, curses.COLOR_GREEN, bg)
        curses.init_pair(3, curses.COLOR_YELLOW, bg)
        curses.init_pair(4, curses.COLOR_RED, bg)
        curses.init_pair(5, curses.COLOR_BLUE, bg)
        curses.init_pair(6, curses.COLOR_MAGENTA, bg)
        curses.init_pair(7, curses.COLOR_BLACK, curses.COLOR_CYAN)
        curses.init_pair(8, curses.COLOR_WHITE, curses.COLOR_BLUE)
        try:
            curses.init_pair(9, 208 if is_256 else curses.COLOR_YELLOW, bg)
            footer_bg = 235 if is_256 else curses.COLOR_BLACK
            curses.init_pair(10, curses.COLOR_WHITE, footer_bg)
            curses.init_pair(11, curses.COLOR_CYAN, footer_bg)
            curses.init_pair(12, curses.COLOR_YELLOW, footer_bg)
            curses.init_pair(13, 245 if is_256 else curses.COLOR_WHITE, bg)
        except curses.error:
            curses.init_pair(9, curses.COLOR_YELLOW, bg)
            curses.init_pair(10, curses.COLOR_WHITE, curses.COLOR_BLACK)
            curses.init_pair(11, curses.COLOR_CYAN, curses.COLOR_BLACK)
            curses.init_pair(12, curses.COLOR_YELLOW, curses.COLOR_BLACK)
            curses.init_pair(13, curses.COLOR_WHITE, bg)

    def ungrab_active_devices(self):
        for attr in ("detect_device", "cal_device"):
            dev = getattr(self.state, attr)
            if dev is not None:
                try:
                    dev.ungrab()
                except Exception:
                    pass
                setattr(self.state, attr, None)
        if getattr(self.state, "cal_paused_service", False):
            control_service("start")
            self.state.cal_paused_service = False

    def stop_grid_server(self):
        if self.state.grid_server is not None:
            try:
                self.state.grid_server.shutdown()
                self.state.grid_server.server_close()
            except Exception:
                pass
            self.state.grid_server = None
            self.state.grid_url = None

    def prompt_text(self, title, prompt, default=""):
        """Shows a small centered input modal and returns entered string or None on Esc."""
        h, w = self.stdscr.getmaxyx()
        bw = min(w - 4, max(46, len(prompt) + 12))
        bh = 7
        by = max(1, (h - bh) // 2)
        bx = max(1, (w - bw) // 2)

        curses.echo()
        curses.curs_set(1)
        self.stdscr.nodelay(False)
        self.stdscr.timeout(-1)
        buf = list(default)
        try:
            while True:
                _draw_box(self.stdscr, by, bx, bh, bw, title=title, border_attr=curses.color_pair(1))
                _safe_addstr(self.stdscr, by + 2, bx + 2, prompt, curses.A_BOLD)
                field_w = bw - 6
                val_str = "".join(buf)
                _safe_addstr(self.stdscr, by + 4, bx + 2, "> " + val_str[-field_w:] + " ", curses.color_pair(7))
                self.stdscr.move(by + 4, min(bx + bw - 3, bx + 4 + len(val_str[-field_w:])))
                self.stdscr.refresh()
                ch = self.stdscr.getch()
                if ch in (27,):
                    return None
                if ch in (10, 13, curses.KEY_ENTER):
                    return "".join(buf).strip()
                if ch in (curses.KEY_BACKSPACE, 127, 8):
                    if buf:
                        buf.pop()
                elif 32 <= ch <= 126:
                    buf.append(chr(ch))
        finally:
            curses.noecho()
            curses.curs_set(0)
            self.stdscr.timeout(80)

    def open_zone_conditions_modal(self):
        """Edits optional min_pressure and max_duration on the currently selected zone."""
        s = self.state
        if not s.is_root and os.path.abspath(s.config_path) == os.path.abspath(DEFAULT_CONFIG_PATH):
            s.set_toast("Root required to edit /etc config. Run: sudo tdf", is_err=True)
            return
        if not s.zones or not (0 <= s.zone_cursor < len(s.zones)):
            return
        z = s.zones[s.zone_cursor]
        if getattr(z, "allow", False):
            s.set_toast("Allowlist holes don't take drop conditions.", is_err=True)
            return
        cur_p = "" if z.min_pressure is None else str(z.min_pressure)
        cur_d = "" if z.max_duration is None else str(z.max_duration)
        raw = self.prompt_text(
            "Zone Conditions (blank=unconditional)",
            "Enter min_pressure max_duration_secs (e.g. 25 2.0, or 'clear'):",
            default=f"{cur_p} {cur_d}".strip(),
        )
        if raw is None:
            return
        if raw.lower() in ("", "clear", "none"):
            z.min_pressure = None
            z.max_duration = None
        else:
            parts = raw.replace(",", " ").split()
            try:
                z.min_pressure = int(parts[0]) if len(parts) >= 1 and parts[0] != "-" else None
                z.max_duration = float(parts[1]) if len(parts) >= 2 and parts[1] != "-" else None
            except ValueError:
                s.set_toast("Invalid values. Example: 25 2.0", is_err=True)
                return
        dev_name = resolve_stable_device_name(s.configured_device) or (s.touchscreens[0]['device'].name if s.touchscreens else None)
        save_config(s.config_path, dev_name, s.zones, strict_deadzone=s.strict_deadzone, bounds=s.bounds)
        if os.path.abspath(s.config_path) == os.path.abspath(DEFAULT_CONFIG_PATH) and os.path.exists(SERVICE_PATH):
            reload_or_restart_service(s.config_path)
        s.refresh(include_logs=True)
        s.set_toast("Updated zone conditions & hot-reloaded.")

    def open_profiles_modal(self):
        """Interactive dialog to save or load named zone presets in touchscreen-deadzone.d/."""
        s = self.state
        profiles = list_profiles(s.config_path)
        names_list = ", ".join(profiles[:5]) if profiles else "(none)"
        if len(profiles) > 5:
            names_list += f", +{len(profiles) - 5} more"
        action = self.prompt_text(
            f"Zone Profiles ({len(profiles)}: {names_list})",
            "[1] Save current zones   [2] Load profile (or type profile name):",
            default="1" if not profiles else "2",
        )
        if not action:
            return
        act = action.strip()
        low = act.lower()

        if low in ("1", "s", "save"):
            if not s.is_root and os.path.abspath(s.config_path) == os.path.abspath(DEFAULT_CONFIG_PATH):
                s.set_toast("Root required to save profiles in /etc. Run: sudo tdf", is_err=True)
                return
            pname = self.prompt_text("Save Zone Profile", "Enter profile name (e.g. dock, laptop, gaming):")
            if not pname:
                return
            dev_name = resolve_stable_device_name(s.configured_device) or (
                s.touchscreens[0]['device'].name if s.touchscreens else None
            )
            try:
                pfile = save_profile(
                    s.config_path, pname, dev_name, s.zones,
                    strict_deadzone=s.strict_deadzone, bounds=s.bounds,
                )
            except Exception as e:
                s.set_toast(f"Save profile failed: {e}", is_err=True)
                return
            s.refresh(include_logs=False)
            s.set_toast(f"Saved profile '{pname}' -> {os.path.basename(pfile)}")
            return

        if low in ("2", "l", "load"):
            if not profiles:
                s.set_toast("No saved profiles yet. Choose [1] to save one first.", is_err=True)
                return
            avail = ", ".join(profiles[:6])
            target = self.prompt_text(
                "Load Zone Profile",
                f"Available ({avail}) — enter profile name:",
                default=profiles[0],
            )
            if not target:
                return
        else:
            target = act

        if not s.is_root and os.path.abspath(s.config_path) == os.path.abspath(DEFAULT_CONFIG_PATH):
            s.set_toast("Root required to switch /etc profile. Run: sudo tdf", is_err=True)
            return
        try:
            count = load_profile_into_config(s.config_path, target)
        except FileNotFoundError:
            s.set_toast(f"Profile '{target}' not found.", is_err=True)
            return
        except Exception as e:
            s.set_toast(f"Load profile failed: {e}", is_err=True)
            return
        s.refresh(include_logs=True)
        suffix = (
            " & reloaded service"
            if os.path.abspath(s.config_path) == os.path.abspath(DEFAULT_CONFIG_PATH) and os.path.exists(SERVICE_PATH)
            else ""
        )
        s.set_toast(f"Loaded profile '{target}' ({count} zone(s)){suffix}.")

    def open_add_zone_modal(self):
        """Interactive dialog to add a pinpoint circle, rect, or edge deadzone."""
        s = self.state
        if not s.is_root and os.path.abspath(s.config_path) == os.path.abspath(DEFAULT_CONFIG_PATH):
            s.set_toast("Root required to add zones to /etc config. Run: sudo tdf", is_err=True)
            return
        kind = self.prompt_text(
            "Add Deadzone",
            "[1] Circle(%) [2] Circle(raw) [3] Edge(%) [4] Rect(%) [5] AllowHole(%)",
            default="1",
        )
        if not kind:
            return
        xmin, xmax, ymin, ymax = s.bounds
        span_x, span_y = max(1, xmax - xmin), max(1, ymax - ymin)
        new_zone = None
        try:
            if kind == "1":
                raw = self.prompt_text("Circle (%)", "Enter X% Y% Radius% (e.g. 3.3 99.5 2.0):")
                if not raw:
                    return
                px, py, pr = [float(v) for v in raw.replace(",", " ").split()]
                cx = int(xmin + (px / 100.0) * span_x)
                cy = int(ymin + (py / 100.0) * span_y)
                r = max(5, int(pr * ((span_x + span_y) / 200.0)))
                new_zone = DeadzoneCircle(cx, cy, r, desc=f"manual-{px}%,{py}%")
            elif kind == "2":
                raw = self.prompt_text("Circle (raw)", "Enter X Y Radius (e.g. 111 1862 78):")
                if not raw:
                    return
                cx, cy, r = [float(v) for v in raw.replace(",", " ").split()]
                new_zone = DeadzoneCircle(cx, cy, r, desc="manual-raw")
            elif kind == "3":
                raw = self.prompt_text("Edge Margin (%)", "Enter side and % (e.g. left 10):")
                if not raw:
                    return
                side, pct_s = raw.lower().split()
                pct = float(pct_s)
                if side == "left":
                    new_zone = Deadzone(xmin, ymin, int(xmin + (pct / 100.0) * span_x), ymax, desc=f"left {pct}%")
                elif side == "right":
                    new_zone = Deadzone(int(xmax - (pct / 100.0) * span_x), ymin, xmax, ymax, desc=f"right {pct}%")
                elif side == "top":
                    new_zone = Deadzone(xmin, ymin, xmax, int(ymin + (pct / 100.0) * span_y), desc=f"top {pct}%")
                elif side == "bottom":
                    new_zone = Deadzone(xmin, int(ymax - (pct / 100.0) * span_y), xmax, ymax, desc=f"bottom {pct}%")
                else:
                    s.set_toast("Side must be left, right, top, or bottom.", is_err=True)
                    return
            elif kind in ("4", "5"):
                is_allow = (kind == "5")
                lbl = "Allow Hole (%)" if is_allow else "Rectangle (%)"
                raw = self.prompt_text(lbl, "Enter X1% Y1% X2% Y2% (e.g. 0 80 15 100):")
                if not raw:
                    return
                x1p, y1p, x2p, y2p = [float(v) for v in raw.replace(",", " ").split()]
                new_zone = Deadzone(
                    int(xmin + (x1p / 100.0) * span_x), int(ymin + (y1p / 100.0) * span_y),
                    int(xmin + (x2p / 100.0) * span_x), int(ymin + (y2p / 100.0) * span_y),
                    desc=f"{'allow' if is_allow else 'rect'}-{x1p}%-{x2p}%",
                    allow=is_allow,
                )
            else:
                s.set_toast("Invalid option. Choose 1..5.", is_err=True)
                return
        except ValueError:
            s.set_toast("Invalid numbers entered.", is_err=True)
            return

        dev_name = resolve_stable_device_name(s.configured_device)
        if not dev_name and s.touchscreens:
            dev_name = s.touchscreens[0]['device'].name
        total, added, skipped = save_zones_to_config(s.config_path, [new_zone], dev_name, bounds=s.bounds)
        s.refresh(include_logs=True)
        s.set_toast(f"Added zone ({total} total)" if added else f"Skipped duplicate ({skipped})")

    # --- Detect lifecycle ---
    def start_detect(self):
        s = self.state
        if s.detect_phase in ("countdown", "capturing"):
            return
        try:
            dev = find_target_device(s.device_arg or s.configured_device, from_config=(s.device_arg is None), quiet=True)
        except Exception as e:
            s.set_toast(str(e), is_err=True)
            return

        s.detect_phys_name = dev.name
        s.detect_using_virtual = False
        if s.detect_use_virtual and s.device_arg is None:
            vdev = find_filtered_virtual_device()
            if vdev is not None:
                dev = vdev
                s.detect_using_virtual = True

        caps = dev.capabilities()
        abs_codes = [c[0] if isinstance(c, tuple) else c for c in caps.get(ecodes.EV_ABS, [])]
        s.detect_is_mt = ecodes.ABS_MT_POSITION_X in abs_codes
        s.detect_bounds = get_axis_ranges(dev, s.detect_is_mt)
        s.detect_device = dev
        s.detect_spot_stats = {}
        s.detect_recent_events.clear()
        s.detect_total_hits = 0
        s.detect_peak_rate = 0.0
        s.detect_spot_scroll = 0
        s.detect_clusters = []
        s.detect_candidate_zones = []
        s.detect_selected = set()
        s.detect_cursor = 0
        s._cur_slot = 0
        s._slot_x.clear()
        s._slot_y.clear()
        s._dirty_slots.clear()
        s._last_slot_pos.clear()
        s._st_x = None
        s._st_y = None

        if s.detect_delay > 0:
            s.detect_phase = "countdown"
            s.detect_countdown_end = time.time() + s.detect_delay
        else:
            self._begin_detect_capture()

    def _begin_detect_capture(self):
        s = self.state
        try:
            grab_device_safely(
                s.detect_device, context="detect",
                is_service_active=(s.service_status.get("active") == "active")
            )
        except Exception as e:
            s.detect_phase = "idle"
            s.detect_device = None
            s.set_toast(str(e), is_err=True, ttl=6.0)
            return
        s.detect_start_ts = time.time()
        s.detect_phase = "capturing"

    def stop_detect(self):
        s = self.state
        if s.detect_device is not None:
            try:
                s.detect_device.ungrab()
            except Exception:
                pass
            s.detect_device = None
        if s.detect_phase == "countdown":
            s.detect_phase = "idle"
            s.set_toast("Detection cancelled.")
            return
        s.recluster_detect(s.detect_min_hits)
        if s.detect_spot_stats:
            s.detect_phase = "review"
        else:
            s.detect_phase = "idle"
            s.set_toast("No touch hits captured.")

    def poll_detect_events(self):
        s = self.state
        if s.detect_phase == "countdown":
            if time.time() >= s.detect_countdown_end:
                self._begin_detect_capture()
            return
        if s.detect_phase != "capturing" or s.detect_device is None:
            return
        if s.detect_duration is not None and (time.time() - s.detect_start_ts) >= s.detect_duration:
            self.stop_detect()
            return

        rlist, _, _ = select.select([s.detect_device.fd], [], [], 0.02)
        if not rlist:
            return
        xmin, xmax, ymin, ymax = s.detect_bounds
        try:
            for event in s.detect_device.read():
                if event.type == ecodes.EV_ABS:
                    if s.detect_is_mt:
                        if event.code == ecodes.ABS_MT_SLOT:
                            s._cur_slot = event.value
                        elif event.code == ecodes.ABS_MT_POSITION_X:
                            s._slot_x[s._cur_slot] = event.value
                            s._dirty_slots.add(s._cur_slot)
                        elif event.code == ecodes.ABS_MT_POSITION_Y:
                            s._slot_y[s._cur_slot] = event.value
                            s._dirty_slots.add(s._cur_slot)
                    else:
                        if event.code == ecodes.ABS_X:
                            s._st_x = event.value
                        elif event.code == ecodes.ABS_Y:
                            s._st_y = event.value
                elif event.type == ecodes.EV_SYN and event.code == ecodes.SYN_REPORT:
                    reported = []
                    if s.detect_is_mt:
                        for sid in sorted(s._dirty_slots):
                            sx, sy = s._slot_x.get(sid), s._slot_y.get(sid)
                            if sx is not None and sy is not None:
                                reported.append((sid, sx, sy))
                        s._dirty_slots.clear()
                    elif s._st_x is not None and s._st_y is not None:
                        reported.append((0, s._st_x, s._st_y))

                    ev_ts = time.time()
                    t_str = time.strftime("%H:%M:%S", time.localtime(ev_ts))
                    for sid, cur_x, cur_y in reported:
                        bx, by = (cur_x // 5) * 5, (cur_y // 5) * 5
                        if (bx, by) not in s.detect_spot_stats:
                            s.detect_spot_stats[(bx, by)] = {
                                'hits': 0, 'first_ts': ev_ts, 'last_ts': ev_ts,
                                'last_raw': (cur_x, cur_y), 'stationary_hits': 0, 'moving_hits': 0,
                            }
                        st = s.detect_spot_stats[(bx, by)]
                        st['hits'] += 1
                        st['last_ts'] = ev_ts
                        st['last_raw'] = (cur_x, cur_y)
                        prev = s._last_slot_pos.get(sid)
                        if prev is not None and (ev_ts - prev[2]) <= 0.35:
                            dist = math.hypot(cur_x - prev[0], cur_y - prev[1])
                            if dist <= 15:
                                st['stationary_hits'] += 1
                            else:
                                st['moving_hits'] += 1
                        else:
                            st['stationary_hits'] += 1
                        s._last_slot_pos[sid] = (cur_x, cur_y, ev_ts)
                        s.detect_total_hits += 1
                        px, py = to_pct(cur_x, xmin, xmax), to_pct(cur_y, ymin, ymax)
                        s.detect_recent_events.append(
                            f"[{t_str}] Slot {sid} -> ({cur_x:5d}, {cur_y:5d}) [{px:5.1f}%, {py:5.1f}%] (spot hits: {st['hits']})"
                        )
        except BlockingIOError:
            pass
        except OSError as e:
            self.stop_detect()
            s.set_toast(f"Device read stopped: {e}", is_err=True)

    # --- Calibrate lifecycle ---
    def _cal_input_source_info(self):
        s = self.state
        if s.touchscreens:
            target = (s.device_arg or s.configured_device or "").lower()
            for item in s.touchscreens:
                d = item["device"]
                if target and (target in d.name.lower() or target in d.path.lower()):
                    return f"{d.name} ({d.path}) [Physical]"
            d = s.touchscreens[0]["device"]
            return f"{d.name} ({d.path}) [Physical]"
        if s.configured_device:
            return f"{s.configured_device} [Configured]"
        return "None accessible (run with sudo)"

    def start_calibrate(self):
        s = self.state
        was_active = (s.service_status.get("active") == "active")
        paused_here = False
        if was_active and s.is_root:
            ok, _ = control_service("stop")
            if ok:
                paused_here = True
                s.cal_paused_service = True
                s.service_status = get_service_status()

        try:
            dev = find_target_device(s.device_arg or s.configured_device, from_config=(s.device_arg is None), quiet=True)
            caps = dev.capabilities()
            abs_codes = [c[0] if isinstance(c, tuple) else c for c in caps.get(ecodes.EV_ABS, [])]
            is_mt = ecodes.ABS_MT_POSITION_X in abs_codes
            grab_device_safely(
                dev, context="calibrate",
                is_service_active=(s.service_status.get("active") == "active")
            )
        except Exception as e:
            if paused_here:
                control_service("start")
                s.cal_paused_service = False
                s.service_status = get_service_status()
            s.set_toast(str(e), is_err=True, ttl=6.0)
            return

        s.cal_device = dev
        s.cal_is_mt = is_mt
        s.cal_bounds = get_axis_ranges(dev, is_mt)
        s.cal_points = []
        s.cal_live_xy = None
        s.cal_cur_x = s.cal_cur_y = s.cal_last_x = s.cal_last_y = None
        s.cal_is_down = False
        s.cal_zone = None
        s.cal_phase = "step1"

    def _resume_paused_service_for_cal(self):
        s = self.state
        if s.cal_paused_service:
            control_service("start")
            s.cal_paused_service = False
            s.service_status = get_service_status()

    def cancel_calibrate(self):
        s = self.state
        if s.cal_device is not None:
            try:
                s.cal_device.ungrab()
            except Exception:
                pass
            s.cal_device = None
        self._resume_paused_service_for_cal()
        s.cal_phase = "idle"

    def poll_calibrate_events(self):
        s = self.state
        if s.cal_phase not in ("step1", "step2") or s.cal_device is None:
            return
        rlist, _, _ = select.select([s.cal_device.fd], [], [], 0.02)
        if not rlist:
            return
        try:
            for event in s.cal_device.read():
                if event.type == ecodes.EV_ABS:
                    if (s.cal_is_mt and event.code == ecodes.ABS_MT_POSITION_X) or (not s.cal_is_mt and event.code == ecodes.ABS_X):
                        s.cal_cur_x = event.value
                    elif (s.cal_is_mt and event.code == ecodes.ABS_MT_POSITION_Y) or (not s.cal_is_mt and event.code == ecodes.ABS_Y):
                        s.cal_cur_y = event.value
                    elif s.cal_is_mt and event.code == ecodes.ABS_MT_TRACKING_ID:
                        if event.value != -1:
                            s.cal_is_down = True
                        else:
                            if s.cal_is_down and s.cal_last_x is not None and s.cal_last_y is not None:
                                self._record_cal_point()
                                return
                            s.cal_is_down = False
                elif event.type == ecodes.EV_KEY and event.code == ecodes.BTN_TOUCH:
                    if event.value == 1:
                        s.cal_is_down = True
                    elif event.value == 0:
                        if s.cal_is_down and s.cal_last_x is not None and s.cal_last_y is not None:
                            self._record_cal_point()
                            return
                        s.cal_is_down = False
                elif event.type == ecodes.EV_ABS and event.code in (ecodes.ABS_MT_PRESSURE, ecodes.ABS_PRESSURE):
                    s.cal_cur_pressure = event.value
                elif event.type == ecodes.EV_SYN and event.code == ecodes.SYN_REPORT:
                    if s.cal_is_down and s.cal_cur_x is not None and s.cal_cur_y is not None:
                        s.cal_last_x = s.cal_cur_x
                        s.cal_last_y = s.cal_cur_y
                        s.cal_live_xy = (s.cal_cur_x, s.cal_cur_y)
                        s.cal_live_pressure = s.cal_cur_pressure
        except BlockingIOError:
            pass
        except OSError as e:
            self.cancel_calibrate()
            s.set_toast(f"Calibration error: {e}", is_err=True)

    def _record_cal_point(self):
        s = self.state
        s.cal_points.append((s.cal_last_x, s.cal_last_y))
        s.cal_is_down = False
        s.cal_cur_x = s.cal_cur_y = s.cal_last_x = s.cal_last_y = None
        if len(s.cal_points) == 1:
            s.cal_phase = "step2"
            return

        s.cal_zone = s.build_cal_zone(s.cal_points[0], s.cal_points[1], s.cal_bounds)
        dev = s.cal_device
        if dev is not None:
            try:
                dev.ungrab()
            except Exception:
                pass
            s.cal_device = None
        self._resume_paused_service_for_cal()
        s.cal_phase = "preview"

    # --- Drawing ---
    def render(self):
        self.stdscr.erase()
        h, w = self.stdscr.getmaxyx()
        if h < 18 or w < 64:
            _safe_addstr(self.stdscr, 1, 2, f"Terminal too small ({w}x{h}). Resize to at least 64x18.", curses.color_pair(3))
            self.stdscr.refresh()
            return

        self._draw_header(w)
        content_y = 2
        content_h = h - 4

        if self.state.active_tab == 1:
            self._draw_dashboard(content_y, 0, content_h, w)
        elif self.state.active_tab == 2:
            self._draw_detect(content_y, 0, content_h, w)
        elif self.state.active_tab == 3:
            self._draw_zones(content_y, 0, content_h, w)
        elif self.state.active_tab == 4:
            self._draw_calibrate(content_y, 0, content_h, w)
        elif self.state.active_tab == 5:
            self._draw_service(content_y, 0, content_h, w)

        self._draw_footer(h, w)
        if self.state.modal:
            self._draw_modal(h, w)
        self.stdscr.refresh()

    def _draw_header(self, w):
        s = self.state
        _safe_addstr(self.stdscr, 0, 0, " " * w, curses.color_pair(8))
        _safe_addstr(self.stdscr, 0, 1, "tdf", curses.color_pair(8) | curses.A_BOLD)
        _safe_addstr(self.stdscr, 0, 5, "Touchscreen Deadzone Filter", curses.color_pair(8))

        svc = s.service_status
        svc_lbl = "ACTIVE" if svc["active"] == "active" else (svc["active"].upper() if svc["installed"] else "NO-SVC")
        priv_lbl = "ROOT" if s.is_root else "READ-ONLY"
        mode_lbl = "BYPASSED" if (s.daemon_stats and s.daemon_stats.get("bypass_active")) else ("STRICT" if s.strict_deadzone else "PASS-THROUGH")
        right = f" {mode_lbl} │ SVC:{svc_lbl} │ {priv_lbl} "
        _safe_addstr(self.stdscr, 0, max(35, w - len(right)), right, curses.color_pair(8) | curses.A_BOLD)

        cx = 1
        s._last_layout["tab_boxes"] = []
        for num, name in TABS:
            is_act = (int(num) == s.active_tab)
            lbl = f" [{num}] {name} "
            attr = curses.color_pair(7) | curses.A_BOLD if is_act else curses.color_pair(1)
            _safe_addstr(self.stdscr, 1, cx, lbl, attr)
            s._last_layout["tab_boxes"].append((int(num), cx, cx + len(lbl)))
            cx += len(lbl) + 1

    def _draw_footer(self, h, w):
        s = self.state
        if s.toast_msg and time.time() < s.toast_until:
            attr = curses.color_pair(4) | curses.A_BOLD if s.toast_is_err else curses.color_pair(2) | curses.A_BOLD
            _safe_addstr(self.stdscr, h - 2, 1, f" {s.toast_msg} ", attr)

        if s.active_tab == 1:
            pairs = [
                ("1-5", "Tabs", True), ("Up/Dn", "Scroll", True), ("w", "Focus", True),
                ("D", "Detect", False), ("C", "Cal", False), ("G", "Grid", False),
                ("P", "Bypass", False), ("R", "Restart", False), ("?", "Help", True), ("q", "Quit", True),
            ]
        elif s.active_tab == 2:
            if s.detect_phase == "review":
                pairs = [
                    ("Up/Dn", "Move", True), ("Space", "Toggle", False), ("g", "GhostsOnly", False),
                    ("[ ]", "MinHits", False), ("a/n", "All/None", False), ("s", "Save", False),
                    ("Esc", "Discard", True), ("?", "Help", True), ("q", "Quit", True),
                ]
            else:
                pairs = [
                    ("1-5", "Tabs", True), ("Space", "Start/Stop", False), ("Up/Dn", "Scroll", True),
                    ("-/+", "Delay", False), ("[ ]", "MinHits", False), ("v", "Target", False),
                    ("g", "GhostsOnly", False), ("s", "Save", False), ("?", "Help", True), ("q", "Quit", True),
                ]
        elif s.active_tab == 3:
            if s.zone_editing:
                pairs = [
                    ("Arrows/hjkl", "Move(1%)", False), ("HJKL/f", "Fine(0.25%)", True),
                    ("+/-", "Resize", False), ("Enter", "Save", False), ("Esc", "Revert", True),
                    ("?", "Help", True), ("q", "Quit", True),
                ]
            else:
                pairs = [
                    ("1-5", "Tabs", True), ("Up/Dn", "Move", True), ("/", "Filter", False),
                    ("Spc", "Mark", False), ("+", "Add", False), ("e", "Edit", False),
                    ("m", "Merge", False), ("c", "Cond", False), ("p", "Prof", False),
                    ("d", "Del", False), ("X", "Clear", False), ("t", "Mode", False),
                    ("?", "Help", True), ("q", "Quit", True),
                ]
        elif s.active_tab == 4:
            pairs = [
                ("1-5", "Tabs", True), ("Enter", "Start/Save", False), ("-/+", "Pad%", False),
                ("r", "Redo", False), ("Esc", "Cancel", True), ("?", "Help", True), ("q", "Quit", True),
            ]
        else:
            pairs = [
                ("1-5", "Tabs", True), ("Up/Dn", "Scroll", True), ("w", "Focus", True),
                ("a", "AllDevs", False), ("/", "Filter", False), ("e", "UseDev", False),
                ("i", "Install", False), ("h", "Reload", False), ("p", "Bypass", False),
                ("g", "Grid", False), ("?", "Help", True), ("q", "Quit", True),
            ]

        base_attr = curses.color_pair(10)
        key_cyan = curses.color_pair(11) | curses.A_BOLD
        key_yellow = curses.color_pair(12) | curses.A_BOLD
        _safe_addstr(self.stdscr, h - 1, 0, " " * w, base_attr)
        cx = 1
        for key, lbl, is_nav in pairs:
            token_len = len(key) + 1 + len(lbl) + 2
            if cx + token_len > w:
                break
            _safe_addstr(self.stdscr, h - 1, cx, key, key_yellow if is_nav else key_cyan)
            cx += len(key)
            _safe_addstr(self.stdscr, h - 1, cx, f":{lbl}  ", base_attr)
            cx += len(lbl) + 3

    def _draw_dashboard(self, y, x, h, w):
        s = self.state
        top_h = max(14, min(16, h // 2)) if h >= 20 else max(11, h - 6)
        bot_h = max(6, h - top_h)
        left_w = max(40, w // 2)
        right_w = w - left_w

        # Top-Left: System & Device
        _draw_box(self.stdscr, y, x, top_h, left_w, title="System & Device", border_attr=curses.color_pair(1))
        vdev_str = f"ACTIVE ({s.virtual_dev.path})" if s.virtual_dev else "Not active"
        svc = s.service_status
        if not svc["installed"]:
            svc_str = "Not installed"
        else:
            pid_s = f" · PID {svc['pid']}" if svc.get("pid") else ""
            svc_str = f"{svc['active']} ({svc['enabled']}){pid_s}"
        mode_str = "Strict (drop on enter)" if s.strict_deadzone else "Pass-through (default)"
        xmin, xmax, ymin, ymax = s.bounds
        caps = s.hw_caps
        if caps:
            p_lbl = "Yes" if caps["has_pressure"] else "No"
            m_lbl = "Yes" if caps["has_touch_major"] else "No"
            hw_str = f"{caps['protocol']} ({caps['max_slots']} slots)"
            sens_str = f"Pressure: {p_lbl}  |  Touch Size: {m_lbl}"
        else:
            hw_str = "Run sudo tdf to read capabilities"
            sens_str = "Pressure: ?  |  Touch Size: ?"
        cov = s.coverage
        cov_str = f"{cov['blocked_pct']:.1f}% blocked ({cov['circle_count']}C/{cov['rect_count']}R/{cov['allow_count']}A)"
        ds = s.daemon_stats
        if ds and ds.get("active"):
            byp = " [BYPASSED!]" if ds.get("bypass_active") else ""
            last_b = time.strftime("%H:%M:%S", time.localtime(ds["last_blocked_at"])) if ds.get("last_blocked_at") else "none"
            tel_str = f"Blocked: {ds.get('blocked_count', 0)} | Passed: {ds.get('passed_count', 0)} | Last Block: {last_b}{byp}"
            tel_col = 3 if ds.get("bypass_active") else 2
        else:
            tel_str = "Daemon telemetry unavailable (service inactive)"
            tel_col = 3
        disp_str = format_display_specs(s.display_info)
        daemon_str = format_daemon_telemetry(s.daemon_stats, s.daemon_proc)
        daemon_active = bool(s.daemon_stats and s.daemon_stats.get("active"))
        lines = [
            ("Device:  ", s.active_device_label() + (f" [STALE CFG]" if s.stale_msg else ""), 3 if s.stale_msg else 0),
            ("Display: ", disp_str, 0),
            ("Proto:   ", hw_str, 0),
            ("Sensors: ", sens_str, 2 if (caps and (caps["has_pressure"] or caps["has_touch_major"])) else 3),
            ("Virtual: ", vdev_str, 2 if s.virtual_dev else 3),
            ("Service: ", svc_str, 2 if svc["active"] == "active" else 3),
            ("Daemon:  ", daemon_str, 2 if daemon_active else 3),
            ("Live:    ", tel_str, tel_col),
            ("Mode:    ", mode_str, 3 if s.strict_deadzone else 2),
            ("Covered: ", cov_str, 0),
            ("Config:  ", f"{s.config_path} ({len(s.zones)} zones)", 0),
            ("Bounds:  ", f"X=[{xmin}..{xmax}] Y=[{ymin}..{ymax}]", 0),
        ]
        for idx, (lbl, val, pair) in enumerate(lines):
            if idx + 1 >= top_h - 1:
                break
            _safe_addstr(self.stdscr, y + 1 + idx, x + 2, lbl, curses.A_BOLD)
            _safe_addstr(self.stdscr, y + 1 + idx, x + 11, val[: left_w - 13], curses.color_pair(pair))

        # Top-Right: Visual Screen Grid
        _draw_box(self.stdscr, y, x + left_w, top_h, right_w, title="Visual Screen Map", border_attr=curses.color_pair(1))
        _draw_curses_grid(
            self.stdscr, y + 1, x + left_w + 2, top_h - 2, right_w - 4,
            s.bounds, zones=s.zones, display_info=s.display_info,
        )

        # Bottom-Left: Scrollable Saved Zones
        subsumed_map = find_subsumed_zones(s.zones)
        z_focus = (s.dash_focus == "zones")
        z_vis = max(1, bot_h - 2)
        s.dash_zone_scroll = s.clamp_scroll(s.dash_zone_scroll, s.dash_zone_scroll, len(s.zones), z_vis)
        z_pos = f" [{s.dash_zone_scroll+1}-{min(len(s.zones), s.dash_zone_scroll+z_vis)}/{len(s.zones)}]" if len(s.zones) > z_vis else ""
        _draw_box(
            self.stdscr, y + top_h, x, bot_h, left_w,
            title=f"Saved Deadzones ({len(s.zones)}){z_pos}",
            border_attr=curses.color_pair(1) | (curses.A_BOLD if z_focus else curses.A_DIM),
            footer="w:Focus" if not z_focus else "Focused · Up/Dn/PgUpDn:Scroll",
        )
        if not s.zones:
            _safe_addstr(self.stdscr, y + top_h + 2, x + 3, "No deadzones saved yet. Press [D] to Detect or [C] to Calibrate.", curses.A_DIM)
        else:
            for r_i, idx in enumerate(range(s.dash_zone_scroll, min(len(s.zones), s.dash_zone_scroll + z_vis))):
                if idx in subsumed_map:
                    red_tag = f" [dup→#{subsumed_map[idx]}]" if left_w < 56 else f" [redundant → #{subsumed_map[idx]}]"
                else:
                    red_tag = ""
                attr = curses.color_pair(3) if idx in subsumed_map else 0
                row_txt = truncate_with_ellipsis(f"[{idx}] {format_zone(s.zones[idx], bounds=s.bounds)}{red_tag}", left_w - 5)
                _safe_addstr(self.stdscr, y + top_h + 1 + r_i, x + 2, row_txt, attr)
            _draw_scrollbar(self.stdscr, y + top_h + 1, x + left_w - 2, z_vis, len(s.zones), z_vis, s.dash_zone_scroll)

        # Bottom-Right: Scrollable Service Logs & Shortcuts
        l_focus = (s.dash_focus == "logs")
        l_vis = max(1, bot_h - 3)
        s.dash_log_vis = l_vis
        s.dash_log_scroll, s.dash_log_follow = s.sync_log_viewport(
            s.dash_log_scroll, s.dash_log_follow, len(s.logs), l_vis
        )
        vis_logs = s.logs[s.dash_log_scroll : s.dash_log_scroll + l_vis]
        log_inner_w = max(8, right_w - 5)
        max_log_len, s.dash_log_max_hscroll = compute_hscroll_bounds(vis_logs, log_inner_w)
        s.dash_log_hscroll = max(0, min(s.dash_log_hscroll, s.dash_log_max_hscroll))
        h_slider = build_hscrollbar_widget(max_log_len, log_inner_w, s.dash_log_hscroll)
        tail_lbl = "TAIL" if s.dash_log_follow else "PAUSED"
        l_pos = f" [{s.dash_log_scroll+1}-{min(len(s.logs), s.dash_log_scroll+l_vis)}/{len(s.logs)}]" if len(s.logs) > l_vis else ""
        if l_focus:
            l_foot = f"{h_slider} h/l:Pan · 0:Reset · Up/Dn:Scroll" if h_slider else "Focused · Up/Dn/End:Scroll"
        else:
            l_foot = f"{h_slider} w:Focus Logs" if h_slider else "w:Focus Logs"
        _draw_box(
            self.stdscr, y + top_h, x + left_w, bot_h, right_w,
            title=f"Service Logs [{tail_lbl}]{l_pos}",
            border_attr=curses.color_pair(1) | (curses.A_BOLD if l_focus else curses.A_DIM),
            footer=l_foot,
        )
        _safe_addstr(self.stdscr, y + top_h + 1, x + left_w + 2, "[D] Detect  [C] Calibrate  [G] Web Grid  [P] Bypass  [R] Restart", curses.color_pair(1) | curses.A_BOLD)
        for r_i, log_line in enumerate(vis_logs):
            _safe_addstr(
                self.stdscr, y + top_h + 2 + r_i, x + left_w + 2,
                slice_horizontal_log_line(log_line, s.dash_log_hscroll, log_inner_w),
                curses.A_DIM,
            )
        _draw_scrollbar(self.stdscr, y + top_h + 2, x + w - 2, l_vis, len(s.logs), l_vis, s.dash_log_scroll)
        s._last_layout["dash"] = {"top_h": top_h, "left_w": left_w}

    def _draw_detect(self, y, x, h, w):
        s = self.state
        if s.detect_phase == "review":
            self._draw_detect_review(y, x, h, w)
            return

        top_h = max(10, min(14, h // 3))
        bot_h = max(5, min(8, h // 5))
        mid_h = max(5, h - top_h - bot_h)
        left_w = max(46, min(64, int(w * 0.44)))
        right_w = w - left_w

        # 1. General Stats
        _draw_box(self.stdscr, y, x, top_h, left_w, title="1. GENERAL STATS", border_attr=curses.color_pair(1))
        xmin, xmax, ymin, ymax = s.detect_bounds if s.detect_phase != "idle" else s.bounds
        elapsed = (time.time() - s.detect_start_ts) if s.detect_phase == "capturing" else 0.0
        mins, secs = divmod(int(elapsed), 60)
        rate = s.detect_total_hits / max(0.1, elapsed) if elapsed > 0 else 0.0
        if rate > s.detect_peak_rate:
            s.detect_peak_rate = rate
        target_lbl = "Auto (Virtual if active)" if s.detect_use_virtual else "Raw Physical"

        if s.detect_phase == "countdown":
            rem = max(0.0, s.detect_countdown_end - time.time())
            status_txt, status_c = f"HANDS OFF SCREEN! Starting in {rem:.1f}s...", 3
        elif s.detect_phase == "capturing":
            status_txt, status_c = "CAPTURING LIVE (Space/q to stop)", 2
        elif s.detect_status_msg and time.time() < s.detect_status_until:
            status_txt, status_c = f"IDLE — {s.detect_status_msg}", 2 if s.detect_ghosts_only else 1
        else:
            status_txt, status_c = "IDLE — Press [Space] or [Enter] to start", 1

        coord_counts = {k: v['hits'] for k, v in s.detect_spot_stats.items()}
        live_clusters = cluster_hits(coord_counts, merge_dist=60, min_hits=s.detect_min_hits) if coord_counts else []
        top_str = "(none)"
        if s.detect_spot_stats:
            top_pt, top_st = max(s.detect_spot_stats.items(), key=lambda kv: kv[1]['hits'])
            tx, ty = top_st['last_raw']
            top_str = f"({tx},{ty}) [{to_pct(tx,xmin,xmax)}%,{to_pct(ty,ymin,ymax)}%] ({top_st['hits']}h)"

        filter_lbl = "Ghosts-only" if s.detect_ghosts_only else "All"
        cfg_txt = f"Delay: {s.detect_delay}s ([-/+])  |  MinHits: {s.detect_min_hits} ([ / ])  |  Filter: {filter_lbl}"
        dev_name = f"{s.detect_device.name} ({s.detect_device.path})" if s.detect_device else s.active_device_label()
        stats_rows = [
            ("Status:  ", status_txt, status_c),
            ("Device:  ", dev_name, 0),
            ("Target:  ", target_lbl + " ([v] toggle)", 0),
            ("Timer:   ", f"{mins:02d}:{secs:02d}  |  Rate: {rate:.1f}/s (peak {s.detect_peak_rate:.1f}/s)", 0),
            ("Hits:    ", f"{s.detect_total_hits} total  |  {len(s.detect_spot_stats)} spots  |  Clusters: {len(live_clusters)}", 0),
            ("Config:  ", cfg_txt, 2 if s.detect_ghosts_only else 0),
            ("Hotspot: ", top_str, 4 if s.detect_spot_stats else 0),
        ]
        for idx, (lbl, val, pair) in enumerate(stats_rows):
            if idx + 1 >= top_h - 1:
                break
            _safe_addstr(self.stdscr, y + 1 + idx, x + 2, lbl, curses.A_BOLD)
            _safe_addstr(self.stdscr, y + 1 + idx, x + 11, val[: left_w - 13], curses.color_pair(pair))

        # Top-Right: Live Heatmap (3-tier gradient overlaid on dimmed existing blocked zones)
        _draw_box(self.stdscr, y, x + left_w, top_h, right_w, title="LIVE SCREEN HEATMAP", border_attr=curses.color_pair(1))
        _draw_curses_grid(
            self.stdscr, y + 1, x + left_w + 2, top_h - 2, right_w - 4,
            (xmin, xmax, ymin, ymax), zones=s.zones, coord_counts=coord_counts,
            min_hits=s.detect_min_hits, heatmap_mode=True, display_info=s.display_info,
        )

        # 2. All Hit Spots & Stats (scrollable with scrollbar)
        sorted_spots = sorted(s.detect_spot_stats.items(), key=lambda kv: (kv[1]['hits'], kv[1]['last_ts']), reverse=True)
        max_rows = max(1, mid_h - 3)
        s.detect_spot_scroll = s.clamp_scroll(s.detect_spot_scroll, s.detect_spot_scroll, len(sorted_spots), max_rows)
        sp_pos = f" [{s.detect_spot_scroll+1}-{min(len(sorted_spots), s.detect_spot_scroll+max_rows)}/{len(sorted_spots)}]" if len(sorted_spots) > max_rows else ""
        _draw_box(
            self.stdscr, y + top_h, x, mid_h, w,
            title=f"2. ALL HIT SPOTS & STATS ({len(s.detect_spot_stats)}){sp_pos}",
            border_attr=curses.color_pair(1),
            footer="Up/Dn/PgUpDn:Scroll Spots" if len(sorted_spots) > max_rows else "",
        )
        if not sorted_spots:
            _safe_addstr(self.stdscr, y + top_h + 2, x + 3, "Waiting for touch events... (Leave screen untouched while capturing)", curses.A_DIM)
        else:
            _safe_addstr(self.stdscr, y + top_h + 1, x + 2, " #   Raw (X, Y)       Screen %         Hits   Share   Activity Bar       Span  Class     Status", curses.A_DIM)
            for row_i, idx in enumerate(range(s.detect_spot_scroll, min(len(sorted_spots), s.detect_spot_scroll + max_rows))):
                (bx, by), st = sorted_spots[idx]
                rx, ry = st['last_raw']
                px, py = to_pct(rx, xmin, xmax), to_pct(ry, ymin, ymax)
                share = (st['hits'] / max(1, s.detect_total_hits)) * 100.0
                filled = max(1 if st['hits'] > 0 else 0, int(round((share / 100.0) * 14)))
                bar = ("█" * filled) + ("░" * (14 - filled))
                span_s = max(0, int(round(st['last_ts'] - st['first_ts'])))
                b_cls = classify_spot_behavior(st)
                covered = evaluate_zones(s.zones, rx, ry)
                if covered:
                    status_lbl = "COVERED"
                    row_attr = curses.color_pair(2)
                elif st['hits'] >= s.detect_min_hits:
                    status_lbl = "HOTSPOT"
                    row_attr = curses.color_pair(4) | curses.A_BOLD if b_cls == "GHOST" else curses.color_pair(3)
                else:
                    status_lbl = f"< {s.detect_min_hits}"
                    row_attr = 0
                line = f" {idx+1:<2d}  ({rx:5d}, {ry:5d})   [{px:5.1f}%, {py:5.1f}%]   {st['hits']:4d}  {share:5.1f}%  [{bar}]  {span_s:3d}s  {b_cls:<7s}  {status_lbl}"
                _safe_addstr(self.stdscr, y + top_h + 2 + row_i, x + 2, line[: w - 5], row_attr)
            _draw_scrollbar(self.stdscr, y + top_h + 2, x + w - 2, max_rows, len(sorted_spots), max_rows, s.detect_spot_scroll)

        # 3. Live Events
        _draw_box(self.stdscr, y + top_h + mid_h, x, bot_h, w, title="3. LIVE EVENTS", border_attr=curses.color_pair(1))
        if not s.detect_recent_events:
            _safe_addstr(self.stdscr, y + top_h + mid_h + 1, x + 3, "(no live events yet)", curses.A_DIM)
        else:
            for idx, ev in enumerate(list(s.detect_recent_events)[-(bot_h - 2):]):
                _safe_addstr(self.stdscr, y + top_h + mid_h + 1 + idx, x + 2, ev[: w - 4])

    def _draw_detect_review(self, y, x, h, w):
        s = self.state
        left_w = max(46, int(w * 0.56))
        right_w = w - left_w
        n_c = len(s.detect_candidate_zones)
        max_rows = max(1, h - 2)
        s.detect_review_scroll = s.clamp_scroll(s.detect_cursor, s.detect_review_scroll, n_c, max_rows)
        pos_lbl = f" [{s.detect_cursor+1}/{n_c}]" if n_c else ""
        filter_lbl = "Ghosts-only" if s.detect_ghosts_only else "All"
        _draw_box(
            self.stdscr, y, x, h, left_w,
            title=f"Detected Clusters ({n_c} zones, MinHits>={s.detect_min_hits}, Filter:{filter_lbl}){pos_lbl}",
            border_attr=curses.color_pair(2) | curses.A_BOLD,
            footer=s.detect_status_msg if (s.detect_status_msg and time.time() < s.detect_status_until) else None,
        )
        if not s.detect_candidate_zones:
            _safe_addstr(self.stdscr, y + 2, x + 3, f"No clusters meet min-hits >= {s.detect_min_hits}. Press '[' to lower threshold.", curses.color_pair(3))
        else:
            for row_i, idx in enumerate(range(s.detect_review_scroll, min(n_c, s.detect_review_scroll + max_rows))):
                c = s.detect_clusters[idx]
                z = s.detect_candidate_zones[idx]
                cls_tag = classify_cluster_behavior(c, s.detect_spot_stats)
                already_cov = (find_duplicate_zone(z, s.zones) is not None) or any(is_zone_subsumed(z, ez) for ez in s.zones)
                cov_tag = " [covered]" if already_cov else ""
                checked = "[x]" if idx in s.detect_selected else "[ ]"
                line = f" {checked} Z{idx+1:2d} [{cls_tag:5s}]: {format_zone(z, bounds=s.detect_bounds)} ({c['hits']}h){cov_tag}"
                attr = curses.color_pair(7) | curses.A_BOLD if idx == s.detect_cursor else (curses.color_pair(2) if idx in s.detect_selected else 0)
                _safe_addstr(self.stdscr, y + 1 + row_i, x + 2, line[: left_w - 5], attr)
            _draw_scrollbar(self.stdscr, y + 1, x + left_w - 2, max_rows, n_c, max_rows, s.detect_review_scroll)

        _draw_box(self.stdscr, y, x + left_w, h, right_w, title="Cluster Map Preview", border_attr=curses.color_pair(1))
        hl = s.detect_candidate_zones[s.detect_cursor] if s.detect_candidate_zones else None
        picked = [s.detect_candidate_zones[i] for i in sorted(s.detect_selected)]
        _draw_curses_grid(
            self.stdscr, y + 1, x + left_w + 2, h - 2, right_w - 4,
            s.detect_bounds, zones=s.zones + picked, highlight_zone=hl,
            show_selected=True, display_info=s.display_info,
        )

    def _draw_zones(self, y, x, h, w):
        s = self.state
        left_w = max(44, int(w * 0.55))
        right_w = w - left_w
        mode = "STRICT" if s.strict_deadzone else "PASS-THROUGH"
        filtered = s.filtered_zones()
        n_f = len(filtered)
        max_rows = max(1, h - 2)
        if s.zone_cursor >= n_f:
            s.zone_cursor = max(0, n_f - 1)
        s.zone_scroll = s.clamp_scroll(s.zone_cursor, s.zone_scroll, n_f, max_rows)
        subsumed_map = find_subsumed_zones(s.zones)

        edit_lbl = " [EDITING]" if s.zone_editing else ""
        flt_lbl = f" · filter:'{s.zone_filter}'" if s.zone_filter else ""
        pos_lbl = f" [{s.zone_cursor+1}/{n_f}]" if n_f else ""
        _draw_box(
            self.stdscr, y, x, h, left_w,
            title=f"Saved Deadzones ({len(s.zones)}) [{mode}]{edit_lbl}{flt_lbl}{pos_lbl}",
            border_attr=(curses.color_pair(3) if s.zone_editing else curses.color_pair(1)) | curses.A_BOLD,
        )
        s._last_layout["zones"] = {"y": y, "left_w": left_w, "max_rows": max_rows}
        if not filtered:
            msg = f"No zones match '{s.zone_filter}' (Esc to clear)." if s.zone_filter else "No saved zones. Press '+' to add or [2] for Detect."
            _safe_addstr(self.stdscr, y + 2, x + 3, msg, curses.A_DIM)
        else:
            for row_i, vis_idx in enumerate(range(s.zone_scroll, min(n_f, s.zone_scroll + max_rows))):
                real_idx, z = filtered[vis_idx]
                mark = "[x]" if real_idx in s.zone_marked else "[ ]"
                red_tag = f" [redundant: covered by #{subsumed_map[real_idx]}]" if real_idx in subsumed_map else ""
                line = f" {mark} [{real_idx:2d}] {format_zone(z, bounds=s.bounds)}{red_tag}"
                if s.zone_editing and real_idx == s.zone_edit_index:
                    attr = curses.color_pair(3) | curses.A_BOLD
                elif vis_idx == s.zone_cursor:
                    attr = curses.color_pair(7) | curses.A_BOLD
                elif real_idx in s.zone_marked:
                    attr = curses.color_pair(4)
                elif real_idx in subsumed_map:
                    attr = curses.color_pair(3)
                else:
                    attr = 0
                _safe_addstr(self.stdscr, y + 1 + row_i, x + 2, line[: left_w - 5], attr)
            _draw_scrollbar(self.stdscr, y + 1, x + left_w - 2, max_rows, n_f, max_rows, s.zone_scroll)

        # Right pane: Interactive Screen Map (top) + Selected Zone Inspector Card (bottom)
        hl_pair = filtered[s.zone_cursor] if filtered and 0 <= s.zone_cursor < n_f else None
        hl_idx, hl = hl_pair if hl_pair else (None, None)
        det_h = 8 if h >= 18 else 0
        map_h = h - det_h
        _draw_box(self.stdscr, y, x + left_w, map_h, right_w, title="Interactive Screen Map", border_attr=curses.color_pair(1))
        _draw_curses_grid(
            self.stdscr, y + 1, x + left_w + 2, map_h - 2, right_w - 4,
            s.bounds, zones=s.zones, highlight_zone=hl, show_selected=True,
            display_info=s.display_info,
        )

        if det_h > 0:
            det_title = "Selected Zone Details [EDIT MODE]" if s.zone_editing else "Selected Zone Details"
            _draw_box(self.stdscr, y + map_h, x + left_w, det_h, right_w, title=det_title, border_attr=curses.color_pair(3 if s.zone_editing else 1))
            if hl is None:
                _safe_addstr(self.stdscr, y + map_h + 2, x + left_w + 2, "Select a zone to inspect details.", curses.A_DIM)
            else:
                z_cov = estimate_blocked_coverage([Deadzone(hl.x1, hl.y1, hl.x2, hl.y2)] if isinstance(hl, Deadzone) else [DeadzoneCircle(hl.cx, hl.cy, hl.radius)], s.bounds)["blocked_pct"]
                kind_str = "Allowlist Hole (clickable)" if getattr(hl, "allow", False) else ("Circular Micro-Deadzone" if isinstance(hl, DeadzoneCircle) else "Rectangular Deadzone")
                conds = []
                if getattr(hl, "min_pressure", None) is not None:
                    conds.append(f"pressure >= {hl.min_pressure}")
                if getattr(hl, "min_touch_major", None) is not None:
                    conds.append(f"size >= {hl.min_touch_major}")
                if getattr(hl, "max_duration", None) is not None:
                    conds.append(f"max hold <= {hl.max_duration}s")
                cond_str = ", ".join(conds) if conds else "Unconditional (always active)"
                coords_str = format_zone(hl, bounds=s.bounds)
                if hl.desc and coords_str.endswith(f" ({hl.desc})"):
                    coords_str = coords_str[: -len(f" ({hl.desc})")]
                digitizer_mm = s.hw_caps.get("phys_mm") if s.hw_caps else None
                real_sz = format_zone_real_size(hl, s.bounds, display_info=s.display_info, digitizer_mm=digitizer_mm)
                if real_sz:
                    det_lines = [
                        (f"Type:       {kind_str}", 0),
                        (f"Size:       {real_sz} | ~{z_cov:.1f}% of screen", 0),
                        (f"Coords:     {coords_str}", 0),
                        (f"Conditions: {cond_str}", 0),
                    ]
                else:
                    det_lines = [
                        (f"Type:       {kind_str}  |  Area: ~{z_cov:.1f}% of screen", 0),
                        (f"Coords:     {coords_str}", 0),
                        (f"Conditions: {cond_str}", 0),
                    ]
                if s.zone_editing:
                    step_lbl = "0.25% (FINE)" if s.zone_edit_fine else "1.0%"
                    det_lines.append((f"Editing:    Step={step_lbl} | Arrows/hjkl move | +/- resize | Enter save | Esc revert", curses.color_pair(3) | curses.A_BOLD))
                elif hl_idx in subsumed_map:
                    det_lines.append((f"Status:     [redundant: covered by #{subsumed_map[hl_idx]}]  (press [m] to merge)", curses.color_pair(3)))
                else:
                    det_lines.append((f"Label:      {hl.desc or '(none)'}", 0))
                for i, (dl, d_attr) in enumerate(det_lines[: det_h - 2]):
                    _safe_addstr(self.stdscr, y + map_h + 1 + i, x + left_w + 2, dl[: right_w - 4], d_attr)

    def _draw_calibrate(self, y, x, h, w):
        s = self.state
        top_h = 8 if h >= 20 else max(6, h // 3)
        bot_h = max(6, h - top_h)
        _draw_box(self.stdscr, y, x, top_h, w, title="Manual 2-Tap Calibration", border_attr=curses.color_pair(1) | curses.A_BOLD)
        xmin, xmax, ymin, ymax = s.cal_bounds if s.cal_phase != "idle" else s.bounds
        frac = s.cal_padding_pct / 100.0
        pad_x, pad_y = int(round((xmax - xmin) * frac)), int(round((ymax - ymin) * frac))
        p_txt = f" | P:{s.cal_live_pressure}" if s.cal_live_pressure is not None else ""
        src_info = self._cal_input_source_info()
        svc_active = (s.service_status.get("active") == "active")
        if s.cal_paused_service:
            filt_status = "PAUSED during capture (auto-resumes)"
        elif svc_active and s.is_root:
            filt_status = "Service active (pauses during capture)"
        elif svc_active:
            filt_status = "Service active (run sudo to auto-pause)"
        else:
            filt_status = "Inactive (raw physical digitizer)"

        if s.cal_phase == "idle":
            left_msgs = [
                "Tap 2 opposite corners when ghosts are quiet:",
                "  1. Tap & release TOP-LEFT corner",
                "  2. Tap & release BOTTOM-RIGHT corner",
                "",
                "Press [Enter] or [Space] to begin.",
            ]
        elif s.cal_phase == "step1":
            live = f"({s.cal_live_xy[0]}, {s.cal_live_xy[1]}) [{to_pct(s.cal_live_xy[0], xmin, xmax)}%, {to_pct(s.cal_live_xy[1], ymin, ymax)}%]{p_txt}" if s.cal_live_xy else "(waiting for touch)"
            left_msgs = [
                "STEP 1 OF 2: Tap TOP-LEFT corner, then lift...",
                f"Live finger: {live}",
                "Watch the yellow crosshair on the preview below.",
                "Press [Esc] to cancel.",
            ]
        elif s.cal_phase == "step2":
            p1 = s.cal_points[0]
            live = f"({s.cal_live_xy[0]}, {s.cal_live_xy[1]}) [{to_pct(s.cal_live_xy[0], xmin, xmax)}%, {to_pct(s.cal_live_xy[1], ymin, ymax)}%]{p_txt}" if s.cal_live_xy else "(waiting for touch)"
            left_msgs = [
                f"[✓] Point 1: {p1} [{to_pct(p1[0], xmin, xmax)}%, {to_pct(p1[1], ymin, ymax)}%]",
                "STEP 2 OF 2: Tap BOTTOM-RIGHT corner, then lift...",
                f"Live finger: {live}",
                "Press [Esc] to cancel.",
            ]
        else:
            left_msgs = [
                "[✓] Calibration Complete!",
                f"Zone: {format_zone(s.cal_zone, bounds=s.cal_bounds)}",
                "Press [s] or [Enter] to save & hot-reload.",
                "Press [r] to redo, [Esc] to discard.",
            ]

        right_msgs = [
            f"Input Source:  {src_info}",
            f"Filtering:     {filt_status}",
            f"Bounds:        X=[{xmin}..{xmax}], Y=[{ymin}..{ymax}]",
            f"Safety Pad:    {s.cal_padding_pct:.1f}% (±{pad_x} X, ±{pad_y} Y)  [-/+ 0.5%]",
        ]

        split_w = max(34, w // 2)
        left_inner = max(10, split_w - 4)
        right_inner = max(10, w - split_w - 4)
        max_rows = max(1, top_h - 2)
        for idx, line in enumerate(left_msgs[:max_rows]):
            attr = curses.color_pair(2) | curses.A_BOLD if "[✓]" in line else (curses.color_pair(3) | curses.A_BOLD if "STEP" in line else 0)
            _safe_addstr(self.stdscr, y + 1 + idx, x + 2, truncate_with_ellipsis(line, left_inner), attr)
        for idx, line in enumerate(right_msgs[:max_rows]):
            _safe_addstr(self.stdscr, y + 1 + idx, x + split_w + 1, truncate_with_ellipsis(line, right_inner), curses.A_DIM if idx == 2 else 0)

        _draw_box(self.stdscr, y + top_h, x, bot_h, w, title="Calibration Preview", border_attr=curses.color_pair(1))
        preview_zones = [s.cal_zone] if s.cal_zone else s.zones
        live_pt = s.cal_live_xy if s.cal_phase in ("step1", "step2") else None
        _draw_curses_grid(
            self.stdscr, y + top_h + 1, x + 2, bot_h - 2, w - 4,
            s.cal_bounds if s.cal_phase != "idle" else s.bounds,
            zones=preview_zones, highlight_zone=s.cal_zone, live_point=live_pt,
            display_info=s.display_info,
        )

    def _draw_service(self, y, x, h, w):
        s = self.state
        top_h = max(13, min(15, h // 2)) if h >= 20 else max(10, h - 6)
        bot_h = max(6, h - top_h)
        left_w = max(42, w // 2)
        right_w = w - left_w

        all_devs = s.filtered_devices()
        n_d = len(all_devs)
        if s.dev_cursor >= n_d:
            s.dev_cursor = max(0, n_d - 1)
        d_vis = max(1, top_h - 2)
        s.dev_scroll = s.clamp_scroll(s.dev_cursor, s.dev_scroll, n_d, d_vis)
        d_focus = (s.svc_focus == "devices")
        flt_d = f" · filter:'{s.dev_filter}'" if s.dev_filter else ""
        scope_d = "ALL" if s.show_all_devices else "TOUCH+VIRT"
        d_pos = f" [{s.dev_cursor+1}/{n_d}]" if n_d else ""
        _draw_box(
            self.stdscr, y, x, top_h, left_w,
            title=f"Input Devices ({n_d}) [{scope_d}]{flt_d}{d_pos}",
            border_attr=curses.color_pair(1) | (curses.A_BOLD if d_focus else curses.A_DIM),
            footer=None if d_focus else "w:Focus Devices",
        )
        s._last_layout["svc"] = {"top_h": top_h, "left_w": left_w, "d_vis": d_vis}
        if not all_devs:
            msg = f"No devices match '{s.dev_filter}'." if s.dev_filter else "No /dev/input devices readable. Run: sudo tdf"
            _safe_addstr(self.stdscr, y + 2, x + 2, msg, curses.color_pair(3))
        else:
            for r_i, idx in enumerate(range(s.dev_scroll, min(n_d, s.dev_scroll + d_vis))):
                item, is_ts = all_devs[idx]
                dev = item['device']
                cat = item.get('category', 'TOUCH' if is_ts else 'OTHER')
                tag = "[TOUCH]  " if cat == "TOUCH" else ("[VIRTUAL]" if cat == "VIRTUAL" else "[OTHER]  ")
                line = f" {tag} {dev.path}: {dev.name}"
                if idx == s.dev_cursor:
                    attr = curses.color_pair(7) | curses.A_BOLD
                elif cat == "TOUCH":
                    attr = curses.color_pair(2)
                elif cat == "VIRTUAL":
                    attr = curses.color_pair(3)
                else:
                    attr = curses.A_DIM
                _safe_addstr(self.stdscr, y + 1 + r_i, x + 2, line[: left_w - 5], attr)
            _draw_scrollbar(self.stdscr, y + 1, x + left_w - 2, d_vis, n_d, d_vis, s.dev_scroll)

        _draw_box(self.stdscr, y, x + left_w, top_h, right_w, title="Systemd Service & Selected Device", border_attr=curses.color_pair(1))
        svc = s.service_status
        pid_s = f" | PID {svc['pid']}" if svc.get("pid") else ""
        uptime_s = svc.get("uptime") or ("stopped" if svc.get("active") != "active" else "active")
        started_s = svc.get("since") or "-"
        grid_info = s.grid_url if s.grid_url else "Stopped (press [g] to start)"
        sel_info = "(none)"
        if all_devs and 0 <= s.dev_cursor < n_d:
            sel_item, sel_ts = all_devs[s.dev_cursor]
            sel_dev = sel_item['device']
            sel_cat = sel_item.get('category', 'TOUCH' if sel_ts else 'OTHER')
            if sel_cat == "TOUCH":
                try:
                    dc = get_device_capabilities_summary(sel_dev)
                    b = dc["bounds"]
                    sel_info = f"{sel_dev.name} | {dc['protocol']} | [{b[0]}..{b[1]}]x[{b[2]}..{b[3]}] | Pressure: {'Yes' if dc['has_pressure'] else 'No'}"
                except Exception:
                    sel_info = f"{sel_dev.name} ({sel_dev.path})"
            elif sel_cat == "VIRTUAL":
                sel_info = f"{sel_dev.name} (virtual output — non-selectable)"
            else:
                sel_info = f"{sel_dev.name} (non-touch device — non-selectable)"

        svc_lines = [
            f"Service Unit:   {SERVICE_PATH}",
            f"Status:         {'Installed' if svc['installed'] else 'Not installed'} | {svc['active']} ({svc['enabled']}){pid_s}",
            f"Uptime:         {uptime_s}  |  Started: {started_s}",
            f"Daemon:         {format_daemon_telemetry(s.daemon_stats, s.daemon_proc)}",
            f"Selected Dev:   {sel_info}",
            f"Web Grid Test:  {grid_info}",
            "",
            "[i] Install/Update Service     [r] Restart Service",
            "[h] Hot-Reload Config (SIGHUP) [p] Toggle Bypass (SIGUSR1)",
            "[x] Stop Service               [u] Uninstall Service",
            "[g] Web Grid & Zone Editor     [e] Use Selected Device",
        ]
        for idx, line in enumerate(svc_lines[: max(1, top_h - 2)]):
            _safe_addstr(self.stdscr, y + 1 + idx, x + left_w + 2, line[: right_w - 4])

        l_focus = (s.svc_focus == "logs")
        l_vis = max(1, bot_h - 2)
        s.svc_log_vis = l_vis
        s.svc_log_scroll, s.svc_log_follow = s.sync_log_viewport(
            s.svc_log_scroll, s.svc_log_follow, len(s.logs), l_vis
        )
        vis_logs = s.logs[s.svc_log_scroll : s.svc_log_scroll + l_vis]
        log_inner_w = max(8, w - 5)
        max_log_len, s.svc_log_max_hscroll = compute_hscroll_bounds(vis_logs, log_inner_w)
        s.svc_log_hscroll = max(0, min(s.svc_log_hscroll, s.svc_log_max_hscroll))
        h_slider = build_hscrollbar_widget(max_log_len, log_inner_w, s.svc_log_hscroll)
        tail_lbl = "TAIL" if s.svc_log_follow else "PAUSED"
        l_pos = f" [{s.svc_log_scroll+1}-{min(len(s.logs), s.svc_log_scroll+l_vis)}/{len(s.logs)}]" if len(s.logs) > l_vis else ""
        if l_focus:
            l_foot = f"{h_slider} h/l:Pan · 0:Reset · Up/Dn/End:Scroll" if h_slider else "Focused · Up/Dn/PgUpDn/Home/End:Scroll"
        else:
            l_foot = f"{h_slider} w:Focus Logs" if h_slider else "w:Focus Logs"
        _draw_box(
            self.stdscr, y + top_h, x, bot_h, w,
            title=f"Systemd Journal Logs (touchscreen-deadzone.service) [{tail_lbl}]{l_pos}",
            border_attr=curses.color_pair(1) | (curses.A_BOLD if l_focus else curses.A_DIM),
            footer=l_foot,
        )
        for r_i, line in enumerate(vis_logs):
            _safe_addstr(
                self.stdscr, y + top_h + 1 + r_i, x + 2,
                slice_horizontal_log_line(line, s.svc_log_hscroll, log_inner_w),
                curses.A_DIM,
            )
        _draw_scrollbar(self.stdscr, y + top_h + 1, x + w - 2, l_vis, len(s.logs), l_vis, s.svc_log_scroll)

    def _draw_modal(self, h, w):
        m = self.state.modal
        if m == "help":
            wrapped, bw, bh = layout_help_modal(build_help_modal_lines(), h, w)
            inner_h = max(1, bh - 2)
            max_scroll = max(0, len(wrapped) - inner_h)
            self.state.help_scroll = max(0, min(self.state.help_scroll, max_scroll))
            by, bx = max(1, (h - bh) // 2), max(1, (w - bw) // 2)
            foot = "Up/Dn:Scroll · Any key:Close" if max_scroll > 0 else "Press any key to close"
            _draw_box(self.stdscr, by, bx, bh, bw, title="tdf Keyboard Reference", border_attr=curses.color_pair(1), footer=foot)
            for idx, line in enumerate(wrapped[self.state.help_scroll : self.state.help_scroll + inner_h]):
                is_hdr = line.endswith(":") and not line.startswith(" ")
                attr = curses.color_pair(1) | curses.A_BOLD if is_hdr else 0
                _safe_addstr(self.stdscr, by + 1 + idx, bx + 2, line[: bw - 4], attr)
            if max_scroll > 0:
                _draw_scrollbar(self.stdscr, by + 1, bx + bw - 2, inner_h, len(wrapped), inner_h, self.state.help_scroll)
        elif m in ("confirm_clear", "confirm_uninstall"):
            msg = "Clear ALL saved deadzones? [y/N]" if m == "confirm_clear" else "Uninstall systemd service? [y/N]"
            bw, bh = min(w - 4, len(msg) + 10), 5
            by, bx = max(1, (h - bh) // 2), max(1, (w - bw) // 2)
            _draw_box(self.stdscr, by, bx, bh, bw, title="Confirm Action", border_attr=curses.color_pair(4))
            _safe_addstr(self.stdscr, by + 2, bx + 3, msg, curses.color_pair(3) | curses.A_BOLD)

    def handle_key(self, ch):
        s = self.state
        if ch == -1:
            return
        if ch == curses.KEY_RESIZE:
            return

        if s.modal == "help":
            delta = self._scroll_delta_from_key(ch, page=6)
            if delta is not None:
                s.help_scroll = max(0, s.help_scroll + delta)
                return
            s.modal = None
            s.help_scroll = 0
            return
        if s.modal == "confirm_clear":
            s.modal = None
            if ch in (ord("y"), ord("Y")):
                s.delete_zones(list(range(len(s.zones))))
            return
        if s.modal == "confirm_uninstall":
            s.modal = None
            if ch in (ord("y"), ord("Y")):
                try:
                    uninstall_service()
                    s.refresh(include_logs=True)
                    s.set_toast("Service uninstalled.")
                except SystemExit:
                    s.set_toast("Root required to uninstall service.", is_err=True)
            return

        if s.active_tab == 3 and s.zone_editing:
            if ch == curses.KEY_MOUSE:
                return
            self._handle_zones_key(ch)
            return

        # Global quit / cancel while capturing
        if ch in (ord("q"), ord("Q")):
            if s.detect_phase in ("countdown", "capturing"):
                self.stop_detect()
                return
            if s.cal_phase in ("step1", "step2"):
                self.cancel_calibrate()
                return
            self.running = False
            return

        if ch == ord("?"):
            s.modal = "help"
            return

        # Don't allow tab-switching while holding exclusive grab during active capture
        is_grabbing = s.detect_phase in ("countdown", "capturing") or s.cal_phase in ("step1", "step2")
        if not is_grabbing:
            if ch in (ord("1"), ord("2"), ord("3"), ord("4"), ord("5")):
                s.active_tab = int(chr(ch))
                if s.active_tab in (1, 5):
                    s.refresh(include_logs=True)
                return
            if ch in (9, curses.KEY_RIGHT):  # Tab or Right Arrow
                s.active_tab = (s.active_tab % 5) + 1
                if s.active_tab in (1, 5):
                    s.refresh(include_logs=True)
                return
            if ch in (curses.KEY_BTAB, curses.KEY_LEFT):  # Shift+Tab or Left Arrow
                s.active_tab = ((s.active_tab - 2) % 5) + 1
                if s.active_tab in (1, 5):
                    s.refresh(include_logs=True)
                return

        if ch == curses.KEY_MOUSE:
            self._handle_mouse()
            return

        if s.active_tab == 1:
            self._handle_dashboard_key(ch)
        elif s.active_tab == 2:
            self._handle_detect_key(ch)
        elif s.active_tab == 3:
            self._handle_zones_key(ch)
        elif s.active_tab == 4:
            self._handle_calibrate_key(ch)
        elif s.active_tab == 5:
            self._handle_service_key(ch)

    def _scroll_delta_from_key(self, ch, page=8):
        if ch in (curses.KEY_UP, ord("k")):
            return -1
        if ch in (curses.KEY_DOWN, ord("j")):
            return 1
        if ch == curses.KEY_PPAGE:
            return -page
        if ch == curses.KEY_NPAGE:
            return page
        if ch == curses.KEY_HOME:
            return -10**6
        if ch == curses.KEY_END:
            return 10**6
        return None

    def _handle_dashboard_key(self, ch):
        s = self.state
        if ch in (ord("w"), ord("W")):
            s.dash_focus = "logs" if s.dash_focus == "zones" else "zones"
            return
        if s.dash_focus == "logs":
            if ch in (ord("h"), ord("H"), ord("<"), getattr(curses, "KEY_SLEFT", -1)):
                s.dash_log_hscroll = max(0, s.dash_log_hscroll - 4)
                return
            if ch in (ord("l"), ord("L"), ord(">"), getattr(curses, "KEY_SRIGHT", -1)):
                s.dash_log_hscroll = min(s.dash_log_max_hscroll, s.dash_log_hscroll + 4)
                return
            if ch == ord("0"):
                s.dash_log_hscroll = 0
                return
        delta = self._scroll_delta_from_key(ch)
        if delta is not None:
            if s.dash_focus == "logs":
                s.dash_log_scroll, s.dash_log_follow = s.update_log_scroll(
                    s.dash_log_scroll, s.dash_log_follow, delta, len(s.logs), s.dash_log_vis
                )
            else:
                s.dash_zone_scroll = max(0, s.dash_zone_scroll + delta)
            return
        if ch in (ord("d"), ord("D")):
            s.active_tab = 2
            self.start_detect()
        elif ch in (ord("c"), ord("C")):
            s.active_tab = 4
            self.start_calibrate()
        elif ch in (ord("g"), ord("G")):
            self._toggle_grid_server()
        elif ch in (ord("r"), ord("R")):
            ok, msg = control_service("restart")
            s.refresh(include_logs=True)
            s.set_toast(msg, is_err=not ok)
        elif ch in (ord("m"), ord("M")):
            s.toggle_strict_mode()
        elif ch in (ord("p"), ord("P")):
            ok, msg = signal_service("USR1")
            s.refresh(include_logs=True)
            s.set_toast("Toggled filter bypass (SIGUSR1)" if ok else msg, is_err=not ok)

    def _handle_detect_key(self, ch):
        s = self.state
        if s.detect_phase in ("countdown", "capturing"):
            delta = self._scroll_delta_from_key(ch)
            if delta is not None:
                s.detect_spot_scroll = max(0, s.detect_spot_scroll + delta)
                return
            if ch in (ord(" "), 27, 10, 13, curses.KEY_ENTER):
                self.stop_detect()
            elif ch == ord("["):
                s.detect_min_hits = max(1, s.detect_min_hits - 1)
            elif ch == ord("]"):
                s.detect_min_hits += 1
            elif ch in (ord("g"), ord("G")):
                s.toggle_detect_ghosts_only()
            return

        if s.detect_phase == "idle":
            delta = self._scroll_delta_from_key(ch)
            if delta is not None:
                s.detect_spot_scroll = max(0, s.detect_spot_scroll + delta)
                return
            if ch in (ord(" "), 10, 13, curses.KEY_ENTER):
                self.start_detect()
            elif ch in (ord("-"), ord("_")):
                s.detect_delay = max(0, s.detect_delay - 1)
            elif ch in (ord("+"), ord("=")):
                s.detect_delay += 1
            elif ch == ord("["):
                s.detect_min_hits = max(1, s.detect_min_hits - 1)
            elif ch == ord("]"):
                s.detect_min_hits += 1
            elif ch in (ord("v"), ord("V")):
                s.detect_use_virtual = not s.detect_use_virtual
            elif ch in (ord("g"), ord("G")):
                s.toggle_detect_ghosts_only()
            return

        if s.detect_phase == "review":
            n = len(s.detect_candidate_zones)
            delta = self._scroll_delta_from_key(ch)
            if delta is not None and n > 0:
                if abs(delta) >= 10**5:
                    s.detect_cursor = 0 if delta < 0 else n - 1
                elif abs(delta) > 1:
                    s.detect_cursor = max(0, min(n - 1, s.detect_cursor + delta))
                else:
                    s.detect_cursor = (s.detect_cursor + delta) % n
            elif ch == ord(" "):
                s.toggle_detect_cluster(s.detect_cursor)
            elif ch == ord("a"):
                s.detect_selected = set(range(n))
            elif ch == ord("n"):
                s.detect_selected.clear()
            elif ch in (ord("g"), ord("G")):
                s.toggle_detect_ghosts_only()
            elif ch == ord("["):
                s.recluster_detect(max(1, s.detect_min_hits - 1))
            elif ch == ord("]"):
                s.recluster_detect(s.detect_min_hits + 1)
            elif ch in (ord("s"), ord("S"), 10, 13, curses.KEY_ENTER):
                if s.save_selected_detect_zones():
                    s.detect_phase = "idle"
            elif ch == 27:
                s.detect_phase = "idle"
                s.set_toast("Discarded capture.")

    def _handle_zones_key(self, ch):
        s = self.state
        if s.zone_editing:
            if ch in (curses.KEY_LEFT, ord("h")):
                s.nudge_editing_zone(-1, 0, fine=False)
            elif ch == ord("H"):
                s.nudge_editing_zone(-1, 0, fine=True)
            elif ch in (curses.KEY_RIGHT, ord("l")):
                s.nudge_editing_zone(1, 0, fine=False)
            elif ch == ord("L"):
                s.nudge_editing_zone(1, 0, fine=True)
            elif ch in (curses.KEY_UP, ord("k")):
                s.nudge_editing_zone(0, -1, fine=False)
            elif ch == ord("K"):
                s.nudge_editing_zone(0, -1, fine=True)
            elif ch in (curses.KEY_DOWN, ord("j")):
                s.nudge_editing_zone(0, 1, fine=False)
            elif ch == ord("J"):
                s.nudge_editing_zone(0, 1, fine=True)
            elif ch in (ord("f"), ord("F")):
                s.zone_edit_fine = not s.zone_edit_fine
            elif ch in (ord("+"), ord("=")):
                s.resize_editing_zone(grow=True, fine=False)
            elif ch in (ord("-"), ord("_")):
                s.resize_editing_zone(grow=False, fine=False)
            elif ch in (10, 13, curses.KEY_ENTER):
                s.commit_zone_edit()
            elif ch == 27:
                s.cancel_zone_edit()
            return

        filtered = s.filtered_zones()
        n = len(filtered)
        delta = self._scroll_delta_from_key(ch)
        if delta is not None and n > 0:
            if abs(delta) >= 10**5:
                s.zone_cursor = 0 if delta < 0 else n - 1
            elif abs(delta) > 1:
                s.zone_cursor = max(0, min(n - 1, s.zone_cursor + delta))
            else:
                s.zone_cursor = (s.zone_cursor + delta) % n
            return
        if ch == ord("/"):
            val = self.prompt_text("Filter Zones", "Enter substring to filter (blank to clear):", default=s.zone_filter)
            if val is not None:
                s.zone_filter = val
                s.zone_cursor = 0
                s.zone_scroll = 0
            return
        if ch == 27 and s.zone_filter:
            s.zone_filter = ""
            s.zone_cursor = 0
            s.zone_scroll = 0
            return
        if ch == ord(" ") and n > 0:
            real_idx = filtered[s.zone_cursor][0]
            if real_idx in s.zone_marked:
                s.zone_marked.remove(real_idx)
            else:
                s.zone_marked.add(real_idx)
        elif ch in (ord("+"), ord("=")):
            self.open_add_zone_modal()
        elif ch in (ord("e"), ord("E")) and n > 0:
            s.start_zone_edit()
        elif ch in (ord("m"), ord("M")):
            s.merge_zones()
        elif ch in (ord("c"), ord("C")) and n > 0:
            s.zone_cursor = filtered[s.zone_cursor][0]
            s.zone_filter = ""
            self.open_zone_conditions_modal()
        elif ch in (ord("d"), ord("D"), curses.KEY_DC) and n > 0:
            real_idx = filtered[s.zone_cursor][0]
            targets = s.zone_marked if s.zone_marked else {real_idx}
            s.delete_zones(targets)
        elif ch in (ord("X"),) and s.zones:
            s.modal = "confirm_clear"
        elif ch in (ord("t"), ord("T")):
            s.toggle_strict_mode()
        elif ch in (ord("p"), ord("P")):
            self.open_profiles_modal()

    def _handle_calibrate_key(self, ch):
        s = self.state
        if ch in (ord("-"), ord("_")):
            s.adjust_cal_padding(-0.5)
            return
        if ch in (ord("+"), ord("=")):
            s.adjust_cal_padding(0.5)
            return

        if s.cal_phase == "idle":
            if ch in (10, 13, curses.KEY_ENTER, ord(" ")):
                self.start_calibrate()
        elif s.cal_phase in ("step1", "step2"):
            if ch == 27:
                self.cancel_calibrate()
                s.set_toast("Calibration cancelled.")
        elif s.cal_phase == "preview":
            if ch in (ord("s"), ord("S"), 10, 13, curses.KEY_ENTER):
                if not s.is_root and os.path.abspath(s.config_path) == os.path.abspath(DEFAULT_CONFIG_PATH):
                    s.set_toast("Root required to save /etc config. Run: sudo tdf", is_err=True)
                    return
                total, added, skipped = save_zones_to_config(
                    s.config_path, [s.cal_zone], s.active_device_label(), bounds=s.cal_bounds
                )
                s.cal_phase = "idle"
                s.cal_zone = None
                s.refresh(include_logs=True)
                s.set_toast(f"Saved calibrated zone ({total} total)")
            elif ch in (ord("r"), ord("R")):
                self.start_calibrate()
            elif ch == 27:
                s.cal_phase = "idle"
                s.cal_zone = None

    def _handle_service_key(self, ch):
        s = self.state
        all_devs = s.filtered_devices()
        n_d = len(all_devs)
        if ch in (ord("w"), ord("W")):
            s.svc_focus = "logs" if s.svc_focus == "devices" else "devices"
            return
        if s.svc_focus == "logs":
            if ch in (ord("h"), ord("<"), getattr(curses, "KEY_SLEFT", -1)):
                s.svc_log_hscroll = max(0, s.svc_log_hscroll - 4)
                return
            if ch in (ord("l"), ord("L"), ord(">"), getattr(curses, "KEY_SRIGHT", -1)):
                s.svc_log_hscroll = min(s.svc_log_max_hscroll, s.svc_log_hscroll + 4)
                return
            if ch == ord("0"):
                s.svc_log_hscroll = 0
                return
        if ch in (ord("a"), ord("A")):
            s.show_all_devices = not s.show_all_devices
            s.dev_cursor = 0
            s.dev_scroll = 0
            s.set_toast("Showing ALL input devices" if s.show_all_devices else "Hiding [OTHER] non-touch devices")
            return
        delta = self._scroll_delta_from_key(ch)
        if delta is not None:
            if s.svc_focus == "logs":
                s.svc_log_scroll, s.svc_log_follow = s.update_log_scroll(
                    s.svc_log_scroll, s.svc_log_follow, delta, len(s.logs), s.svc_log_vis
                )
            elif n_d > 0:
                if abs(delta) >= 10**5:
                    s.dev_cursor = 0 if delta < 0 else n_d - 1
                elif abs(delta) > 1:
                    s.dev_cursor = max(0, min(n_d - 1, s.dev_cursor + delta))
                else:
                    s.dev_cursor = (s.dev_cursor + delta) % n_d
            return
        if ch == ord("/"):
            val = self.prompt_text("Filter Devices", "Enter device name/path substring (blank to clear):", default=s.dev_filter)
            if val is not None:
                s.dev_filter = val
                s.dev_cursor = 0
                s.dev_scroll = 0
            return
        if ch == 27 and s.dev_filter:
            s.dev_filter = ""
            s.dev_cursor = 0
            s.dev_scroll = 0
            return
        if ch in (ord("e"), ord("E")) and all_devs:
            if not s.is_root and os.path.abspath(s.config_path) == os.path.abspath(DEFAULT_CONFIG_PATH):
                s.set_toast("Root required to update /etc config.", is_err=True)
                return
            item, is_ts = all_devs[s.dev_cursor]
            cat = item.get("category", "TOUCH" if is_ts else "OTHER")
            if cat == "VIRTUAL":
                s.set_toast("Cannot select [VIRTUAL] filtered output device as source.", is_err=True)
                return
            if cat != "TOUCH":
                s.set_toast("Cannot select non-touch [OTHER] device as touchscreen source.", is_err=True)
                return
            dev = item['device']
            is_mt = item['is_mt']
            bounds = get_axis_ranges(dev, is_mt)
            save_config(s.config_path, dev.name, s.zones, strict_deadzone=s.strict_deadzone, bounds=bounds)
            if os.path.abspath(s.config_path) == os.path.abspath(DEFAULT_CONFIG_PATH) and os.path.exists(SERVICE_PATH):
                reload_or_restart_service(s.config_path)
            s.refresh(include_logs=True)
            s.set_toast(f"Configured device set to '{dev.name}'")
        elif ch in (ord("i"), ord("I")):
            if not s.is_root:
                s.set_toast("Root required to install service.", is_err=True)
                return
            if not os.path.exists(s.config_path):
                dev_name = s.touchscreens[0]['device'].name if s.touchscreens else None
                save_config(s.config_path, dev_name, s.zones, strict_deadzone=s.strict_deadzone, bounds=s.bounds)
            ensure_service_uses_config(s.config_path)
            s.refresh(include_logs=True)
            s.set_toast("Service installed and restarted.")
        elif ch in (ord("r"), ord("R")):
            ok, msg = control_service("restart")
            s.refresh(include_logs=True)
            s.set_toast(msg, is_err=not ok)
        elif ch in (ord("x"), ord("X")):
            ok, msg = control_service("stop")
            s.refresh(include_logs=True)
            s.set_toast(msg, is_err=not ok)
        elif ch in (ord("u"), ord("U")):
            s.modal = "confirm_uninstall"
        elif ch in (ord("g"), ord("G")):
            self._toggle_grid_server()
        elif ch in (ord("h"), ord("H")) if s.svc_focus != "logs" else (ch == ord("H")):
            ok, msg = signal_service("HUP")
            s.refresh(include_logs=True)
            s.set_toast("Hot-reloaded service config (SIGHUP)" if ok else msg, is_err=not ok)
        elif ch in (ord("p"), ord("P")):
            ok, msg = signal_service("USR1")
            s.refresh(include_logs=True)
            s.set_toast("Toggled service bypass (SIGUSR1)" if ok else msg, is_err=not ok)

    def _toggle_grid_server(self):
        s = self.state
        if s.grid_server is not None:
            self.stop_grid_server()
            s.set_toast("Web grid tester stopped.")
            return
        srv, url, cnt = start_grid_server(s.config_path, device_arg=s.device_arg)
        s.grid_server = srv
        s.grid_url = url
        s.grid_zone_count = cnt
        if not s.is_root and (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")):
            try:
                webbrowser.open(url)
            except Exception:
                pass
        s.set_toast(f"Web grid running: {url} (open in browser & F11)", ttl=8.0)

    def _handle_mouse(self):
        s = self.state
        try:
            _, mx, my, _, bstate = curses.getmouse()
        except curses.error:
            return
        is_grabbing = s.detect_phase in ("countdown", "capturing") or s.cal_phase in ("step1", "step2")

        # Mouse wheel scrolling
        btn4 = getattr(curses, "BUTTON4_PRESSED", 0)
        btn5 = getattr(curses, "BUTTON5_PRESSED", 0)
        if bstate & btn4:
            self.handle_key(curses.KEY_UP)
            return
        if bstate & btn5:
            self.handle_key(curses.KEY_DOWN)
            return

        # Click tab bar (row 1)
        if my == 1 and not is_grabbing:
            for tab_num, x0, x1 in s._last_layout.get("tab_boxes", []):
                if x0 <= mx < x1:
                    s.active_tab = tab_num
                    if s.active_tab in (1, 5):
                        s.refresh(include_logs=True)
                    return

        # Click inside list rows or panes
        if s.active_tab == 1 and "dash" in s._last_layout:
            dl = s._last_layout["dash"]
            if my >= 2 + dl["top_h"]:
                s.dash_focus = "logs" if mx >= dl["left_w"] else "zones"
        elif s.active_tab == 3 and "zones" in s._last_layout:
            zl = s._last_layout["zones"]
            if mx < zl["left_w"] and zl["y"] + 1 <= my <= zl["y"] + zl["max_rows"]:
                idx = s.zone_scroll + (my - (zl["y"] + 1))
                if 0 <= idx < len(s.filtered_zones()):
                    s.zone_cursor = idx
        elif s.active_tab == 5 and "svc" in s._last_layout:
            sl = s._last_layout["svc"]
            if my >= 2 + sl["top_h"]:
                s.svc_focus = "logs"
            elif mx < sl["left_w"] and 3 <= my < 3 + sl["d_vis"]:
                s.svc_focus = "devices"
                idx = s.dev_scroll + (my - 3)
                if 0 <= idx < len(s.filtered_devices()):
                    s.dev_cursor = idx

    def run(self):
        self.init_colors()
        curses.curs_set(0)
        self.stdscr.keypad(True)
        self.stdscr.timeout(80)
        try:
            curses.mousemask(curses.ALL_MOUSE_EVENTS)
        except Exception:
            pass
        self.state.refresh(include_logs=True)

        try:
            while self.running:
                if (
                    time.time() - self.state.last_refresh >= 2.0
                    and self.state.detect_phase == "idle"
                    and not self.state.zone_editing
                ):
                    self.state.refresh(include_logs=(self.state.active_tab in (1, 5)))

                self.poll_detect_events()
                self.poll_calibrate_events()
                self.render()
                ch = self.stdscr.getch()
                self.handle_key(ch)
        finally:
            self.ungrab_active_devices()
            self.stop_grid_server()


def run_tui(config_path=DEFAULT_CONFIG_PATH, device_arg=None, min_hits=2, delay=3.0, duration=None):
    """Entry point for the full-screen `tdf` curses TUI."""
    state = TdfState(
        config_path=config_path,
        device_arg=device_arg,
        min_hits=min_hits,
        delay=delay,
        duration=duration,
    )

    def _wrapped(stdscr):
        app = TdfApp(stdscr, state)
        app.run()

    try:
        curses.wrapper(_wrapped)
    except KeyboardInterrupt:
        pass
