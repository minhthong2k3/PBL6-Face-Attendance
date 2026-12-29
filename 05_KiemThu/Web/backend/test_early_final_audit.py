"""Independent boundary audit for early completion, using synthetic observations."""
import math
import unittest

from test_early_tracks import Harness, face
from attendance_app.vendor.attendance_tracking.evidence import EvidenceBank, EvidencePolicy, Observation


def observation(frame_id, captured_at, pad=.9):
    return Observation(track_id=1, frame_id=frame_id, captured_at=captured_at,
                       completed_at=captured_at, identity='a', recognition_score=.95,
                       pad_score=pad, recognition_ok=True, pad_ok=pad >= .7,
                       quality_ok=True)


class EarlyFinalBoundaryAudit(unittest.TestCase):
    def test_stability_just_below_and_exactly_one_point_five(self):
        h = Harness()
        h.feed([face()], (.125, .625, 1.125, 1.624))
        self.assertEqual(h.writes, [])
        state = h.feed([face()], (1.625,))
        self.assertEqual(h.writes, ['a'])
        self.assertTrue(state['ended_early'])

    def test_two_of_five_can_include_three_soft_negative_votes(self):
        h = Harness()
        for at, pad in ((.125, .1), (.5, .9), (.875, .1), (1.25, .1), (1.625, .9)):
            h.frame(at, [face(pad=pad)])
        self.assertEqual(h.writes, ['a'])
        self.assertTrue(h.session.status()['ended_early'])

    def test_evicted_positive_votes_do_not_count_towards_success(self):
        h = Harness()
        h.feed([face()], (.125, .5))
        h.feed([face(pad=.1)], (.875, 1.25, 1.625, 2., 2.375))
        h.frame(2.75, [face()])
        self.assertEqual(h.writes, [])
        h.frame(3.125, [face()])
        self.assertEqual(h.writes, ['a'])

    def test_one_positive_per_face_cannot_be_combined(self):
        h = Harness()
        for at in (.125, .5, .875, 1.25):
            h.frame(at, [face(pad=.1), face('b', .1, 170)])
        h.frame(1.625, [face(), face('b', .9, 170)])
        self.assertEqual(h.writes, [])
        self.assertFalse(h.session.status()['ended_early'])
        h.frame(2., [face(), face('b', .9, 170)])
        self.assertEqual(h.writes, ['a', 'b'])

    def test_hard_failure_between_counted_votes_clears_stability(self):
        h = Harness()
        h.feed([face()], (.125, .5, .875, 1.25))
        h.frame(1.3, [face(pad=math.nextafter(.002, 0))])
        h.frame(1.625, [face()])
        self.assertEqual(h.writes, [])
        h.feed([face()], (2., 2.375, 2.75, 3.125))
        self.assertEqual(h.writes, ['a'])

    def test_inference_crossing_deadline_cannot_admit_new_write(self):
        h = Harness()
        h.feed([face()], (10.1, 10.6, 11.1, 11.5))
        self.assertEqual(h.writes, [])
        h.inference_delay = .2
        result = h.frame(11.9, [face()])
        self.assertEqual(h.writes, [])
        self.assertEqual(result['status']['phase'], 'SUMMARY')
        self.assertFalse(result['status']['ended_early'])

    def test_terminal_refusal_ends_observation_before_later_low_pad(self):
        h = Harness()
        h.business['a'] = 'SCHEDULE_NOT_CONFIGURED'
        h.feed([face()])
        calls = len(h.calls)
        result = h.frame(2., [face(pad=.001)])
        self.assertFalse(result['ai_ran'])
        self.assertEqual(len(h.calls), calls)
        self.assertEqual(h.alert_rows, [])
        self.assertEqual(h.attempts, ['a'])


class EvidenceBoundaryAudit(unittest.TestCase):
    def test_interval_boundary_and_duplicate_frame_never_add_votes(self):
        for second_at, expected in ((math.nextafter(.3, 0), 1), (.3, 2)):
            with self.subTest(second_at=second_at):
                bank = EvidenceBank(EvidencePolicy.windows_relaxed(hard_pad_floor=.002))
                bank.observe(observation(1, 0.))
                second = observation(2, second_at)
                bank.observe(second)
                bank.observe(second)
                self.assertEqual(bank.state(second_at)[1]['sample_count'], expected)

    def test_four_second_window_includes_boundary_but_excludes_older(self):
        bank = EvidenceBank(EvidencePolicy.windows_relaxed(hard_pad_floor=.002))
        bank.observe(observation(1, 0.))
        bank.observe(observation(2, 4.))
        self.assertEqual(bank.candidate(1, 4.)['sample_count'], 2)
        self.assertIsNone(bank.candidate(1, math.nextafter(4., math.inf)))


if __name__ == '__main__':
    unittest.main()
