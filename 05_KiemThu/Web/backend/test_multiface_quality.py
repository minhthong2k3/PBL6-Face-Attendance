"""A poor face crop is not evidence of an unknown or spoof identity."""
import unittest

from test_early_tracks import Harness, face


class MultiFaceQualityTests(unittest.TestCase):
    def test_bad_geometry_is_not_reported_as_unknown_and_does_not_block_other_face(self):
        h = Harness()
        # VisionPipeline.analyze short-circuits before identity and PAD for a
        # clipped or undersized detection. The other face is still usable.
        clipped = dict(face(None, None, x=170), quality=False)
        state = h.feed([face("a"), clipped])
        self.assertEqual(h.writes, ["a"])
        self.assertEqual(h.alert_rows, [])
        row = next(r for r in state["session_report"] if r["track_id"] == 2)
        self.assertEqual(row["reason"], "quality_failed")
        self.assertEqual(row["status"], "BLOCKED")
        self.assertEqual(row["pad_assessment"], "NOT_EVALUATED")
        self.assertIsNone(row["identity"])
        # Once the second face is fully visible it needs its own fresh samples.
        h.feed([face("a"), face("b", x=170)], (2., 2.5, 3.))
        self.assertEqual(h.writes, ["a"])
        h.frame(3.5, [face("a"), face("b", x=170)])
        self.assertEqual(h.writes, ["a", "b"])

    def test_valid_unmatched_geometry_preserves_separate_pad_result(self):
        for score, verdict in ((.001, "SPOOF"), (.9, "PAD_PASS")):
            with self.subTest(score=score):
                h = Harness()
                state = h.feed([face("a"), face(None, score, x=170)], (.1, .7, 1.3, 1.9, 2.5))
                row = next(r for r in state["session_report"] if r["track_id"] == 2)
                self.assertEqual(row["reason"], "UNKNOWN_IDENTITY")
                self.assertEqual(row["pad_assessment"], verdict)
                self.assertEqual(bool(h.alert_rows), verdict == "SPOOF")
                self.assertEqual(h.writes, ["a"])
