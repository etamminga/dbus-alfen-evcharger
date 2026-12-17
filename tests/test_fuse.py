"""Unit tests for the main fuse protection. Run: python3 -m unittest discover tests"""
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), '..'))
from fuse import FuseHold, GridWatch, fuse_limit, signed_current  # noqa: E402


class FuseLimitTest(unittest.TestCase):
    def test_headroom_per_phase_lowest_wins(self):
        # 25 A fuse, 2 A margin: L2 carries 20 A of which 10 A is the charger -> 23 - 20 + 10 = 13
        self.assertEqual(fuse_limit([5, 20, 8], [10, 10, 10], 25, 2, 6), 13)

    def test_export_gives_room(self):
        self.assertEqual(fuse_limit([-5, -5, -5], [0, 0, 0], 25, 2, 6), 28)

    def test_never_negative(self):
        self.assertEqual(fuse_limit([40, 0, 0], [0, 0, 0], 25, 2, 6), 0)

    def test_fallback_without_meter(self):
        self.assertEqual(fuse_limit(None, [10, 10, 10], 25, 2, 6), 6)
        self.assertEqual(fuse_limit([1, None, 1], [0, 0, 0], 25, 2, 6), 6)

    def test_signed_current(self):
        self.assertEqual(signed_current(3.0, -500), -3.0)
        self.assertEqual(signed_current(-3.0, 500), 3.0)
        self.assertEqual(signed_current(-1.09, 0.0), 1.09)     # unknown sign: count as import
        self.assertIsNone(signed_current(None, 100))


class GridWatchTest(unittest.TestCase):
    def test_live_meter_passes_through(self):
        w = GridWatch(30)
        for t in range(0, 100, 5):
            self.assertEqual(w.update(t, [1.0 + t / 100.0, 2.0, 3.0]), [1.0 + t / 100.0, 2.0, 3.0])
        self.assertFalse(w.stale)

    def test_frozen_meter_goes_stale_and_recovers(self):
        w = GridWatch(30)
        self.assertIsNotNone(w.update(0, [1.0, 2.0, 3.0], (230, 460, 690)))
        self.assertIsNotNone(w.update(29, [1.0, 2.0, 3.0], (230, 460, 690)))
        self.assertIsNone(w.update(30, [1.0, 2.0, 3.0], (230, 460, 690)))
        self.assertTrue(w.stale)
        self.assertEqual(w.update(31, [1.0, 2.0, 3.1], (230, 460, 713)), [1.0, 2.0, 3.1])
        self.assertFalse(w.stale)

    def test_power_change_alone_keeps_it_live(self):
        w = GridWatch(30)
        w.update(0, [1.0, 1.0, 1.0], (200, 200, 200))
        self.assertIsNotNone(w.update(40, [1.0, 1.0, 1.0], (210, 200, 200)))

    def test_missing_values(self):
        w = GridWatch(30)
        self.assertIsNone(w.update(0, None))
        self.assertIsNone(w.update(1, [1.0, None, 1.0]))
        self.assertFalse(w.stale)

    def test_disabled(self):
        w = GridWatch(0)
        w.update(0, [1.0, 1.0, 1.0])
        self.assertIsNotNone(w.update(1000, [1.0, 1.0, 1.0]))


class FuseHoldTest(unittest.TestCase):
    def test_no_pause_no_hold(self):
        h = FuseHold(60)
        self.assertEqual(h.apply(0, 16, 6), 16)
        self.assertEqual(h.apply(5, 8, 6), 8)

    def test_resume_only_after_stable_period(self):
        h = FuseHold(60)
        self.assertEqual(h.apply(0, 4, 6), 4)        # forced pause
        self.assertEqual(h.apply(5, 7, 6), 0.0)      # room again, but hold
        self.assertTrue(h.holding)
        self.assertEqual(h.apply(60, 9, 6), 0.0)
        self.assertEqual(h.apply(65, 9, 6), 9)       # 60 s of room: resume
        self.assertFalse(h.paused)

    def test_dip_restarts_hold(self):
        h = FuseHold(60)
        h.apply(0, 4, 6)
        h.apply(10, 8, 6)
        self.assertEqual(h.apply(50, 5, 6), 5)       # limit drops again
        self.assertEqual(h.apply(60, 8, 6), 0.0)
        self.assertEqual(h.apply(119, 8, 6), 0.0)
        self.assertEqual(h.apply(120, 8, 6), 8)


if __name__ == '__main__':
    unittest.main()
