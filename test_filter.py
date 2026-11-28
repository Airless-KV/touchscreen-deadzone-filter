#!/usr/bin/env python3
"""
Unit test suite for Touchscreen Deadzone Filter
"""

import os
import tempfile
import unittest
from evdev import ecodes
from touch_deadzone_filter import (
    Deadzone,
    DeadzoneCircle,
    TouchFilterMT,
    TouchFilterST,
    cluster_hits,
    load_config,
    save_config,
    zone_from_dict,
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


if __name__ == '__main__':
    unittest.main()
