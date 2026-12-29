"""Synthetic two-face cases, including a duplicate of a completed identity."""
import unittest

from test_early_tracks import Harness, face


class ParkedFaceTests(unittest.TestCase):
    def setUp(self):
        self.h = Harness()
        self.h.session.cancel()
        self.h.session.start("AUTO")

    def test_missing_or_unknown_companion_cannot_unlock_ambiguous_votes(self):
        for remaining in ([face("a", x=170)], [face(None), face("a", x=170)]):
            with self.subTest(count=len(remaining)):
                h = Harness()
                h.session.cancel()
                h.session.start("AUTO")
                twins = [face("a"), face("a", x=170)]
                h.feed(twins, (.1, .6, 1.1, 1.7))
                self.assertEqual(h.writes, [])
                h.frame(2., remaining)
                self.assertIsNone(h.session.evidence.candidate(2, h.now))
                h.feed(remaining, (2.5, 3., 3.49))
                self.assertEqual(h.writes, [])
                h.frame(3.51, remaining)
                self.assertEqual(h.writes, ["a"])

    def test_brief_identity_loss_does_not_hold_back_a_third_employee(self):
        h = self.h
        h.feed([face("a"), face("a", x=170), face("b", x=340)], (.1, .6, 1.1))
        h.frame(1.7, [face("a"), face(None, x=170), face("b", x=340)])
        self.assertEqual(h.writes, ["b"])
        h.feed([face("a"), face("a", x=170), face("b", x=340)], (2., 2.5, 3., 3.6))
        self.assertEqual(h.writes, ["b"])

    def test_resolved_live_plus_repeated_rejection_keeps_normal_timing(self):
        h = self.h
        pair = [face("a"), face("a", .001, 170)]
        state = h.feed(pair, (.1, .6, 1.1))
        self.assertEqual(state["resolved_same_identity_pairs"], {1: 2})
        h.frame(1.7, [face("a")])
        self.assertEqual(h.writes, ["a"])

    def test_second_track_never_inherits_live_commit_when_pad_recovers(self):
        h = self.h
        pair = [face("a"), face("a", .001, 170)]
        state = h.feed(pair, (.1, .6, 1.1, 1.7, 2.1))
        self.assertEqual(h.writes, ["a"])
        self.assertEqual(state["session_report"][1]["reason"], "SAME_ID_SPOOF_BLOCKED")
        before = len(h.calls)
        for t in (2.6, 3.1, 3.6, 4.1, 4.6, 5.1):
            state = h.frame(t, [face("a"), face("a", .95, 170)])["status"]
            self.assertFalse(state["ended_early"])
            self.assertEqual([r["status"] for r in state["session_report"]],
                             ["COMMITTED", "BLOCKED"])
            self.assertEqual(state["session_report"][1]["reason"], "SAME_ID_CONFLICT")
        self.assertGreater(len(h.calls) - before, 6)  # reevaluated the original box
        self.assertEqual(h.writes, ["a"])
        h.now = 12.
        self.assertEqual([r["status"] for r in h.session.status()["session_report"]],
                         ["COMMITTED", "BLOCKED"])

    def test_same_boxes_swapped_people_recheck_and_requalify_independently(self):
        h = self.h
        h.feed([face("a"), face("b", .5, 170)], (.1, .6, 1.1, 1.7))
        self.assertEqual(h.writes, ["a"])
        swapped = [face("a", x=170), face("b")]  # reversed detector order as well
        h.frame(2.2, swapped)
        self.assertTrue(h.engine.last_view[1].get("analysis_skipped"))
        h.frame(2.7, swapped)
        self.assertEqual(h.engine.last_view[1]["identity"], "b")
        h.feed(swapped, (3.2, 3.7, 4.1))
        self.assertEqual(h.writes, ["a"])  # B needs a fresh 1.5-second interval
        state = h.feed(swapped, (4.3,))
        self.assertTrue(state["ended_early"])
        self.assertEqual(h.writes, ["a", "b"])
        self.assertCountEqual([r["identity"] for r in state["session_report"]
                               if r["status"] == "COMMITTED"], ["a", "b"])

    def test_two_live_people_reversing_detection_order_still_both_commit(self):
        pair = [face("a"), face("b", x=170)]
        for t in (.1, .6, 1.1, 1.7):
            self.h.frame(t, pair)
            pair.reverse()
        self.assertCountEqual(self.h.writes, ["a", "b"])
        self.assertTrue(self.h.session.status()["ended_early"])

    def test_after_loss_a_genuine_return_is_still_verified_without_another_write(self):
        h = self.h
        h.feed([face("a"), face("b", .001, 170)])
        h.frame(2., [face("b", .001, 170)])
        state = h.feed([face("a", x=340), face("b", .001, 170)], (2.3, 2.8, 3.3, 3.9))
        self.assertEqual([r["identity"] for r in state["session_report"]
                          if r["status"] == "VERIFIED"], ["a"])
        self.assertEqual(h.writes, ["a"])
