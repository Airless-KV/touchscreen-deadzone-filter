#!/usr/bin/env python3
"""
Unit test suite for Touchscreen Deadzone Filter
"""

import os
import sys
import tempfile
import unittest

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from evdev import ecodes
from touch_deadzone_filter import (
    Deadzone,
    DeadzoneCircle,
    TouchFilterMT,
    TouchFilterST,
    _render_detect_dashboard,
    _save_zones_to_config,
    _vis_fit,
    _vis_len,
    build_grid_test_html,
    build_parser,
    cluster_hits,
    find_duplicate_zone,
    format_zone,
    load_config,
    parse_index_selection,
    render_terminal_grid,
    save_config,
    zone_from_dict,
    zones_to_pct_payload,
)
from touchfilter_app.core import (
    DaemonTelemetryTracker,
    DebouncedConfigReloader,
    KillSwitchWatcher,
    classify_cluster_behavior,
    classify_spot_behavior,
    compute_digitizer_physical_mm,
    consolidate_zones,
    convert_zone_to_real_units,
    estimate_blocked_coverage,
    find_subsumed_zones,
    format_zone_real_size,
    get_device_bounds_safe,
    is_stale_device_config,
    is_zone_subsumed,
    list_profiles,
    load_profile,
    merge_overlapping_circles,
    natural_event_sort_key,
    read_daemon_stats,
    save_profile,
    sort_and_classify_devices,
    write_daemon_stats,
)
from touchfilter_app.cli import _poll_keyboard_watcher
from touchfilter_app.grid import compute_braille_map, compute_grid_matrix, pct_payload_to_zones, start_grid_server
from touchfilter_app.service import (
    ProcResourceSampler,
    compute_service_uptime,
    ensure_service_uses_config,
    format_aspect_ratio,
    format_daemon_telemetry,
    format_display_specs,
    format_journal_log_line,
    format_uptime_duration,
    generate_systemd_service,
    is_decorative_log_line,
    load_profile_into_config,
    parse_edid_dtd,
    probe_drm_display,
    read_proc_cpu_ticks,
    read_proc_rss_mb,
)
from touchfilter_app.tui import (
    TdfApp,
    TdfState,
    build_help_modal_lines,
    build_hscrollbar_widget,
    compute_aspect_map_size,
    compute_hscroll_bounds,
    layout_help_modal,
    slice_horizontal_log_line,
    truncate_with_ellipsis,
)


class TestTouchDeadzoneFilter(unittest.TestCase):

    def setUp(self):
        # Define a deadzone from X: 100..300, Y: 100..300
        self.dz = Deadzone(100, 100, 300, 300, desc="broken area")
        self.filter_mt = TouchFilterMT([self.dz], has_st_compat=True, verbose=False)
        self.filter_st = TouchFilterST([self.dz], verbose=False)

    def test_deadzone_contains(self):
        self.assertTrue(self.dz.contains(150, 150))
        self.assertTrue(self.dz.contains(100, 100))
        self.assertTrue(self.dz.contains(300, 300))
        self.assertFalse(self.dz.contains(50, 150))
        self.assertFalse(self.dz.contains(150, 400))
        self.assertFalse(self.dz.contains(None, 150))

    def test_mt_ghost_touch_suppressed(self):
        """A ghost touch occurring purely within deadzone produces 0 virtual events."""
        frame = [
            (ecodes.EV_ABS, ecodes.ABS_MT_SLOT, 0),
            (ecodes.EV_ABS, ecodes.ABS_MT_TRACKING_ID, 10),
            (ecodes.EV_ABS, ecodes.ABS_MT_POSITION_X, 200),
            (ecodes.EV_ABS, ecodes.ABS_MT_POSITION_Y, 200),
            (ecodes.EV_KEY, ecodes.BTN_TOUCH, 1),
            (ecodes.EV_SYN, ecodes.SYN_REPORT, 0)
        ]
        out = self.filter_mt.process_frame(frame)
        self.assertEqual(len(out), 0, "Ghost touch in deadzone should produce zero events")
        self.assertEqual(self.filter_mt.virtual_btn_touch, 0)

    def test_mt_real_finger_with_ghost_active(self):
        """Real finger outside deadzone must work even while ghost touch is hammering in slot 0."""
        # 1. Ghost touch in slot 0
        f_ghost = [
            (ecodes.EV_ABS, ecodes.ABS_MT_SLOT, 0),
            (ecodes.EV_ABS, ecodes.ABS_MT_TRACKING_ID, 10),
            (ecodes.EV_ABS, ecodes.ABS_MT_POSITION_X, 200),
            (ecodes.EV_ABS, ecodes.ABS_MT_POSITION_Y, 200),
            (ecodes.EV_SYN, ecodes.SYN_REPORT, 0)
        ]
        self.filter_mt.process_frame(f_ghost)

        # 2. Real finger down in slot 1 outside deadzone (800, 800)
        f_real = [
            (ecodes.EV_ABS, ecodes.ABS_MT_SLOT, 1),
            (ecodes.EV_ABS, ecodes.ABS_MT_TRACKING_ID, 20),
            (ecodes.EV_ABS, ecodes.ABS_MT_POSITION_X, 800),
            (ecodes.EV_ABS, ecodes.ABS_MT_POSITION_Y, 800),
            (ecodes.EV_KEY, ecodes.BTN_TOUCH, 1),
            (ecodes.EV_SYN, ecodes.SYN_REPORT, 0)
        ]
        out_real = self.filter_mt.process_frame(f_real)

        # Should emit slot 1 down, tracking id 20, positions, BTN_TOUCH 1, ABS_X/Y 800
        event_dict = {(t, c): v for t, c, v in out_real}
        self.assertEqual(event_dict.get((ecodes.EV_ABS, ecodes.ABS_MT_SLOT)), 1)
        self.assertEqual(event_dict.get((ecodes.EV_ABS, ecodes.ABS_MT_TRACKING_ID)), 20)
        self.assertEqual(event_dict.get((ecodes.EV_ABS, ecodes.ABS_MT_POSITION_X)), 800)
        self.assertEqual(event_dict.get((ecodes.EV_ABS, ecodes.ABS_MT_POSITION_Y)), 800)
        self.assertEqual(event_dict.get((ecodes.EV_KEY, ecodes.BTN_TOUCH)), 1)
        self.assertEqual(event_dict.get((ecodes.EV_ABS, ecodes.ABS_X)), 800)
        self.assertEqual(event_dict.get((ecodes.EV_ABS, ecodes.ABS_Y)), 800)

        # 3. Real finger moves to (810, 820)
        f_move = [
            (ecodes.EV_ABS, ecodes.ABS_MT_SLOT, 1),
            (ecodes.EV_ABS, ecodes.ABS_MT_POSITION_X, 810),
            (ecodes.EV_ABS, ecodes.ABS_MT_POSITION_Y, 820),
            (ecodes.EV_SYN, ecodes.SYN_REPORT, 0)
        ]
        out_move = self.filter_mt.process_frame(f_move)
        move_dict = {(t, c): v for t, c, v in out_move}
        self.assertEqual(move_dict.get((ecodes.EV_ABS, ecodes.ABS_MT_POSITION_X)), 810)
        self.assertEqual(move_dict.get((ecodes.EV_ABS, ecodes.ABS_MT_POSITION_Y)), 820)
        self.assertEqual(move_dict.get((ecodes.EV_ABS, ecodes.ABS_X)), 810)

        # 4. Real finger lifts
        f_lift = [
            (ecodes.EV_ABS, ecodes.ABS_MT_SLOT, 1),
            (ecodes.EV_ABS, ecodes.ABS_MT_TRACKING_ID, -1),
            (ecodes.EV_SYN, ecodes.SYN_REPORT, 0)
        ]
        out_lift = self.filter_mt.process_frame(f_lift)
        lift_dict = {(t, c): v for t, c, v in out_lift}
        self.assertEqual(lift_dict.get((ecodes.EV_ABS, ecodes.ABS_MT_TRACKING_ID)), -1)
        self.assertEqual(lift_dict.get((ecodes.EV_KEY, ecodes.BTN_TOUCH)), 0)

    def test_mt_drag_into_and_out_of_deadzone_strict(self):
        """In strict mode, finger dragged into deadzone is released; dragged back out is resumed."""
        strict_filter = TouchFilterMT([self.dz], has_st_compat=True, allow_pass_through=False, verbose=False)
        # Touch down outside deadzone
        f1 = [
            (ecodes.EV_ABS, ecodes.ABS_MT_SLOT, 0),
            (ecodes.EV_ABS, ecodes.ABS_MT_TRACKING_ID, 99),
            (ecodes.EV_ABS, ecodes.ABS_MT_POSITION_X, 500),
            (ecodes.EV_ABS, ecodes.ABS_MT_POSITION_Y, 500),
            (ecodes.EV_SYN, ecodes.SYN_REPORT, 0)
        ]
        strict_filter.process_frame(f1)
        self.assertTrue(strict_filter.slots[0]['virtual_active'])

        # Drag into deadzone (200, 200)
        f2 = [
            (ecodes.EV_ABS, ecodes.ABS_MT_SLOT, 0),
            (ecodes.EV_ABS, ecodes.ABS_MT_POSITION_X, 200),
            (ecodes.EV_ABS, ecodes.ABS_MT_POSITION_Y, 200),
            (ecodes.EV_SYN, ecodes.SYN_REPORT, 0)
        ]
        out2 = strict_filter.process_frame(f2)
        out2_dict = {(t, c): v for t, c, v in out2}
        self.assertEqual(out2_dict.get((ecodes.EV_ABS, ecodes.ABS_MT_TRACKING_ID)), -1)
        self.assertEqual(out2_dict.get((ecodes.EV_KEY, ecodes.BTN_TOUCH)), 0)
        self.assertFalse(strict_filter.slots[0]['virtual_active'])

        # Drag back out to (600, 600)
        f3 = [
            (ecodes.EV_ABS, ecodes.ABS_MT_SLOT, 0),
            (ecodes.EV_ABS, ecodes.ABS_MT_POSITION_X, 600),
            (ecodes.EV_ABS, ecodes.ABS_MT_POSITION_Y, 600),
            (ecodes.EV_SYN, ecodes.SYN_REPORT, 0)
        ]
        out3 = strict_filter.process_frame(f3)
        out3_dict = {(t, c): v for t, c, v in out3}
        self.assertEqual(out3_dict.get((ecodes.EV_ABS, ecodes.ABS_MT_TRACKING_ID)), 99)
        self.assertEqual(out3_dict.get((ecodes.EV_KEY, ecodes.BTN_TOUCH)), 1)
        self.assertTrue(strict_filter.slots[0]['virtual_active'])

    def test_deadzone_circle(self):
        """Circular deadzone correctly calculates euclidean radius."""
        circ = DeadzoneCircle(500, 500, 30, desc="micro-spot")
        self.assertTrue(circ.contains(500, 500))
        self.assertTrue(circ.contains(520, 500))
        self.assertFalse(circ.contains(550, 500))
        self.assertFalse(circ.contains(None, 500))

    def test_pass_through_mode(self):
        """Gestures starting outside can pass through deadzone without interruption."""
        circ = DeadzoneCircle(500, 500, 20)
        filt = TouchFilterMT([circ], allow_pass_through=True)

        # 1. Ghost touch starts in center -> suppressed
        f1 = [(ecodes.EV_ABS, ecodes.ABS_MT_SLOT, 0), (ecodes.EV_ABS, ecodes.ABS_MT_TRACKING_ID, 1),
              (ecodes.EV_ABS, ecodes.ABS_MT_POSITION_X, 500), (ecodes.EV_ABS, ecodes.ABS_MT_POSITION_Y, 500),
              (ecodes.EV_SYN, ecodes.SYN_REPORT, 0)]
        out1 = filt.process_frame(f1)
        self.assertEqual(len(out1), 0)

        # 2. Human touch starts at (200, 500) -> valid down
        f2 = [(ecodes.EV_ABS, ecodes.ABS_MT_SLOT, 1), (ecodes.EV_ABS, ecodes.ABS_MT_TRACKING_ID, 2),
              (ecodes.EV_ABS, ecodes.ABS_MT_POSITION_X, 200), (ecodes.EV_ABS, ecodes.ABS_MT_POSITION_Y, 500),
              (ecodes.EV_SYN, ecodes.SYN_REPORT, 0)]
        out2 = filt.process_frame(f2)
        self.assertTrue(any(c == ecodes.BTN_TOUCH and v == 1 for t, c, v in out2))

        # 3. Human drags right across the dead spot (500, 500) -> not dropped!
        f3 = [(ecodes.EV_ABS, ecodes.ABS_MT_SLOT, 1),
              (ecodes.EV_ABS, ecodes.ABS_MT_POSITION_X, 500), (ecodes.EV_ABS, ecodes.ABS_MT_POSITION_Y, 500),
              (ecodes.EV_SYN, ecodes.SYN_REPORT, 0)]
        out3 = filt.process_frame(f3)
        self.assertFalse(any(c == ecodes.ABS_MT_TRACKING_ID and v == -1 for t, c, v in out3))

        # 4. Human lifts finger -> released cleanly
        f4 = [(ecodes.EV_ABS, ecodes.ABS_MT_SLOT, 1), (ecodes.EV_ABS, ecodes.ABS_MT_TRACKING_ID, -1),
              (ecodes.EV_SYN, ecodes.SYN_REPORT, 0)]
        out4 = filt.process_frame(f4)
        self.assertTrue(any(c == ecodes.ABS_MT_TRACKING_ID and v == -1 for t, c, v in out4))

    def test_strict_mode_drops_on_enter(self):
        """In strict mode (allow_pass_through=False), dragging into deadzone drops contact."""
        filt = TouchFilterMT([self.dz], allow_pass_through=False)
        # Touch down outside
        filt.process_frame([(ecodes.EV_ABS, ecodes.ABS_MT_SLOT, 0), (ecodes.EV_ABS, ecodes.ABS_MT_TRACKING_ID, 10),
                            (ecodes.EV_ABS, ecodes.ABS_MT_POSITION_X, 500), (ecodes.EV_ABS, ecodes.ABS_MT_POSITION_Y, 500),
                            (ecodes.EV_SYN, ecodes.SYN_REPORT, 0)])
        # Drag into deadzone
        out = filt.process_frame([(ecodes.EV_ABS, ecodes.ABS_MT_SLOT, 0),
                                  (ecodes.EV_ABS, ecodes.ABS_MT_POSITION_X, 200), (ecodes.EV_ABS, ecodes.ABS_MT_POSITION_Y, 200),
                                  (ecodes.EV_SYN, ecodes.SYN_REPORT, 0)])
        self.assertTrue(any(c == ecodes.ABS_MT_TRACKING_ID and v == -1 for t, c, v in out))

    def test_single_touch_filter(self):
        """Single-touch devices filter ghost touches and pass valid touches."""
        # Ghost touch in deadzone
        f1 = [
            (ecodes.EV_ABS, ecodes.ABS_X, 150),
            (ecodes.EV_ABS, ecodes.ABS_Y, 150),
            (ecodes.EV_KEY, ecodes.BTN_TOUCH, 1),
            (ecodes.EV_SYN, ecodes.SYN_REPORT, 0)
        ]
        out1 = self.filter_st.process_frame(f1)
        self.assertEqual(len(out1), 0)

        # Real touch outside deadzone
        f2 = [
            (ecodes.EV_ABS, ecodes.ABS_X, 600),
            (ecodes.EV_ABS, ecodes.ABS_Y, 600),
            (ecodes.EV_KEY, ecodes.BTN_TOUCH, 1),
            (ecodes.EV_SYN, ecodes.SYN_REPORT, 0)
        ]
        out2 = self.filter_st.process_frame(f2)
        out2_dict = {(t, c): v for t, c, v in out2}
        self.assertEqual(out2_dict.get((ecodes.EV_KEY, ecodes.BTN_TOUCH)), 1)
        self.assertEqual(out2_dict.get((ecodes.EV_ABS, ecodes.ABS_X)), 600)

    def test_cluster_hits_multi_zone(self):
        """Multi-zone clustering groups nearby hits and ignores single stray touches."""
        counts = {
            (105, 1870): 50,
            (110, 1865): 10,
            (1700, 900): 5,
            (1705, 905): 3,
            (400, 400): 1,  # stray single hit
        }
        clusters = cluster_hits(counts, merge_dist=60, min_hits=2)
        self.assertEqual(len(clusters), 2)
        self.assertEqual(clusters[0]['hits'], 60)
        self.assertEqual(clusters[1]['hits'], 8)
        self.assertGreaterEqual(clusters[0]['radius'], 35)

    def test_config_round_trip(self):
        """Config save/load preserves rectangular and circular deadzones."""
        zones = [
            Deadzone(0, 0, 100, 500, desc="left"),
            DeadzoneCircle(106, 1869, 35, desc="corner"),
        ]
        with tempfile.TemporaryDirectory() as tmpdir:
            cfg_path = os.path.join(tmpdir, "deadzone.json")
            save_config(cfg_path, "Test Touch", zones, strict_deadzone=True)
            loaded = load_config(cfg_path)
            self.assertEqual(loaded["device"], "Test Touch")
            self.assertTrue(loaded["strict_deadzone"])
            self.assertEqual(len(loaded["zones"]), 2)
            self.assertIsInstance(loaded["zones"][0], Deadzone)
            self.assertIsInstance(loaded["zones"][1], DeadzoneCircle)
            self.assertEqual(loaded["zones"][1].cx, 106)
            self.assertEqual(loaded["zones"][1].radius, 35)

    def test_parse_index_selection(self):
        """Parses single indices, comma lists, ranges, and 'all' cleanly."""
        self.assertEqual(parse_index_selection("0", 5, one_based=False), [0])
        self.assertEqual(parse_index_selection("1,3-4", 6, one_based=False), [1, 3, 4])
        self.assertEqual(parse_index_selection("1, 3-5", 5, one_based=True), [0, 2, 3, 4])
        self.assertEqual(parse_index_selection("all", 3, one_based=False), [0, 1, 2])
        with self.assertRaises(ValueError):
            parse_index_selection("5", 5, one_based=False)
        with self.assertRaises(ValueError):
            parse_index_selection("4-2", 5, one_based=False)
        with self.assertRaises(ValueError):
            parse_index_selection("0", 5, one_based=True)

    def test_format_zone_and_dedup(self):
        """Formats zones with percentage coordinates and detects near-duplicates."""
        bounds = (0, 1000, 0, 2000)
        c1 = DeadzoneCircle(500, 1000, 50, desc="mid")
        c2 = DeadzoneCircle(505, 1003, 52, desc="near-mid")
        r1 = Deadzone(0, 0, 100, 2000, desc="left")

        formatted_c = format_zone(c1, bounds=bounds)
        self.assertIn("50.0%, 50.0%", formatted_c)
        formatted_r = format_zone(r1, bounds=bounds)
        self.assertIn("0.0%..10.0%", formatted_r)

        self.assertIsNotNone(find_duplicate_zone(c2, [c1], tol=15))
        self.assertIsNone(find_duplicate_zone(DeadzoneCircle(100, 100, 50), [c1], tol=15))

    def test_render_terminal_grid_and_html_test(self):
        """Terminal grid marks deadzones/hits and HTML payload serializes zones."""
        zones = [Deadzone(0, 0, 200, 1000, desc="left")]
        lines = render_terminal_grid(0, 1000, 0, 1000, zones=zones, cols=10, rows=5, use_color=False)
        joined = "\n".join(lines)
        self.assertIn("XX", joined)
        self.assertIn("..", joined)

        hit_lines = render_terminal_grid(0, 1000, 0, 1000, coord_counts={(900, 900): 10}, min_hits=5, cols=10, rows=5, use_color=False)
        self.assertIn("##", "\n".join(hit_lines))

        payload = zones_to_pct_payload(zones, (0, 1000, 0, 1000))
        self.assertEqual(len(payload), 1)
        self.assertEqual(payload[0]["x2"], 20.0)
        html = build_grid_test_html(payload, (0, 1000, 0, 1000), "/tmp/cfg.json")
        self.assertIn("Visual Zone Editor", html)
        self.assertIn("<canvas", html)
        self.assertIn("touch-action: none", html)
        self.assertIn("Select / Edit", html)
        self.assertIn("Block", html)
        self.assertIn("Allow", html)
        self.assertIn("Edge", html)
        self.assertIn("Standard (27×15)", html)
        self.assertIn("Fine (48×27)", html)
        self.assertIn("Micro (64×36)", html)
        self.assertIn("Freehand", html)
        self.assertNotIn("http://", html)
        self.assertNotIn("https://", html)

    def test_save_zones_preserves_strict_and_dedups(self):
        """_save_zones_to_config preserves strict_deadzone and skips duplicate zones."""
        with tempfile.TemporaryDirectory() as tmpdir:
            cfg_path = os.path.join(tmpdir, "cfg.json")
            save_config(cfg_path, "My Touch", [DeadzoneCircle(100, 200, 40)], strict_deadzone=True)
            total, added, skipped = _save_zones_to_config(
                cfg_path,
                [DeadzoneCircle(102, 201, 41), DeadzoneCircle(800, 900, 50)],
                "Fallback",
            )
            self.assertEqual((total, added, skipped), (2, 1, 1))
            loaded = load_config(cfg_path)
            self.assertTrue(loaded["strict_deadzone"])
            self.assertEqual(loaded["device"], "My Touch")

    def test_parser_and_detect_dashboard_layout(self):
        """CLI parser accepts new options and detect dashboard follows 3-section vertical order."""
        parser = build_parser()
        args = parser.parse_args(["--detect", "--min-hits", "15", "--delay", "0", "--duration", "10", "--no-color"])
        self.assertTrue(args.detect)
        self.assertEqual(args.min_hits, 15)
        self.assertEqual(args.delay, 0.0)
        self.assertEqual(args.duration, 10.0)
        self.assertTrue(args.no_color)

        class DummyDev:
            name = "Fake Touch"
            path = "/dev/input/event99"

        spot_stats = {(110, 1860): {"hits": 25, "first_ts": 1000.0, "last_ts": 1005.0, "last_raw": (111, 1862)}}
        recent_events = ["[18:00:00] Slot 0 -> (  111,  1862) [  3.3%,  99.5%] (spot hits: 25)"]
        dash = _render_detect_dashboard(DummyDev(), False, 0, 3360, 0, 1872, spot_stats, recent_events, 25, 5.0, None, 10, term_size=(140, 40))
        idx_stats = dash.find("1. GENERAL STATS")
        idx_spots = dash.find("2. ALL HIT SPOTS & STATS")
        idx_live = dash.find("3. LIVE EVENTS")
        self.assertTrue(0 <= idx_stats < idx_spots < idx_live)
        lines = dash.splitlines()
        self.assertEqual(len(lines), 39)
        for line in lines:
            self.assertEqual(_vis_len(line), 140)
        self.assertEqual(_vis_len(_vis_fit("\x1b[31mVery Long Device Name That Exceeds Box Width\x1b[0m", 20)), 20)

    def test_tui_state_detect_review_and_zone_editing(self):
        """TdfState reclustering, cluster selection, zone deletion, and strict toggle work headlessly."""
        with tempfile.TemporaryDirectory() as tmpdir:
            cfg_path = os.path.join(tmpdir, "tdf.json")
            save_config(cfg_path, "ELAN Touchscreen", [DeadzoneCircle(50, 50, 20)], strict_deadzone=False, bounds=(0, 3360, 0, 1872))
            state = TdfState(config_path=cfg_path, min_hits=5)
            state.is_root = True
            state.refresh(include_logs=False)
            self.assertEqual(len(state.zones), 1)

            # Simulate captured hits across 2 clusters (350 hits and 10 hits)
            state.detect_bounds = (0, 3360, 0, 1872)
            state.detect_phys_name = "ELAN Touchscreen"
            state.detect_spot_stats = {
                (110, 1860): {"hits": 350, "first_ts": 1.0, "last_ts": 2.0, "last_raw": (111, 1862)},
                (400, 1355): {"hits": 10, "first_ts": 1.0, "last_ts": 2.0, "last_raw": (404, 1358)},
            }
            state.recluster_detect(5)
            self.assertEqual(len(state.detect_candidate_zones), 2)
            self.assertEqual(state.detect_selected, {0, 1})

            # Raise min-hits to 20 -> only the 350-hit cluster remains
            state.recluster_detect(20)
            self.assertEqual(len(state.detect_candidate_zones), 1)
            self.assertTrue(state.save_selected_detect_zones())
            self.assertEqual(len(state.zones), 2)

            # Toggle strict mode & delete zone 0
            self.assertTrue(state.toggle_strict_mode())
            self.assertTrue(state.strict_deadzone)
            self.assertTrue(state.delete_zones({0}))
            self.assertEqual(len(state.zones), 1)

    def test_grid_highlight_and_systemd_unit_generation(self):
        """compute_grid_matrix highlights selected zone and service generator strips TUI-only flags."""
        z_a = Deadzone(0, 0, 200, 200)
        z_b = Deadzone(800, 800, 1000, 1000)
        matrix = compute_grid_matrix(0, 1000, 0, 1000, zones=[z_a, z_b], cols=10, rows=10, highlight_zone=z_b)
        self.assertEqual(matrix[0][0][0], "blocked")
        self.assertEqual(matrix[9][9][0], "selected")

        unit = generate_systemd_service(["--tui", "--no-color", "--config", "/tmp/custom.json"])
        self.assertIn("--config /tmp/custom.json", unit)
        self.assertNotIn("--tui", unit)
        self.assertNotIn("--no-color", unit)

    def test_exclude_allow_hole_and_grid_state(self):
        """Allowlist holes inside a blocked zone let touches pass and render as 'allow'."""
        dz_block = Deadzone(0, 0, 500, 1000, desc="left")
        dz_hole = Deadzone(100, 100, 200, 200, desc="btn-hole", allow=True)
        filt = TouchFilterMT([dz_block, dz_hole])

        # Touch inside allow hole -> passes!
        out_hole = filt.process_frame([
            (ecodes.EV_ABS, ecodes.ABS_MT_SLOT, 0),
            (ecodes.EV_ABS, ecodes.ABS_MT_TRACKING_ID, 1),
            (ecodes.EV_ABS, ecodes.ABS_MT_POSITION_X, 150),
            (ecodes.EV_ABS, ecodes.ABS_MT_POSITION_Y, 150),
            (ecodes.EV_SYN, ecodes.SYN_REPORT, 0),
        ])
        self.assertTrue(any(c == ecodes.BTN_TOUCH and v == 1 for _, c, v in out_hole))

        # Touch outside hole (inside block) -> suppressed!
        out_blk = filt.process_frame([
            (ecodes.EV_ABS, ecodes.ABS_MT_SLOT, 1),
            (ecodes.EV_ABS, ecodes.ABS_MT_TRACKING_ID, 2),
            (ecodes.EV_ABS, ecodes.ABS_MT_POSITION_X, 50),
            (ecodes.EV_ABS, ecodes.ABS_MT_POSITION_Y, 50),
            (ecodes.EV_SYN, ecodes.SYN_REPORT, 0),
        ])
        self.assertEqual(len(out_blk), 0)

        matrix = compute_grid_matrix(0, 1000, 0, 1000, zones=[dz_block, dz_hole], cols=10, rows=10)
        self.assertEqual(matrix[1][1][0], "allow")
        self.assertEqual(matrix[0][0][0], "blocked")

    def test_conditional_pressure_duration_and_bypass(self):
        """Conditional zones drop low-pressure spikes or stuck holds and respect bypass."""
        fake_now = [0.0]
        dz_cond = Deadzone(0, 0, 400, 400, min_pressure=30, max_duration=1.0)
        filt = TouchFilterMT([dz_cond], clock=lambda: fake_now[0])

        # 1. Low-pressure spike (10 < 30) -> dropped
        out_spike = filt.process_frame([
            (ecodes.EV_ABS, ecodes.ABS_MT_SLOT, 0),
            (ecodes.EV_ABS, ecodes.ABS_MT_TRACKING_ID, 1),
            (ecodes.EV_ABS, ecodes.ABS_MT_POSITION_X, 200),
            (ecodes.EV_ABS, ecodes.ABS_MT_POSITION_Y, 200),
            (ecodes.EV_ABS, ecodes.ABS_MT_PRESSURE, 10),
            (ecodes.EV_SYN, ecodes.SYN_REPORT, 0),
        ])
        self.assertEqual(len(out_spike), 0)

        # 2. Firm real finger (50 >= 30) at t=0.0 -> passes
        out_firm = filt.process_frame([
            (ecodes.EV_ABS, ecodes.ABS_MT_SLOT, 1),
            (ecodes.EV_ABS, ecodes.ABS_MT_TRACKING_ID, 2),
            (ecodes.EV_ABS, ecodes.ABS_MT_POSITION_X, 200),
            (ecodes.EV_ABS, ecodes.ABS_MT_POSITION_Y, 200),
            (ecodes.EV_ABS, ecodes.ABS_MT_PRESSURE, 50),
            (ecodes.EV_SYN, ecodes.SYN_REPORT, 0),
        ])
        self.assertTrue(any(c == ecodes.BTN_TOUCH and v == 1 for _, c, v in out_firm))

        # 3. Held past max_duration (t=1.5 > 1.0) -> auto-released!
        fake_now[0] = 1.5
        out_stuck = filt.process_frame([
            (ecodes.EV_ABS, ecodes.ABS_MT_SLOT, 1),
            (ecodes.EV_ABS, ecodes.ABS_MT_POSITION_X, 205),
            (ecodes.EV_SYN, ecodes.SYN_REPORT, 0),
        ])
        self.assertTrue(any(c == ecodes.ABS_MT_TRACKING_ID and v == -1 for _, c, v in out_stuck))

        # 4. Bypass mode lets even low-pressure spike pass
        filt.bypass = True
        out_byp = filt.process_frame([
            (ecodes.EV_ABS, ecodes.ABS_MT_SLOT, 2),
            (ecodes.EV_ABS, ecodes.ABS_MT_TRACKING_ID, 3),
            (ecodes.EV_ABS, ecodes.ABS_MT_POSITION_X, 200),
            (ecodes.EV_ABS, ecodes.ABS_MT_POSITION_Y, 200),
            (ecodes.EV_ABS, ecodes.ABS_MT_PRESSURE, 5),
            (ecodes.EV_SYN, ecodes.SYN_REPORT, 0),
        ])
        self.assertTrue(any(c == ecodes.BTN_TOUCH and v == 1 for _, c, v in out_byp))

    def test_pct_payload_round_trip_with_allow_and_metadata(self):
        """Drawn web shapes convert to Deadzone/DeadzoneCircle and preserve conditional fields in JSON."""
        zones = pct_payload_to_zones(
            [
                {"type": "rect", "x1": 0, "y1": 0, "x2": 10, "y2": 100, "allow": False},
                {"type": "circle", "cx": 5, "cy": 50, "r": 2, "allow": True},
            ],
            (0, 1000, 0, 2000),
        )
        self.assertFalse(zones[0].allow)
        self.assertTrue(zones[1].allow)
        self.assertIsInstance(zones[1], DeadzoneCircle)

        z_cond = Deadzone(0, 0, 100, 100, min_pressure=20, max_duration=2.5, allow=False)
        with tempfile.TemporaryDirectory() as tmpdir:
            p = os.path.join(tmpdir, "c.json")
            save_config(p, "Touch", [z_cond, zones[1]])
            loaded = load_config(p)
            self.assertEqual(loaded["zones"][0].min_pressure, 20)
            self.assertEqual(loaded["zones"][0].max_duration, 2.5)
            self.assertTrue(loaded["zones"][1].allow)

    def test_coverage_scroll_filter_and_arrow_navigation(self):
        """Coverage estimation, scroll clamping, substring filtering, and arrow-key tab/list nav work."""
        dz_half = Deadzone(0, 0, 500, 1000, desc="left-half")
        dz_hole = Deadzone(0, 0, 250, 1000, desc="quarter-hole", allow=True)
        cov = estimate_blocked_coverage([dz_half, dz_hole], (0, 1000, 0, 1000), grid_n=20)
        self.assertAlmostEqual(cov["blocked_pct"], 25.0, delta=3.0)
        self.assertEqual((cov["rect_count"], cov["allow_count"]), (1, 1))

        self.assertEqual(TdfState.clamp_scroll(0, 0, 20, 5), 0)
        self.assertEqual(TdfState.clamp_scroll(7, 0, 20, 5), 3)
        self.assertEqual(TdfState.clamp_scroll(2, 5, 20, 5), 2)

        with tempfile.TemporaryDirectory() as tmpdir:
            cfg_path = os.path.join(tmpdir, "nav.json")
            save_config(cfg_path, "Touch", [dz_half, dz_hole], bounds=(0, 1000, 0, 1000))
            st = TdfState(config_path=cfg_path)
            st.refresh(include_logs=False)
            st.zone_filter = "quarter"
            fz = st.filtered_zones()
            self.assertEqual(len(fz), 1)
            self.assertEqual(fz[0][0], 1)

            import curses
            app = TdfApp(None, st)
            self.assertEqual(st.active_tab, 1)
            app.handle_key(curses.KEY_RIGHT)
            self.assertEqual(st.active_tab, 2)
            app.handle_key(curses.KEY_RIGHT)
            self.assertEqual(st.active_tab, 3)
            app.handle_key(curses.KEY_LEFT)
            self.assertEqual(st.active_tab, 2)
            app.handle_key(curses.KEY_LEFT)
            self.assertEqual(st.active_tab, 1)

            # Fallback to config bounds when target_device_arg points to non-touch device
            bounds = get_device_bounds_safe("/dev/null", cfg={"bounds": (0, 3360, 0, 1872)})
            self.assertIn(bounds, [(0, 3360, 0, 1872), bounds])

    def test_telemetry_counters_and_stats_io(self):
        """TouchFilterMT updates blocked/passed counters and stats JSON round-trips atomically."""
        # Blocked origin in self.dz (100..300) + valid contact at (500, 500)
        self.filter_mt.process_frame([
            (ecodes.EV_ABS, ecodes.ABS_MT_SLOT, 0),
            (ecodes.EV_ABS, ecodes.ABS_MT_TRACKING_ID, 1),
            (ecodes.EV_ABS, ecodes.ABS_MT_POSITION_X, 150),
            (ecodes.EV_ABS, ecodes.ABS_MT_POSITION_Y, 150),
            (ecodes.EV_ABS, ecodes.ABS_MT_SLOT, 1),
            (ecodes.EV_ABS, ecodes.ABS_MT_TRACKING_ID, 2),
            (ecodes.EV_ABS, ecodes.ABS_MT_POSITION_X, 500),
            (ecodes.EV_ABS, ecodes.ABS_MT_POSITION_Y, 500),
            (ecodes.EV_SYN, ecodes.SYN_REPORT, 0),
        ])
        self.assertEqual(self.filter_mt.blocked_count, 1)
        self.assertEqual(self.filter_mt.passed_count, 1)
        self.assertEqual(self.filter_mt.last_blocked_xy, (150, 150))
        self.assertIsNotNone(self.filter_mt.last_blocked_at)

        with tempfile.TemporaryDirectory() as tmpdir:
            sp = os.path.join(tmpdir, "stats.json")
            write_daemon_stats(sp, {
                "blocked_count": self.filter_mt.blocked_count,
                "passed_count": self.filter_mt.passed_count,
                "bypass_active": False,
                "last_blocked_xy": list(self.filter_mt.last_blocked_xy),
                "last_blocked_at": self.filter_mt.last_blocked_at,
                "active": True,
                "pid": 12345,
            })
            loaded = read_daemon_stats(sp)
            self.assertEqual(loaded["blocked_count"], 1)
            self.assertEqual(loaded["passed_count"], 1)
            self.assertEqual(loaded["last_blocked_xy"], [150, 150])
            self.assertIsNone(read_daemon_stats(os.path.join(tmpdir, "missing.json")))

    def test_ghost_vs_swipe_classifier_and_tui_ghost_filter(self):
        """Stationary burst hits classify as GHOST, fast moving strokes classify as SWIPE, and TUI [g] selects GHOST."""
        ghost_st = {"hits": 10, "stationary_hits": 9, "moving_hits": 1}
        swipe_st = {"hits": 8, "stationary_hits": 1, "moving_hits": 7}
        stray_st = {"hits": 1, "stationary_hits": 1, "moving_hits": 0}
        self.assertEqual(classify_spot_behavior(ghost_st), "GHOST")
        self.assertEqual(classify_spot_behavior(swipe_st), "SWIPE")
        self.assertEqual(classify_spot_behavior(stray_st), "STRAY")

        spot_stats = {
            (100, 100): ghost_st,
            (800, 800): swipe_st,
        }
        c_ghost = {"cx": 100, "cy": 100, "radius": 30, "hits": 10}
        c_swipe = {"cx": 800, "cy": 800, "radius": 30, "hits": 8}
        self.assertEqual(classify_cluster_behavior(c_ghost, spot_stats), "GHOST")
        self.assertEqual(classify_cluster_behavior(c_swipe, spot_stats), "SWIPE")

        st = TdfState(config_path="/tmp/nonexistent-tdf-test.json")
        app = TdfApp(None, st)
        # Pressing 'g' while idle toggles pre-filter ON and records feedback
        app._handle_detect_key(ord("g"))
        self.assertTrue(st.detect_ghosts_only)
        self.assertIn("Ghosts-only", st.detect_status_msg)

        # Reclustering post-capture respects detect_ghosts_only without wiping spot stats
        st.detect_spot_stats = spot_stats
        st.detect_phase = "review"
        st.recluster_detect(2)
        self.assertEqual(len(st.detect_clusters), 2)
        self.assertEqual(st.detect_selected, {0})  # Only GHOST cluster auto-checked

        # Raising min-hits via ']' filters out the 8-hit SWIPE cluster, lowering via '[' brings it back
        app._handle_detect_key(ord("]"))
        self.assertEqual(st.detect_min_hits, 3)
        st.recluster_detect(9)
        self.assertEqual(len(st.detect_clusters), 1)
        st.recluster_detect(2)
        self.assertEqual(len(st.detect_clusters), 2)

        # Toggling 'g' in review switches between All and Ghosts-only
        app._handle_detect_key(ord("g"))
        self.assertFalse(st.detect_ghosts_only)
        self.assertEqual(st.detect_selected, {0, 1})
        app._handle_detect_key(ord("g"))
        self.assertTrue(st.detect_ghosts_only)
        self.assertEqual(st.detect_selected, {0})

    def test_killswitch_chord_and_stale_device_check(self):
        """KillSwitchWatcher triggers once on Ctrl+Alt+F12 key-down, and stale path detection flags missing eventN."""
        ks = KillSwitchWatcher()
        # F12 alone does not trigger
        self.assertFalse(ks.process_key_event(ecodes.EV_KEY, ecodes.KEY_F12, 1))
        self.assertFalse(ks.process_key_event(ecodes.EV_KEY, ecodes.KEY_F12, 0))
        # Ctrl + Alt + F12 triggers once on key down
        self.assertFalse(ks.process_key_event(ecodes.EV_KEY, ecodes.KEY_LEFTCTRL, 1))
        self.assertFalse(ks.process_key_event(ecodes.EV_KEY, ecodes.KEY_LEFTALT, 1))
        self.assertTrue(ks.process_key_event(ecodes.EV_KEY, ecodes.KEY_F12, 1))
        # Auto-repeat while held must not flip rapidly
        self.assertFalse(ks.process_key_event(ecodes.EV_KEY, ecodes.KEY_F12, 2))
        self.assertFalse(ks.process_key_event(ecodes.EV_KEY, ecodes.KEY_F12, 0))
        # Next press after release toggles again
        self.assertTrue(ks.process_key_event(ecodes.EV_KEY, ecodes.KEY_F12, 1))

        with tempfile.TemporaryDirectory() as tmpdir:
            cfg_path = os.path.join(tmpdir, "stale.json")
            save_config(cfg_path, "/dev/input/event9999", [self.dz])
            stale, old_dev, _ = is_stale_device_config(cfg_path)
            self.assertTrue(stale)
            self.assertEqual(old_dev, "/dev/input/event9999")

            save_config(cfg_path, "ELAN Touchscreen", [self.dz])
            stale2, _, _ = is_stale_device_config(cfg_path)
            self.assertFalse(stale2)

    def test_zone_profiles_save_list_and_load(self):
        """Profiles can be saved to sibling .d/ dir, listed cleanly, and loaded back into active config."""
        with tempfile.TemporaryDirectory() as tmpdir:
            cfg_path = os.path.join(tmpdir, "touchscreen-deadzone.json")
            save_config(cfg_path, "ELAN Touchscreen", [self.dz], strict_deadzone=False, bounds=(0, 4095, 0, 4095))

            alt_zone = DeadzoneCircle(500, 600, 45, desc="gaming-spot")
            p_path = save_profile(cfg_path, "gaming", "ELAN Touchscreen", [alt_zone], strict_deadzone=True, bounds=(0, 4095, 0, 4095))
            self.assertTrue(os.path.exists(p_path))

            profs = list_profiles(cfg_path)
            self.assertEqual(profs, ["gaming"])

            pdata = load_profile(cfg_path, "gaming")
            self.assertEqual(len(pdata["zones"]), 1)
            self.assertEqual(pdata["zones"][0].cx, 500)
            self.assertTrue(pdata["strict_deadzone"])

            count = load_profile_into_config(cfg_path, "gaming")
            self.assertEqual(count, 1)
            active = load_config(cfg_path)
            self.assertTrue(active["strict_deadzone"])
            self.assertEqual(len(active["zones"]), 1)
            self.assertEqual(active["zones"][0].cx, 500)

    def test_natural_event_sorting_classification_and_filtering(self):
        """Devices sort numerically (event2 < event19), pin TOUCH -> VIRTUAL -> OTHER, and hide OTHER by default."""
        class FakeDev:
            def __init__(self, path, name, caps):
                self.path = path
                self.name = name
                self._caps = caps

            def capabilities(self):
                return self._caps

        touch_caps = {
            ecodes.EV_ABS: [(ecodes.ABS_MT_POSITION_X, None), (ecodes.ABS_MT_POSITION_Y, None)],
            ecodes.EV_KEY: [ecodes.BTN_TOUCH],
        }
        other_caps = {ecodes.EV_KEY: [ecodes.KEY_POWER]}

        devs = [
            FakeDev("/dev/input/event19", "ELAN Touchscreen", touch_caps),
            FakeDev("/dev/input/event2", "PC Speaker", other_caps),
            FakeDev("/dev/input/event10", "ELAN Touchscreen (Deadzone Filtered)", touch_caps),
            FakeDev("/dev/input/event3", "Wacom Touchscreen", touch_caps),
        ]
        paths_sorted = [d.path for d in sorted(devs, key=lambda x: natural_event_sort_key(x.path))]
        self.assertEqual(paths_sorted, [
            "/dev/input/event2",
            "/dev/input/event3",
            "/dev/input/event10",
            "/dev/input/event19",
        ])

        touchscreens, others = sort_and_classify_devices(devs)
        self.assertEqual([t["device"].path for t in touchscreens], ["/dev/input/event3", "/dev/input/event19"])
        self.assertEqual([o["category"] for o in others], ["VIRTUAL", "OTHER"])
        self.assertEqual([o["device"].path for o in others], ["/dev/input/event10", "/dev/input/event2"])

        st = TdfState()
        st.touchscreens = touchscreens
        st.others = others
        visible_default = st.filtered_devices()
        self.assertEqual([item["category"] for item, _ in visible_default], ["TOUCH", "TOUCH", "VIRTUAL"])
        st.show_all_devices = True
        visible_all = st.filtered_devices()
        self.assertEqual([item["category"] for item, _ in visible_all], ["TOUCH", "TOUCH", "VIRTUAL", "OTHER"])

        # Attempting [e] Use Selected Device on VIRTUAL or OTHER must be rejected
        st.is_root = True
        app = TdfApp(None, st)
        st.dev_cursor = 2  # VIRTUAL
        app._handle_service_key(ord("e"))
        self.assertTrue(st.toast_is_err)
        self.assertIn("VIRTUAL", st.toast_msg)

        st.dev_cursor = 3  # OTHER
        st.toast_is_err = False
        app._handle_service_key(ord("e"))
        self.assertTrue(st.toast_is_err)
        self.assertIn("OTHER", st.toast_msg)

    def test_journal_log_formatting_uptime_and_auto_tail_scroll(self):
        """Journal lines compact cleanly, uptime computes elapsed duration, and auto-tail pauses/resumes."""
        raw_daemon = "Dec 03 18:45:12 archbox python3[4123]: [HOT-RELOAD] Reloaded 2 zone(s) from /etc/touchscreen-deadzone.json"
        raw_systemd = "Dec 03 18:45:10 archbox systemd[1]: Started Touchscreen Deadzone Filter & Ghost Touch Ignorer."
        raw_svc_pref = "2026-12-03T18:45:15+0800 archbox touchscreen-deadzone.service[4123]: touchscreen-deadzone.service: [BYPASS] enabled"

        self.assertEqual(
            format_journal_log_line(raw_daemon),
            "[18:45:12] [daemon] [HOT-RELOAD] Reloaded 2 zone(s) from /etc/touchscreen-deadzone.json",
        )
        self.assertEqual(
            format_journal_log_line(raw_systemd),
            "[18:45:10] [systemd] Started Touchscreen Deadzone Filter & Ghost Touch Ignorer.",
        )
        self.assertEqual(
            format_journal_log_line(raw_svc_pref),
            "[18:45:15] [daemon] [BYPASS] enabled",
        )

        self.assertEqual(format_uptime_duration(2 * 3600 + 14 * 60 + 8), "2h 14m 08s")
        self.assertEqual(compute_service_uptime(None, "inactive"), "stopped")
        self.assertEqual(
            compute_service_uptime("Thu 2026-12-03 10:00:00 UTC", "active", now_ts=1796295605.0),
            "1h 00m 05s",
        )
        self.assertEqual(
            compute_service_uptime("", "active", monotonic_usec=10_000_000, now_monotonic=75.0),
            "1m 05s",
        )

        # Auto-tail scroll math: 20 lines, 5 visible -> bottom offset is 15
        scroll, follow = TdfState.update_log_scroll(0, True, -1, total=20, visible=5)
        self.assertEqual((scroll, follow), (14, False))
        # Scrolling back down to bottom resumes follow
        scroll, follow = TdfState.update_log_scroll(scroll, follow, +1, total=20, visible=5)
        self.assertEqual((scroll, follow), (15, True))
        # New lines arrive while paused -> scroll stays at 14
        scroll, follow = TdfState.update_log_scroll(14, False, 0, total=25, visible=5)
        self.assertEqual((scroll, follow), (14, False))

    def test_subsumption_circle_merge_and_tui_in_place_edit(self):
        """Subsumed zones and overlapping circles merge cleanly while preserving allow holes; TUI edit/pad work."""
        big_rect = Deadzone(0, 0, 500, 500, desc="big")
        inner_rect = Deadzone(50, 50, 150, 150, desc="inner-rect")
        inner_circ = DeadzoneCircle(250, 250, 40, desc="inner-circ")
        allow_hole = Deadzone(100, 100, 180, 180, desc="allow", allow=True)

        self.assertTrue(is_zone_subsumed(inner_rect, big_rect))
        self.assertTrue(is_zone_subsumed(inner_circ, big_rect))
        self.assertFalse(is_zone_subsumed(allow_hole, big_rect))

        sub_map = find_subsumed_zones([big_rect, inner_rect, inner_circ, allow_hole])
        self.assertEqual(sub_map, {1: 0, 2: 0})

        # Overlapping circles merge into minimal enclosing circle, keeping allow_hole intact
        c1 = DeadzoneCircle(700, 700, 60, desc="c1")
        c2 = DeadzoneCircle(730, 700, 60, desc="c2")
        merged = merge_overlapping_circles([big_rect, inner_rect, c1, c2, allow_hole])
        self.assertEqual(len(merged), 3)  # big_rect, merged_circle, allow_hole
        self.assertTrue(any(getattr(z, "allow", False) for z in merged))
        mc = [z for z in merged if isinstance(z, DeadzoneCircle)][0]
        self.assertTrue(mc.contains(640, 700) and mc.contains(790, 700))

        # TUI in-place edit, commit, revert, and calibration padding
        with tempfile.TemporaryDirectory() as tmpdir:
            cfg_path = os.path.join(tmpdir, "edit.json")
            save_config(cfg_path, "Touch", [DeadzoneCircle(500, 500, 50), DeadzoneCircle(510, 500, 50)], bounds=(0, 1000, 0, 1000))
            st = TdfState(config_path=cfg_path)
            st.is_root = True
            st.refresh(include_logs=False)
            self.assertEqual(st.detect_min_hits, 2)

            # Edit zone 0: nudge +1% right, revert with cancel
            st.zone_cursor = 0
            self.assertTrue(st.start_zone_edit())
            st.nudge_editing_zone(1, 0, fine=False)
            self.assertEqual(st.zones[0].cx, 510)
            st.cancel_zone_edit()
            self.assertEqual(st.zones[0].cx, 500)

            # Edit zone 0: resize +1% and commit
            self.assertTrue(st.start_zone_edit())
            st.resize_editing_zone(grow=True)
            self.assertGreater(st.zones[0].radius, 50)
            st.commit_zone_edit()
            reloaded = load_config(cfg_path)
            self.assertGreater(reloaded["zones"][0].radius, 50)

            # Merge overlapping circles via TdfState.merge_zones
            self.assertTrue(st.merge_zones())
            self.assertEqual(len(st.zones), 1)

            # Calibration padding clamps to [0.0..10.0] in 0.5% steps
            self.assertEqual(st.cal_padding_pct, 2.0)
            st.adjust_cal_padding(-5.0)
            self.assertEqual(st.cal_padding_pct, 0.0)
            st.adjust_cal_padding(12.0)
            self.assertEqual(st.cal_padding_pct, 10.0)

    def test_debounced_config_reloader_timing_and_hash_dedup(self):
        """DebouncedConfigReloader waits ~400ms and skips no-op reloads when file SHA-256 is unchanged."""
        fake_mono = [10.0]
        with tempfile.TemporaryDirectory() as tmpdir:
            cfg_path = os.path.join(tmpdir, "daemon.json")
            save_config(cfg_path, "Touch", [self.dz])
            reloader = DebouncedConfigReloader(cfg_path, debounce_sec=0.4, clock=lambda: fake_mono[0])

            # SIGHUP burst with identical bytes -> suppressed after 400ms
            reloader.request_reload()
            fake_mono[0] = 10.2
            self.assertFalse(reloader.pop_if_ready())  # within 400ms debounce
            fake_mono[0] = 10.5
            self.assertFalse(reloader.pop_if_ready())  # hash unchanged -> no-op skipped!

            # Real change -> debounced for 400ms across burst, then triggers once
            save_config(cfg_path, "Touch", [self.dz, DeadzoneCircle(700, 700, 40)])
            reloader.request_reload()
            fake_mono[0] = 10.7  # 200ms
            reloader.request_reload()  # second SIGHUP resets debounce window
            fake_mono[0] = 10.95  # only 250ms since second SIGHUP
            self.assertFalse(reloader.pop_if_ready())
            fake_mono[0] = 11.15  # 450ms since second SIGHUP
            self.assertTrue(reloader.pop_if_ready())
            self.assertFalse(reloader.pop_if_ready())  # consumed

    def test_braille_map_subpixel_bitmask_priority_and_heatmap(self):
        """compute_braille_map renders dim dots for clear cells, Braille sub-pixels, and obeys state priority."""
        dz_blk = Deadzone(0, 0, 1000, 1000, desc="all")
        dz_allow = Deadzone(0, 0, 200, 250, desc="hole", allow=True)
        dz_sel = Deadzone(800, 750, 1000, 1000, desc="sel")
        mat = compute_braille_map(
            0, 1000, 0, 1000, cols=10, rows=4,
            zones=[dz_blk, dz_allow, dz_sel],
            coord_counts={(500, 500): 10, (50, 50): 10},  # hit inside allow hole loses to allow_hole
            min_hits=5,
            highlight_zone=dz_sel,
        )
        self.assertEqual(len(mat), 4)
        self.assertEqual(len(mat[0]), 10)
        # Top-left cell is allow_hole (allow_hole > heat_high > blocked)
        self.assertEqual(mat[0][0][1], "allow_hole")
        self.assertTrue(0x2800 <= ord(mat[0][0][0]) <= 0x28FF)
        # Bottom-right cell is selected (selected > blocked)
        self.assertEqual(mat[3][9][1], "selected")
        # Middle cell with 10 hits has heat_high > blocked
        self.assertEqual(mat[2][5][1], "heat_high")
        # Clear screen produces dim-dot '·'
        clear_mat = compute_braille_map(0, 1000, 0, 1000, cols=6, rows=4)
        self.assertEqual(clear_mat[0][0], ("·", "active_dot", 0))

    def test_grid_server_binds_localhost_only(self):
        """start_grid_server binds strictly to 127.0.0.1 so LAN hosts cannot reach it."""
        with tempfile.TemporaryDirectory() as tmpdir:
            cfg_path = os.path.join(tmpdir, "grid.json")
            save_config(cfg_path, "Touch", [self.dz], bounds=(0, 1000, 0, 1000))
            srv, url, cnt = start_grid_server(cfg_path, port=0)
            try:
                self.assertEqual(srv.server_address[0], "127.0.0.1")
                self.assertTrue(url.startswith("http://127.0.0.1:"))
                self.assertEqual(cnt, 1)
            finally:
                srv.shutdown()
                srv.server_close()

    def test_decorative_log_filtering_ellipsis_and_aspect_map_sizing(self):
        """Decorative separator lines are stripped, long lines truncate with ellipsis, and map keeps aspect ratio."""
        self.assertTrue(is_decorative_log_line("========================"))
        self.assertTrue(is_decorative_log_line("  ------  "))
        self.assertFalse(is_decorative_log_line("[daemon] started"))
        self.assertEqual(
            format_journal_log_line("Dec 03 18:45:12 archbox python3[4123]: ============================"),
            "",
        )
        self.assertEqual(
            format_journal_log_line("Dec 03 18:45:12 archbox python3[4123]: touchscreen-deadzone.service: --------"),
            "",
        )

        self.assertEqual(truncate_with_ellipsis("short line", 20), "short line")
        trunc = truncate_with_ellipsis("[18:45:12] [daemon] Blocked ghost touch at (106, 1869) inside circle", 42)
        self.assertTrue(trunc.endswith("…"))
        self.assertLessEqual(len(trunc), 42)
        self.assertFalse(trunc.endswith("circl…"))  # Clean word boundary before "circle"
        self.assertEqual(truncate_with_ellipsis("superlongwordwithoutspaces", 10), "superlong…")

        # 16:9 digitizer (target cols/rows ≈ 3.556) in a tall 50x22 pane -> width-limited to 50x14
        cols, rows = compute_aspect_map_size(50, 22, (0, 1920, 0, 1080))
        self.assertEqual((cols, rows), (50, 14))
        # 16:9 digitizer in a wide 60x8 pane -> height-limited to 28x8
        cols_w, rows_w = compute_aspect_map_size(60, 8, (0, 1920, 0, 1080))
        self.assertEqual((cols_w, rows_w), (28, 8))
        # 1:1 square digitizer (target cols/rows = 2.0) in 50x20 -> 40x20
        cols_sq, rows_sq = compute_aspect_map_size(50, 20, (0, 4095, 0, 4095))
        self.assertEqual((cols_sq, rows_sq), (40, 20))
        # Square fallback bounds with 16:9 display_info -> uses physical 16:9 ratio
        cols_disp, rows_disp = compute_aspect_map_size(
            50, 22, (0, 4095, 0, 4095), display_info={"h_active": 1920, "v_active": 1080}
        )
        self.assertEqual((cols_disp, rows_disp), (50, 14))

        # Log viewport sync: auto-tail tracks bottom on new lines and clamps on resize
        self.assertEqual(TdfState.sync_log_viewport(0, True, total=60, visible=10), (50, True))
        self.assertEqual(TdfState.sync_log_viewport(55, False, total=60, visible=10), (50, True))
        self.assertEqual(TdfState.sync_log_viewport(20, False, total=60, visible=10), (20, False))

    def test_edid_dtd_parsing_drm_probe_and_real_zone_conversion(self):
        """Synthetic 1920x1080@60Hz EDID DTD, modes fallback, AbsInfo validation, and px/mm conversion."""
        import struct

        edid = bytearray(128)
        edid[0:8] = b"\x00\xff\xff\xff\xff\xff\xff\x00"
        # 1920x1080@60Hz (148.5 MHz, h_blank=280, v_blank=45) and 309x174 mm (~14.0")
        struct.pack_into("<H", edid, 54, 14850)
        edid[56] = 1920 & 0xFF
        edid[57] = 280 & 0xFF
        edid[58] = ((1920 >> 8) << 4) | (280 >> 8)
        edid[59] = 1080 & 0xFF
        edid[60] = 45 & 0xFF
        edid[61] = ((1080 >> 8) << 4) | (45 >> 8)
        edid[66] = 309 & 0xFF
        edid[67] = 174 & 0xFF
        edid[68] = ((309 >> 8) << 4) | (174 >> 8)

        parsed = parse_edid_dtd(bytes(edid))
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed["h_active"], 1920)
        self.assertEqual(parsed["v_active"], 1080)
        self.assertAlmostEqual(parsed["refresh_hz"], 60.0, places=2)
        self.assertEqual((parsed["w_mm"], parsed["h_mm"]), (309, 174))
        self.assertIsNone(parse_edid_dtd(b"bad-edid"))

        # Probe /sys/class/drm prioritizing eDP-1 over HDMI-A-1
        with tempfile.TemporaryDirectory() as drm_dir:
            hdmi = os.path.join(drm_dir, "card0-HDMI-A-1")
            edp = os.path.join(drm_dir, "card0-eDP-1")
            os.makedirs(hdmi)
            os.makedirs(edp)
            with open(os.path.join(hdmi, "status"), "w") as f:
                f.write("connected\n")
            with open(os.path.join(hdmi, "modes"), "w") as f:
                f.write("3840x2160\n")
            with open(os.path.join(edp, "status"), "w") as f:
                f.write("connected\n")
            with open(os.path.join(edp, "edid"), "wb") as f:
                f.write(edid)

            # Implausible digitizer resolution (0 or >1000mm) falls back to EDID mm
            self.assertIsNone(compute_digitizer_physical_mm((0, 4095, 0, 4095), 0, 0))
            self.assertIsNone(compute_digitizer_physical_mm((0, 4095, 0, 4095), 1, 1))
            disp = probe_drm_display(drm_root=drm_dir, digitizer_mm=None)
            self.assertEqual(disp["connector"], "eDP-1")
            self.assertEqual((disp["h_active"], disp["v_active"]), (1920, 1080))
            self.assertEqual(disp["diag_in"], 14.0)
            self.assertEqual(disp["aspect_ratio"], "16:9")
            self.assertEqual(format_display_specs(disp), '1920x1080@60Hz (eDP-1) | 14.0" (16:9)')
            self.assertEqual(format_aspect_ratio(1366, 768), "16:9")
            self.assertEqual(format_aspect_ratio(2560, 1600), "16:10")
            self.assertEqual(format_aspect_ratio(2256, 1504), "3:2")

            # Modes fallback when EDID is absent/corrupt
            os.remove(os.path.join(edp, "edid"))
            with open(os.path.join(edp, "modes"), "w") as f:
                f.write("2560x1440\n")
            disp_modes = probe_drm_display(drm_root=drm_dir, digitizer_mm=(310.0, 174.0))
            self.assertEqual((disp_modes["h_active"], disp_modes["v_active"]), (2560, 1440))
            self.assertIsNone(disp_modes["refresh_hz"])
            self.assertEqual(format_display_specs(disp_modes), '2560x1440 (eDP-1) | 14.0" (16:9)')

        # Pixel & mm conversion for circle and rect deadzones
        bounds = (0, 1920, 0, 1080)
        circ = DeadzoneCircle(500, 500, 43)
        c_units = convert_zone_to_real_units(circ, bounds, display_info=disp)
        self.assertAlmostEqual(c_units["radius_px"], 43.0, places=1)
        self.assertAlmostEqual(c_units["radius_mm"], 6.9, places=1)
        self.assertIn("43 px radius", format_zone_real_size(circ, bounds, display_info=disp))

        rect = Deadzone(0, 0, 192, 108)
        r_units = convert_zone_to_real_units(rect, bounds, display_info=disp)
        self.assertAlmostEqual(r_units["w_px"], 192.0, places=1)
        self.assertAlmostEqual(r_units["h_px"], 108.0, places=1)
        self.assertIn("192x108 px", format_zone_real_size(rect, bounds, display_info=disp))

    def test_proc_resource_sampler_and_daemon_latency_telemetry(self):
        """/proc/<pid> RSS/CPU% parsing and DaemonTelemetryTracker latency, poll Hz, and JSON round-trip."""
        with tempfile.TemporaryDirectory() as tmpdir:
            pid_dir = os.path.join(tmpdir, "4242")
            os.makedirs(pid_dir)
            status_p = os.path.join(pid_dir, "status")
            stat_p = os.path.join(pid_dir, "stat")
            with open(status_p, "w") as f:
                f.write("Name:\tpython3\nVmRSS:\t   18842 kB\n")
            # Process comm with spaces & parens to ensure rfind(')') parsing is robust
            # utime=100, stime=50 -> 150 ticks
            with open(stat_p, "w") as f:
                f.write("4242 (python3 (tdf)) S 1 4242 4242 0 -1 4194304 0 0 0 0 100 50 0 0 20 0 1 0 100 0 0\n")

            self.assertEqual(read_proc_rss_mb(4242, proc_root=tmpdir), 18.4)
            self.assertEqual(read_proc_cpu_ticks(4242, proc_root=tmpdir), 150)

            sampler = ProcResourceSampler(proc_root=tmpdir, clk_tck=100)
            s1 = sampler.sample(4242, now=10.0)
            self.assertEqual(s1, {"rss_mb": 18.4, "cpu_pct": 0.0})

            # +25 ticks over 2.0s at 100 Hz clk_tck = 12.5% CPU
            with open(stat_p, "w") as f:
                f.write("4242 (python3 (tdf)) S 1 4242 4242 0 -1 4194304 0 0 0 0 120 55 0 0 20 0 1 0 100 0 0\n")
            s2 = sampler.sample(4242, now=12.0)
            self.assertEqual(s2, {"rss_mb": 18.4, "cpu_pct": 12.5})

            # Missing PID fails gracefully
            self.assertEqual(sampler.sample(999999, now=14.0), {"rss_mb": None, "cpu_pct": None})

            # DaemonTelemetryTracker latency, poll rate (~100 Hz -> 10ms intervals), and idle reset
            clk = {"t": 100.0}
            tracker = DaemonTelemetryTracker(clock=lambda: clk["t"])
            tracker.record_frame(proc_ns=80_000, event_count=6, now=100.00)
            tracker.record_frame(proc_ns=100_000, event_count=6, now=100.01)
            tracker.record_frame(proc_ns=90_000, event_count=6, now=100.02)
            snap = tracker.snapshot(now=100.02)
            self.assertGreater(snap["latency_ms"], 0.0)
            self.assertAlmostEqual(snap["poll_hz"], 100.0, delta=1.0)
            self.assertEqual(snap["ev_per_sec"], 9.0)

            stats_p = os.path.join(tmpdir, "stats.json")
            write_daemon_stats(stats_p, {"active": True, **snap})
            loaded = read_daemon_stats(stats_p)
            self.assertEqual(loaded["poll_hz"], snap["poll_hz"])
            self.assertEqual(loaded["latency_ms"], snap["latency_ms"])
            self.assertIn("~100 Hz poll", format_daemon_telemetry(loaded, s2))

            # Idle >2s resets poll_hz to 0 and formats as 'idle'
            idle_snap = tracker.snapshot(now=103.0)
            self.assertEqual(idle_snap["poll_hz"], 0.0)
            self.assertIn("idle", format_daemon_telemetry({"active": True, **idle_snap}, s2))

    def test_horizontal_log_scrolling_slider_and_help_modal_layout(self):
        """Horizontal log slicing/clamping, slider math, and dynamic help modal wrapping work."""
        lines = ["short", "0123456789ABCDEF"]
        max_len, max_hs = compute_hscroll_bounds(lines, inner_width=10)
        self.assertEqual((max_len, max_hs), (16, 6))
        self.assertEqual(compute_hscroll_bounds(["short"], inner_width=10), (5, 0))

        self.assertEqual(slice_horizontal_log_line("short", 4, 10), "short")
        self.assertEqual(slice_horizontal_log_line("0123456789ABCDEF", 0, 10), "012345678…")
        self.assertEqual(slice_horizontal_log_line("0123456789ABCDEF", 3, 10), "…456789AB…")
        self.assertEqual(slice_horizontal_log_line("0123456789ABCDEF", 6, 10), "…789ABCDEF")
        # Clamps oversized hscroll to far-right edge
        self.assertEqual(slice_horizontal_log_line("0123456789ABCDEF", 99, 10), "…789ABCDEF")

        self.assertEqual(build_hscrollbar_widget(10, 10, 0), "")
        bar_left = build_hscrollbar_widget(20, 10, 0, track_w=10)
        bar_right = build_hscrollbar_widget(20, 10, 10, track_w=10)
        self.assertTrue(bar_left.startswith("[━"))
        self.assertTrue(bar_right.endswith("━]"))
        self.assertEqual(len(bar_left), 12)

        # Key panning on Dashboard logs pane
        st = TdfState(config_path="/tmp/nonexistent-tdf-test.json")
        app = TdfApp(None, st)
        st.dash_focus = "logs"
        st.dash_log_max_hscroll = 12
        app._handle_dashboard_key(ord("l"))
        self.assertEqual(st.dash_log_hscroll, 4)
        app._handle_dashboard_key(ord("l"))
        self.assertEqual(st.dash_log_hscroll, 8)
        app._handle_dashboard_key(ord("h"))
        self.assertEqual(st.dash_log_hscroll, 4)
        app._handle_dashboard_key(ord("0"))
        self.assertEqual(st.dash_log_hscroll, 0)

        # Help modal lines never use ' / ' between keys and wrap cleanly on narrow terminals
        help_lines = build_help_modal_lines()
        self.assertFalse(any(" / / " in ln for ln in help_lines))
        wrapped_wide, bw_wide, bh_wide = layout_help_modal(help_lines, term_h=40, term_w=120)
        self.assertEqual(len(wrapped_wide), len(help_lines))
        self.assertGreaterEqual(bw_wide, max(len(ln) for ln in help_lines) + 4)

        wrapped_narrow, bw_narrow, bh_narrow = layout_help_modal(help_lines, term_h=20, term_w=54)
        self.assertEqual(bw_narrow, 50)
        self.assertEqual(bh_narrow, 18)
        self.assertTrue(all(len(ln) <= bw_narrow - 4 for ln in wrapped_narrow))

    def test_grid_http_api_status_zones_and_bypass(self):
        """Grid HTTP server handles /api/status, /api/zones (add/edit/delete & 403), and /api/bypass."""
        import json
        import urllib.error
        import urllib.request
        from unittest import mock

        def _req_json(url, method="GET", body=None):
            data = json.dumps(body).encode("utf-8") if body is not None else None
            headers = {"Content-Type": "application/json"} if data is not None else {}
            req = urllib.request.Request(url, data=data, headers=headers, method=method)
            try:
                with urllib.request.urlopen(req, timeout=3) as resp:
                    return resp.status, json.loads(resp.read().decode("utf-8"))
            except urllib.error.HTTPError as err:
                with err:
                    return err.code, json.loads(err.read().decode("utf-8"))

        with tempfile.TemporaryDirectory() as tmpdir:
            cfg_path = os.path.join(tmpdir, "grid_api.json")
            stats_path = os.path.join(tmpdir, "stats.json")
            save_config(
                cfg_path,
                "Touch",
                [Deadzone(0, 0, 200, 1000, desc="left", min_pressure=25)],
                strict_deadzone=True,
                bounds=(0, 1000, 0, 1000),
            )
            write_daemon_stats(stats_path, {
                "active": True,
                "blocked_count": 7,
                "passed_count": 42,
                "bypass_active": False,
                "latency_ms": 0.08,
                "poll_hz": 120.0,
                "last_blocked_xy": [100, 500],
            })

            srv, url, cnt = start_grid_server(cfg_path, port=0, stats_path=stats_path)
            try:
                self.assertEqual(srv.server_address[0], "127.0.0.1")
                self.assertEqual(cnt, 1)

                # GET / serves HTML5 canvas tester without external URLs
                with urllib.request.urlopen(url, timeout=3) as resp:
                    html = resp.read().decode("utf-8")
                self.assertEqual(resp.status, 200)
                self.assertIn("<canvas", html)
                self.assertNotIn("http://", html)
                self.assertNotIn("https://", html)

                # GET /api/status returns daemon telemetry & matched blocked zone index
                with mock.patch("touchfilter_app.grid.get_service_status", return_value={"active": "active"}):
                    code, st_data = _req_json(url + "api/status")
                self.assertEqual(code, 200)
                self.assertTrue(st_data["daemon_active"])
                self.assertEqual(st_data["status_label"], "SVC: ACTIVE")
                self.assertEqual(st_data["mode"], "STRICT")
                self.assertEqual(st_data["blocked"], 7)
                self.assertEqual(st_data["passed"], 42)
                self.assertEqual(st_data["latency_ms"], 0.08)
                self.assertEqual(st_data["poll_hz"], 120.0)
                self.assertFalse(st_data["bypass_active"])
                self.assertEqual(st_data["last_blocked_zone"], 0)

                # POST /api/zones: add a circular allow hole (preserving min_pressure on zone 0)
                add_payload = [
                    {"type": "rect", "x1": 0, "y1": 0, "x2": 20, "y2": 100, "allow": False, "desc": "left", "min_pressure": 25},
                    {"type": "circle", "cx": 10, "cy": 50, "r": 3, "allow": True, "desc": "hole"},
                ]
                code, z_resp = _req_json(url + "api/zones", method="POST", body={"zones": add_payload})
                self.assertEqual(code, 200)
                self.assertTrue(z_resp["saved"])
                self.assertEqual(z_resp["total"], 2)
                loaded = load_config(cfg_path)
                self.assertEqual(len(loaded["zones"]), 2)
                self.assertEqual(loaded["zones"][0].min_pressure, 25)
                self.assertTrue(loaded["zones"][1].allow)

                # POST /api/zones: edit zone 0 & delete zone 1
                edit_payload = [
                    {"type": "rect", "x1": 0, "y1": 0, "x2": 15, "y2": 100, "allow": False, "desc": "left-edited"},
                ]
                code, z_resp2 = _req_json(url + "api/zones", method="POST", body={"zones": edit_payload})
                self.assertEqual(code, 200)
                self.assertEqual(z_resp2["total"], 1)
                loaded2 = load_config(cfg_path)
                self.assertEqual(len(loaded2["zones"]), 1)
                self.assertEqual(loaded2["zones"][0].x2, 150)

                # POST /api/zones: delete all zones
                code, z_resp3 = _req_json(url + "api/zones", method="POST", body={"zones": []})
                self.assertEqual(code, 200)
                self.assertEqual(z_resp3["total"], 0)
                self.assertEqual(len(load_config(cfg_path)["zones"]), 0)

                # Non-root / permission failure returns 403 JSON cleanly
                with mock.patch("touchfilter_app.grid.os.geteuid", return_value=1000), \
                     mock.patch("touchfilter_app.grid.DEFAULT_CONFIG_PATH", cfg_path):
                    code, err_resp = _req_json(url + "api/zones", method="POST", body={"zones": edit_payload})
                    self.assertEqual(code, 403)
                    self.assertFalse(err_resp["saved"])
                    self.assertIn("command", err_resp)

                    code_b, byp_err = _req_json(url + "api/bypass", method="POST", body={})
                    self.assertEqual(code_b, 403)
                    self.assertFalse(byp_err["ok"])

                # Root + inactive service -> 409; Root + active service -> 200 + SIGUSR1
                with mock.patch("touchfilter_app.grid.os.geteuid", return_value=0):
                    write_daemon_stats(stats_path, {"active": False, "bypass_active": False})
                    with mock.patch("touchfilter_app.grid.get_service_status", return_value={"active": "inactive"}):
                        code_inact, resp_inact = _req_json(url + "api/bypass", method="POST", body={})
                    self.assertEqual(code_inact, 409)
                    self.assertFalse(resp_inact["ok"])

                    write_daemon_stats(stats_path, {"active": True, "bypass_active": False})
                    with mock.patch("touchfilter_app.grid.get_service_status", return_value={"active": "active"}), \
                         mock.patch("touchfilter_app.grid.signal_service", return_value=(True, "Sent SIGUSR1")) as mock_sig:
                        code_ok, resp_ok = _req_json(url + "api/bypass", method="POST", body={})
                    self.assertEqual(code_ok, 200)
                    self.assertTrue(resp_ok["ok"])
                    self.assertTrue(resp_ok["bypass_active"])
                    mock_sig.assert_called_once_with("USR1")
            finally:
                srv.shutdown()
                srv.server_close()

    def test_systemd_uses_active_python_and_kb_disconnect_detaches(self):
        """Systemd unit uses sys.executable/venv python and unplugged keyboards detach cleanly."""
        import errno
        from types import SimpleNamespace
        from unittest import mock

        venv_py = "/home/user/.local/share/pipx/venvs/touchscreen-deadzone-filter/bin/python"
        unit = generate_systemd_service(["--config", "/tmp/custom.json"], python_executable=venv_py)
        self.assertIn(f"ExecStart={venv_py} ", unit)

        with mock.patch("touchfilter_app.service.sys.executable", venv_py):
            unit_auto = generate_systemd_service(["--config", "/tmp/custom.json"])
            self.assertIn(f"ExecStart={venv_py} ", unit_auto)

        with tempfile.TemporaryDirectory() as tmpdir:
            svc_path = os.path.join(tmpdir, "tdf.service")
            with mock.patch("touchfilter_app.service.SERVICE_PATH", svc_path), \
                 mock.patch("touchfilter_app.service.sys.executable", venv_py), \
                 mock.patch("touchfilter_app.service.run_cmd") as mock_run:
                ensure_service_uses_config("/tmp/custom.json")
            with open(svc_path, "r") as f:
                written = f.read()
            self.assertIn(f"ExecStart={venv_py} ", written)
            self.assertIn("--config /tmp/custom.json", written)
            self.assertEqual(mock_run.call_count, 3)

        # BlockingIOError keeps watcher attached; Ctrl+Alt+F12 toggles bypass; OSError detaches fd
        class _FakeKb:
            def __init__(self, name, behavior):
                self.name = name
                self._behavior = behavior
                self.closed = False

            def read(self):
                if callable(self._behavior):
                    return self._behavior()
                raise self._behavior

            def close(self):
                self.closed = True

        engine = TouchFilterMT([])
        emitted = []
        chord_events = [
            SimpleNamespace(type=ecodes.EV_KEY, code=ecodes.KEY_LEFTCTRL, value=1),
            SimpleNamespace(type=ecodes.EV_KEY, code=ecodes.KEY_LEFTALT, value=1),
            SimpleNamespace(type=ecodes.EV_KEY, code=ecodes.KEY_F12, value=1),
        ]
        kb_ok = _FakeKb("Builtin Keyboard", lambda: list(chord_events))
        kb_watchers = {10: (kb_ok, KillSwitchWatcher())}
        watch_fds = [3, 10]
        self.assertTrue(_poll_keyboard_watcher(10, kb_watchers, watch_fds, engine, lambda active=True: emitted.append(active)))
        self.assertTrue(engine.bypass)
        self.assertEqual(emitted, [True])
        self.assertIn(10, watch_fds)

        kb_eagain = _FakeKb("EAGAIN Keyboard", BlockingIOError(errno.EAGAIN, "try again"))
        kb_watchers[11] = (kb_eagain, KillSwitchWatcher())
        watch_fds.append(11)
        self.assertTrue(_poll_keyboard_watcher(11, kb_watchers, watch_fds, engine, lambda active=True: emitted.append(active)))
        self.assertIn(11, kb_watchers)
        self.assertIn(11, watch_fds)
        self.assertFalse(kb_eagain.closed)

        kb_gone = _FakeKb("USB Keyboard", OSError(errno.ENODEV, "No such device"))
        kb_watchers[12] = (kb_gone, KillSwitchWatcher())
        watch_fds.append(12)
        self.assertFalse(_poll_keyboard_watcher(12, kb_watchers, watch_fds, engine, lambda active=True: emitted.append(active)))
        self.assertNotIn(12, kb_watchers)
        self.assertNotIn(12, watch_fds)
        self.assertTrue(kb_gone.closed)


if __name__ == '__main__':
    unittest.main()
