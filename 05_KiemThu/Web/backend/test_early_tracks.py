"""Deterministic early-session regressions; no real faces/camera/attendance."""
from datetime import datetime, timedelta, timezone
import math
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import numpy as np

from attendance_app.early_session import EarlySessionController
from attendance_app.kiosk import KioskService, KioskRecorder, FullFrameVision
from attendance_app.spoof_observer import SpoofObserver
from attendance_app.vendor.attendance_tracking.capture import make_packet, LatestFrameCamera
from attendance_app.vendor.attendance_tracking.engine import AttendanceEngine as TrackingEngine
from attendance_app.vendor.attendance_tracking.evidence import EvidencePolicy
from attendance_app.vendor.attendance_tracking.session import SessionPolicy
from attendance_app.vendor.attendance_tracking.tracker import LightweightTracker
from attendance_app.attendance import AttendanceEngine
from attendance_app.store import Store


def face(identity='a', pad=.9, x=10, **changes):
    return dict(identity=identity, pad=pad, x=x, quality=True, **changes)


class Harness:
    def __init__(self, *, recorder=None, employees=None, evidence=b'test-evidence'):
        self.now = 0.
        self.anchor = datetime(2026, 11, 2, tzinfo=timezone.utc)
        self.faces, self.calls, self.attempts, self.writes = [], [], [], []
        self.seq, self.wait_until = 0, 0.
        self.business = {}
        self.after_admission = None
        self.fail_write = False
        self.inference_delay = 0.
        outer = self

        class Recorder:
            def wait_for_window(self, identity, direction, remaining):
                return 0 < outer.wait_until - outer.now < remaining

            def record(self, **kw):
                outer.attempts.append(kw['employee_id'])
                if not kw['admission_check']():
                    return {'status': 'REJECTED', 'reason': 'ADMISSION_DENIED'}
                if outer.after_admission:
                    outer.after_admission(kw)
                if outer.fail_write:
                    return {'status': 'ERROR', 'reason': 'STORAGE_ERROR'}
                if kw['employee_id'] in outer.business:
                    return {'status': outer.business[kw['employee_id']]}
                outer.writes.append(kw['employee_id'])
                return {'status': 'COMMITTED', 'event_id': kw['employee_id']}

        class Vision:
            def detect(self, image):
                outer.now += outer.inference_delay
                return [(f['x'], 20, 80, 100, i) for i, f in enumerate(outer.faces)]

            def completed_geometry_ok(self, image, row):
                return outer.faces[int(row[4])]['quality']

            def analyze(self, image, row):
                f = outer.faces[int(row[4])]
                outer.calls.append((outer.now, f['x'], f['identity']))
                return dict(identity=f['identity'], recognition_score=.95,
                    pad_score=f['pad'], recognition_ok=f['identity'] is not None,
                    pad_ok=f['pad'] is not None and f['pad'] >= .7,
                    quality_ok=f['quality'], crop_jpeg=evidence)

        self.alert_rows = []
        alert_store = SimpleNamespace(record_batch=self.alert_rows.extend)
        self.observer = SpoofObserver(alert_store)
        self.session = EarlySessionController(recorder or Recorder(), 'test-profile', employees or ['a', 'b', 'c', 'd'],
            policy=SessionPolicy(early_commit_per_track=True, max_frame_age_seconds=1.5,
                                 same_identity_mode='one_live_one_rejected_v1'),
            evidence_policy=EvidencePolicy.windows_relaxed(hard_pad_floor=.002),
            monotonic=lambda: self.now, utc_now=lambda: self.anchor+timedelta(seconds=self.now),
            boot_id='test', alert_observer=self.observer)
        self.session.start('IN')
        self.engine = TrackingEngine(Vision(), LightweightTracker(), self.session,
                                     monotonic=lambda: self.now)

    def frame(self, when, faces):
        self.now, self.faces = when, faces
        self.seq += 1
        pixels = np.zeros((480, 640, 3), dtype=np.uint8)
        pixels[0, 0, :2] = (self.seq % 256, self.seq // 256)
        packet = make_packet('test', self.seq, when, pixels, self.anchor+timedelta(seconds=when))
        result = self.engine.process(packet)
        self.observer.flush()
        return result

    def feed(self, faces, times=(.1, .5, 1., 1.6)):
        for when in times:
            self.frame(when, faces)
        return self.session.status()


class EarlyTrackTests(unittest.TestCase):
    def test_single_requires_stability_then_finishes_before_ten(self):
        h = Harness()
        h.feed([face()], (.1, .5, 1.))
        self.assertEqual(h.writes, [])
        self.assertIsNotNone(h.session.evidence.candidate(1, h.now))
        state = h.feed([face()], (1.6,))
        self.assertEqual(h.writes, ['a'])
        self.assertEqual(state['phase'], 'SUMMARY')
        self.assertTrue(state['ended_early'])
        self.assertEqual(state['remaining_seconds'], 0)
        self.assertAlmostEqual(state['elapsed_seconds'], 1.6)
        self.assertFalse(h.frame(2., [face()])['ai_ran'])

    def test_two_and_three_people_finish_and_keep_every_result(self):
        for count in (2, 3):
            with self.subTest(count=count):
                h = Harness()
                state = h.feed([face(chr(97+i), x=10+150*i) for i in range(count)])
                self.assertEqual(h.writes, list('abc'[:count]))
                self.assertTrue(state['ended_early'])
                self.assertEqual(len([r for r in state['session_report'] if r['status']=='COMMITTED']), count)

    def test_mixed_stops_both_models_for_completed_face(self):
        h = Harness()
        h.feed([face(), face('b', .001, 170)])
        self.assertEqual(h.writes, ['a'])
        before = len([c for c in h.calls if c[1] == 10])
        h.feed([face(), face('b', .001, 170)], (2., 2.5, 3.))
        self.assertEqual(len([c for c in h.calls if c[1] == 10]), before)
        self.assertTrue(h.engine.last_view[0]['analysis_skipped'])
        self.assertIsNone(h.engine.last_view[0]['pad_score'])
        self.assertFalse(h.engine.last_view[0]['recognition_ok'])
        self.assertEqual(h.writes, ['a'])
        self.assertFalse(h.session.status()['ended_early'])
        h.now = 12.
        state = h.session.status()
        self.assertEqual(state['phase'], 'SUMMARY')
        self.assertEqual(state['session_report'][0]['status'], 'COMMITTED')
        self.assertEqual(state['session_report'][1]['status'], 'BLOCKED')

    def test_previously_low_single_face_recovers_and_finishes_early(self):
        h = Harness()
        h.frame(.1, [face(pad=.001)])
        state = h.feed([face()], (.5, 1., 1.5, 2.1))
        self.assertTrue(state['ended_early'])
        self.assertEqual(h.writes, ['a'])
        self.assertEqual(len(h.alert_rows), 0)

    def test_pending_companion_can_recover_and_end_before_twelve(self):
        h = Harness()
        h.feed([face(), face('b', .001, 170)])
        state = h.feed([face(), face('b', .9, 170)], (2., 2.5, 3., 3.6))
        self.assertEqual(h.writes, ['a', 'b'])
        self.assertTrue(state['ended_early'])
        self.assertEqual(state['elapsed_seconds'], 3.6)

    def test_floor_boundary_and_intervening_soft_votes(self):
        for score, early in ((.002, True), (.1, True), (math.nextafter(.002, 0), False)):
            with self.subTest(score=score):
                h = Harness()
                h.frame(.1, [face()])
                h.frame(.5, [face()])
                h.frame(1., [face(pad=score)])
                state = h.feed([face()], (1.6,))
                self.assertEqual(state['ended_early'], early)
                self.assertEqual(len(h.alert_rows), 0)
        h = Harness()
        h.feed([face()], (.1, .5, 1.1))
        h.frame(1.6, [face(pad=.1)])
        self.assertEqual(h.writes, [])  # Latest PAD still must pass the configured threshold.
        self.assertEqual(h.session.status()['session_report'][0]['reason'], 'soft_pad_grace')

    def test_unfinished_disappearing_face_does_not_trigger_early_finish(self):
        h = Harness()
        h.feed([face(), face(None, .001, 170)])
        h.feed([face()], (2., 2.5))
        self.assertFalse(h.session.status()['ended_early'])
        self.assertEqual(h.writes, ['a'])

    def test_completed_face_loss_requires_models_again_no_duplicate_write(self):
        h = Harness()
        h.feed([face(), face('b', .001, 170)])
        h.frame(2., [face('b', .001, 170)])
        before = len(h.calls)
        h.frame(2.3, [face(), face('b', .001, 170)])
        self.assertEqual(len(h.calls)-before, 2)
        h.feed([face(), face('b', .001, 170)], (2.8, 3.3, 3.9))
        self.assertEqual(h.writes, ['a'])
        self.assertTrue(any(r['reason']=='ALREADY_COMMITTED' for r in h.session.status()['session_report']))

    def test_invalid_geometry_and_ambiguous_overlap_restore_models(self):
        for quality, x in ((False, 10), (True, 12)):
            with self.subTest(quality=quality, x=x):
                h = Harness()
                h.feed([face(), face('b', .001, 170)])
                first = face()
                first['quality'] = quality
                before = len(h.calls)
                h.frame(2., [first, face('b', .001, x if quality else 170)])
                self.assertEqual(len(h.calls)-before, 2)
                self.assertEqual(h.writes, ['a'])

    def test_geometry_only_limit_does_not_claim_fresh_identity_or_pad(self):
        h = Harness()
        h.feed([face(), face('b', .001, 170)])
        before = len(h.calls)
        h.frame(2., [face('c', .001), face('b', .001, 170)])
        self.assertEqual(len(h.calls)-before, 1)  # Accepted limitation: same continuous geometry.
        self.assertEqual(h.writes, ['a'])
        self.assertIsNone(h.engine.last_view[0]['identity'])

    def test_identity_change_before_commit_restarts_stability(self):
        h = Harness()
        h.feed([face()], (.1, .5, 1.))
        h.frame(1.6, [face('b')])
        self.assertEqual(h.writes, [])
        h.feed([face('b')], (2., 2.5, 3.2))
        self.assertEqual(h.writes, ['b'])

    def test_two_real_same_identity_block_three_block_and_overflow_blocks(self):
        for count in (2, 3, 5):
            with self.subTest(count=count):
                h = Harness()
                h.feed([face('a', x=10+100*i) for i in range(count)])
                self.assertEqual(h.writes, [])
                self.assertFalse(h.session.status()['ended_early'])

    def test_same_identity_live_plus_repeated_low_only_live_commits(self):
        h = Harness()
        h.feed([face(), face('a', .001, 170)], (.1, .6, 1.1, 1.7))
        self.assertEqual(h.writes, ['a'])
        self.assertFalse(h.session.status()['ended_early'])
        self.assertEqual(h.alert_rows, [])
        h.frame(2.3, [face(), face('a', .001, 170)])
        self.assertTrue(any(r['repeated'] for r in h.alert_rows))

    def test_no_faces_stale_frames_and_deadline_cannot_finish_or_commit(self):
        h = Harness()
        h.feed([], (.1, 1., 5., 11.9))
        self.assertFalse(h.session.status()['ended_early'])
        self.assertFalse(h.frame(12., [face()])['ai_ran'])
        self.assertEqual(h.writes, [])
        h = Harness()
        h.feed([face()], (.1, .5, 1.))
        h.inference_delay = 2.
        h.frame(1.6, [face()])
        self.assertEqual(h.writes, [])
        self.assertFalse(h.session.status()['ended_early'])

    def test_clock_gap_and_ui_poll_cannot_finish_stability(self):
        h = Harness()
        h.feed([face()], (.1, .5))
        h.now = 1.6
        h.session.status()
        h.session.finalize_ready()
        self.assertEqual(h.writes, [])
        h.frame(1.7, [face()])  # Gap exceeds 1 second; fresh chain starts here.
        self.assertEqual(h.writes, [])

    def test_deadline_finishes_stability_instruction(self):
        h = Harness()
        h.feed([face()], (11., 11.4, 11.8))
        self.assertEqual(h.session.status()['session_report'][0]['reason'], 'STABILIZING')
        h.now = 12.
        row = h.session.status()['session_report'][0]
        self.assertEqual((row['status'], row['reason']), ('BLOCKED', 'NO_VALID_EVIDENCE'))
        self.assertEqual(h.writes, [])

    def test_finished_window_wait_has_final_reason_and_cancel_stays_cancelled(self):
        for direction, cancelled in (('IN', False), ('OUT', False), ('IN', True)):
            with self.subTest(direction=direction, cancelled=cancelled):
                h = Harness()
                h.session.direction = direction
                h.wait_until = 3.
                h.feed([face()])
                self.assertEqual(h.session.status()['session_report'][0]['reason'],
                                 'WAITING_'+direction+'_WINDOW')
                if cancelled:
                    h.session.cancel()
                else:
                    # No fresh frame arrives after the waiting state.
                    h.now = 12.
                row = h.session.status()['session_report'][0]
                self.assertEqual(row['reason'], 'CANCELLED' if cancelled else 'OUTSIDE_'+direction+'_WINDOW')
                self.assertEqual(h.writes, [])

    def test_waiting_is_not_a_durable_rejection(self):
        h = Harness()
        h.wait_until = 3.
        h.feed([face()])
        self.assertEqual(h.attempts, [])
        self.assertEqual(h.session.status()['session_report'][0]['reason'], 'WAITING_IN_WINDOW')
        state = h.feed([face()], (2., 2.5, 3.))
        self.assertEqual(h.writes, ['a'])
        self.assertTrue(state['ended_early'])

    def test_business_rejection_only_once_but_face_keeps_analysis(self):
        h = Harness()
        h.business['b'] = 'NO_OPEN_PERIOD'
        h.feed([face(), face('b', .9, 170), face('c', .001, 330)])
        before = len(h.calls)
        h.feed([face(), face('b', .001, 170), face('c', .001, 330)], (2., 2.5))
        self.assertEqual(h.attempts, ['a', 'b'])
        self.assertEqual(len(h.calls)-before, 4)
        self.assertEqual(h.writes, ['a'])
        self.assertFalse(h.session.status()['ended_early'])

    def test_business_rejected_track_changed_person_does_not_inherit_refusal(self):
        h = Harness()
        h.business['a'] = 'NO_OPEN_PERIOD'
        h.feed([face(), face('c', .001, 330)])
        h.feed([face('b'), face('c', .001, 330)], (2., 2.5, 3., 3.6))
        self.assertEqual(h.writes, ['b'])
        rows = h.session.status()['session_report']
        self.assertTrue(any(r['identity']=='a' and r['reason']=='NO_OPEN_PERIOD' for r in rows))
        self.assertTrue(next(r for r in rows if r['identity']=='a')['historical'])
        self.assertTrue(any(r['identity']=='b' and r['status']=='COMMITTED' for r in rows))

    def test_single_final_business_refusal_finishes_immediately_without_success(self):
        for reason in ('SCHEDULE_NOT_CONFIGURED', 'NO_OPEN_PERIOD', 'ALREADY_INSIDE',
                       'OUTSIDE_IN_WINDOW', 'HOLIDAY', 'GALLERY_REVOKED'):
            with self.subTest(reason=reason):
                h = Harness()
                h.business['a'] = reason
                state = h.feed([face()])
                self.assertEqual(state['phase'], 'SUMMARY')
                self.assertTrue(state['ended_early'])
                self.assertEqual(state['remaining_seconds'], 0)
                self.assertEqual(state['session_report'][0]['reason'], reason)
                self.assertEqual(state['session_report'][0]['status'], 'BLOCKED')
                self.assertEqual(h.writes, [])
                self.assertEqual(h.attempts, ['a'])
                self.assertFalse(h.frame(2., [face()])['ai_ran'])

    def test_success_and_final_refusal_or_two_refusals_finish_together(self):
        for both_refused in (False, True):
            with self.subTest(both_refused=both_refused):
                h = Harness()
                h.business['b'] = 'SCHEDULE_NOT_CONFIGURED'
                if both_refused:
                    h.business['a'] = 'SCHEDULE_NOT_CONFIGURED'
                state = h.feed([face(), face('b', .9, 170)])
                self.assertTrue(state['ended_early'])
                self.assertEqual(h.attempts, ['a', 'b'])
                self.assertEqual(h.writes, [] if both_refused else ['a'])
                self.assertEqual(len(state['session_report']), 2)

    def test_final_refusal_waits_for_pending_companion_then_finishes(self):
        h = Harness()
        h.business['a'] = 'SCHEDULE_NOT_CONFIGURED'
        h.feed([face(), face('b', .001, 170)])
        self.assertFalse(h.session.status()['ended_early'])
        state = h.feed([face(), face('b', .9, 170)], (2., 2.5, 3., 3.6))
        self.assertTrue(state['ended_early'])
        self.assertEqual(h.attempts, ['a', 'b'])
        self.assertEqual(h.writes, ['b'])

    def test_interrupted_refused_face_cannot_finish_new_unknown_track(self):
        h = Harness()
        h.business['a'] = 'SCHEDULE_NOT_CONFIGURED'
        h.feed([face(), face('b', .001, 170)])
        state = h.feed([face(None), face('b', .9, 170)], (2., 2.5, 3., 3.6))
        self.assertEqual(h.writes, ['b'])
        self.assertFalse(state['ended_early'])
        self.assertTrue(any(r['reason']=='UNKNOWN_IDENTITY' for r in state['session_report']))
        self.assertTrue(any(r['reason']=='SCHEDULE_NOT_CONFIGURED' and r.get('historical')
                            for r in state['session_report']))

    def test_refused_identity_returning_after_loss_revalidates_without_repeat_write(self):
        h = Harness()
        h.business['a'] = 'SCHEDULE_NOT_CONFIGURED'
        h.feed([face(), face('b', .001, 170)])
        h.frame(2., [face('b', .001, 170)])
        h.feed([face(), face('b', .9, 170)], (2.4, 2.8, 3.4))
        self.assertFalse(h.session.status()['ended_early'])
        state = h.feed([face(), face('b', .9, 170)], (4.,))
        self.assertTrue(state['ended_early'])
        self.assertEqual(h.attempts, ['a', 'b'])

    def test_deadline_during_admitted_write_preserves_first_not_second(self):
        h = Harness()
        h.after_admission = lambda kw: setattr(h, 'now', 12.1)
        h.feed([face(), face('b', .9, 170)])
        self.assertEqual(h.writes, ['a'])
        self.assertEqual(h.session.status()['phase'], 'SUMMARY')
        self.assertFalse(h.session.status()['ended_early'])

    def test_restart_drops_old_completion_state_and_repeated_start_does_not_extend(self):
        h = Harness()
        h.feed([face()])
        first = h.session.session_id
        h.now = 2.
        h.session.start('OUT')
        second = h.session.session_id
        self.assertNotEqual(first, second)
        self.assertEqual(h.session.status()['results'], {})
        self.assertEqual(h.session.status()['session_report'], [])
        h.now = 2.5
        h.session.start('IN')
        self.assertEqual(h.session.session_id, second)
        self.assertEqual(h.session.direction, 'OUT')
        self.assertEqual(h.session.started_at, 2.)

    def test_write_error_never_becomes_success(self):
        h = Harness()
        h.fail_write = True
        state = h.feed([face()])
        self.assertEqual(h.writes, [])
        self.assertEqual(state['phase'], 'FAULT')
        self.assertFalse(state['ended_early'])

    def test_slow_first_write_rechecks_second_and_waits_for_fresh_frame(self):
        h = Harness()
        def slow(kw):
            if kw['employee_id'] == 'a':
                h.now += 1.6
        h.after_admission = slow
        h.feed([face(), face('b', .9, 170)])
        self.assertEqual(h.writes, ['a'])
        self.assertFalse(h.session.status()['ended_early'])
        h.after_admission = None
        h.feed([face(), face('b', .9, 170)], (3.3, 3.8, 4.3, 4.9))
        self.assertEqual(h.writes, ['a', 'b'])
        # Long write caused a geometric loss. The old unresolved track cannot
        # be silently merged into a different ID merely by matching its name.
        self.assertFalse(h.session.status()['ended_early'])

    def test_cancel_after_admission_preserves_commit_and_stops_other_writes(self):
        h = Harness()
        h.after_admission = lambda kw: h.session.cancel()
        h.feed([face(), face('b', .9, 170)])
        self.assertEqual(h.writes, ['a'])
        self.assertEqual(h.session.status()['results']['a']['status'], 'COMMITTED')
        self.assertFalse(h.session.status()['ended_early'])



class WindowProbeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.now = datetime.fromisoformat('2026-11-02T07:59:56+07:00')
        self.engine = AttendanceEngine(Path(self.tmp.name)/'test.db', clock=lambda: self.now)
        self.addCleanup(self.engine.close)
        self.engine.set_schedule('2026-11-02', [dict(name='one', in_open='08:00:00', in_close='08:01:00',
            work_start='08:00:00', work_end='08:05:00', out_open='08:04:00', out_close='08:06:00')])

    def test_in_wait_boundary_and_no_durable_request(self):
        self.assertEqual(self.engine.seconds_until_window('a', 'IN', 12), 4.)
        self.assertIsNone(self.engine.seconds_until_window('a', 'IN', 4.))
        self.assertEqual(self.engine._db.execute('SELECT COUNT(*) FROM attendance_requests').fetchone()[0], 0)
        self.now += timedelta(seconds=4)
        self.assertIsNone(self.engine.seconds_until_window('a', 'IN', 8.))
        self.assertEqual(self.engine.record('in', 'a', 'IN')['status'], 'accepted')
        self.assertIsNone(self.engine.seconds_until_window('a', 'IN', 12.))

    def test_out_uses_actual_open_period(self):
        self.assertIsNone(self.engine.seconds_until_window('a', 'OUT', 12.))
        self.now += timedelta(seconds=4)
        self.engine.record('in', 'a', 'IN')
        self.now += timedelta(minutes=3, seconds=56)
        self.assertEqual(self.engine.seconds_until_window('a', 'OUT', 12.), 4.)
        self.now += timedelta(seconds=4)
        self.assertIsNone(self.engine.seconds_until_window('a', 'OUT', 8.))
        self.assertEqual(self.engine.record('out', 'a', 'OUT')['status'], 'accepted')

    def test_missing_schedule_and_holiday_do_not_wait(self):
        self.now += timedelta(days=1)
        self.assertIsNone(self.engine.seconds_until_window('a', 'IN', 12.))
        self.engine.set_schedule('2026-11-03', [], holiday=True)
        self.assertIsNone(self.engine.seconds_until_window('a', 'IN', 12.))


class DatabaseEarlyTests(unittest.TestCase):
    def setUp(self):
        from test_kiosk import FakeEnrollment, FakeModels, jpeg
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.store = Store(self.root/'test.db')
        department = self.store.add_department('Test', 'fixture')
        self.employee = self.store.create_account('fixture', 'Synthetic', 'only-test-secret-123',
                                                  department_id=department['id'])['id']
        self.h = SimpleNamespace(anchor=datetime(2026, 11, 2, tzinfo=timezone.utc), now=0.)
        self.engine = AttendanceEngine(self.store.path, clock=lambda: self.h.anchor+timedelta(seconds=self.h.now))
        self.addCleanup(self.engine.close)
        snapshot = dict(version=1, generation=1, identities={self.employee: [1.]})
        self.enrollment = FakeEnrollment(snapshot)
        self.service = KioskService(self.store, self.engine, self.enrollment, FakeModels(), self.root)
        self.addCleanup(self.service.close)
        recorder = KioskRecorder(self.store, self.engine, self.enrollment, snapshot)
        self.h = Harness(recorder=recorder, employees=[self.employee], evidence=jpeg())
        self.h.observer = self.service.alert_observer
        self.h.session.alert_observer = self.h.observer
        self.person = face(self.employee)

    def schedule(self, opening='07:00:00', closing='07:01:00'):
        self.engine.set_schedule('2026-11-02', [dict(name='one', in_open=opening, in_close=closing,
            work_start='07:00:00', work_end='07:05:00', out_open='07:04:00', out_close='07:06:00')])

    def count(self, table):
        with self.store.connect() as db:
            return db.execute('SELECT COUNT(*) FROM '+table).fetchone()[0]

    def test_atomic_commit_and_isolated_low_frame_is_ignored(self):
        self.schedule()
        self.h.frame(.1, [face(self.employee, .001)])
        self.assertEqual(self.service.alerts.list()['total'], 0)
        self.h.feed([self.person], (.5, 1., 1.5, 2.1))
        self.assertTrue(self.h.session.status()['ended_early'])
        for table in ('attendance_events', 'kiosk_evidence', 'attendance_requests'):
            self.assertEqual(self.count(table), 1, table)
        self.assertEqual(self.count('spoof_alert_observations'), 0)
        self.assertEqual(self.service.alerts.list()['total'], 0)

    def test_waiting_then_fresh_commit_in_real_database(self):
        self.schedule('07:00:03')
        self.h.feed([self.person])
        self.assertEqual(self.count('attendance_requests'), 0)
        self.assertEqual(self.h.session.status()['session_report'][0]['reason'], 'WAITING_IN_WINDOW')
        self.h.feed([self.person], (2., 2.5, 3.))
        self.assertEqual(self.count('attendance_events'), 1)
        self.assertTrue(self.h.session.status()['ended_early'])

    def test_missing_schedule_has_one_final_refusal(self):
        self.h.feed([self.person])
        self.h.feed([self.person], (2., 2.5, 3.))
        self.assertEqual(self.count('attendance_requests'), 1)
        self.assertEqual(self.count('attendance_events'), 0)
        self.assertEqual(self.h.session.status()['session_report'][0]['reason'], 'SCHEDULE_NOT_CONFIGURED')
        self.assertEqual(self.h.session.status()['phase'], 'SUMMARY')
        self.assertTrue(self.h.session.status()['ended_early'])
        self.service._session = self.h.session
        state = self.service.status()
        self.assertFalse(state['busy'])
        self.assertEqual(state['remaining_seconds'], 0)
        self.assertEqual(state['results'][0]['status'], 'BLOCKED')

    def test_evidence_failure_rolls_back_early_success(self):
        self.schedule()
        with self.store.connect() as db:
            db.execute("CREATE TRIGGER fail_image BEFORE INSERT ON kiosk_evidence BEGIN SELECT RAISE(ABORT,'test'); END")
        self.h.feed([self.person])
        self.assertEqual(self.h.session.status()['phase'], 'FAULT')
        for table in ('attendance_events', 'kiosk_evidence', 'attendance_requests'):
            self.assertEqual(self.count(table), 0)

    def test_account_and_gallery_revocation_still_block_early_record(self):
        self.schedule()
        self.h.feed([self.person], (.1, .5, 1.))
        self.enrollment.valid = False
        self.h.frame(1.6, [self.person])
        self.assertEqual(self.count('attendance_events'), 0)
        self.assertEqual(self.h.session.status()['session_report'][0]['reason'], 'GALLERY_REVOKED')


class ModeSwitchTests(unittest.TestCase):
    def test_preview_and_fast_session_modes_are_independent(self):
        from test_kiosk import FakeEnrollment, FakeModels
        for early, smooth in ((False, False), (False, True), (True, True), (True, False)):
            with self.subTest(early=early, smooth=smooth), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                store = Store(root/'test.db')
                engine = AttendanceEngine(store.path)
                enrollment = FakeEnrollment(dict(version=1, generation=1, identities={}))
                flags = dict(PBL6_EARLY_TRACKS=str(int(early)), PBL6_SMOOTH_PREVIEW=str(int(smooth)))
                with patch.dict(os.environ, flags):
                    service = KioskService(store, engine, enrollment, FakeModels(), root)
                try:
                    service._camera = SimpleNamespace(boot_id='test', stop=lambda: None)
                    service.start_session('IN')
                    self.assertEqual(isinstance(service._session, EarlySessionController), early)
                    self.assertEqual(service._session.evidence.policy.hard_pad_floor, .002 if early else .5)
                    self.assertEqual(service.smooth_preview, smooth)
                    service.cancel()
                finally:
                    service.close()
                    engine.close()
                self.assertFalse((root/'diagnostics').exists())


class EarlyPortalSyncTests(unittest.TestCase):
    def test_kiosk_result_matches_admin_employee_without_spurious_alert(self):
        from fastapi.testclient import TestClient
        from attendance_app.api import create_app
        from test_kiosk import FakeEnrollment, jpeg
        from test_windows_api import FakeModels
        with tempfile.TemporaryDirectory() as tmp:
            clock = SimpleNamespace(now=datetime(2026, 11, 2, tzinfo=timezone.utc))
            app = create_app(Path(tmp), clock=lambda: clock.now, model_bundle=FakeModels())
            store, engine, service = app.state.store, app.state.engine, app.state.kiosk
            dept = store.add_department('Fixture', 'test')
            store.create_account('admin', 'Admin', 'test-admin-123', role='admin')
            employee = store.create_account('person', 'Synthetic person', 'test-person-123', dept['id'])['id']
            snapshot = dict(version=1, generation=1, identities={employee: [1.]})
            enrollment = FakeEnrollment(snapshot)
            service.enrollment = enrollment
            recorder = KioskRecorder(store, engine, enrollment, snapshot)
            h = Harness(recorder=recorder, employees=[employee], evidence=jpeg())
            engine.clock = lambda: h.anchor+timedelta(seconds=h.now)
            service._session, service._snapshot = h.session, snapshot
            service._vision = FullFrameVision(object())
            h.observer = service.alert_observer
            h.session.alert_observer = h.observer
            engine.set_schedule('2026-11-02', [dict(name='one', in_open='07:00:00', in_close='07:01:00',
                work_start='07:00:00', work_end='07:05:00', out_open='07:04:00', out_close='07:06:00')])
            # No lifespan/camera workers: observations originate in the trusted
            # synthetic engine, HTTP only reads results using real authorization.
            client = TestClient(app, client=('127.0.0.1', 51399))
            try:
                csrf = client.get('/api/session').json()['csrf_token']
                token = app.state.device.issue_pairing()
                self.assertEqual(client.post('/api/kiosk/pair', json={'token': token},
                    headers={'X-CSRF-Token': csrf}).status_code, 200)
                h.frame(.1, [face(employee, .001)])
                h.feed([face(employee)], (.5, 1., 1.5, 2.1))
                service._last_view = h.engine.last_view
                status = client.get('/api/kiosk/status').json()
                self.assertTrue(status['ended_early'])
                self.assertFalse(status['busy'])
                self.assertEqual(len(status['results']), 1)
                self.assertEqual(status['results'][0]['status'], 'COMMITTED')
                event_id = status['results'][0]['event_id']
                response = client.post('/api/login', json={'username': 'admin', 'password': 'test-admin-123'},
                    headers={'X-CSRF-Token': csrf})
                self.assertEqual(response.status_code, 200)
                csrf = response.json()['csrf_token']
                admin_events = client.get('/api/attendance?day=2026-11-02').json()['events']
                self.assertEqual([e['event_id'] for e in admin_events], [event_id])
                with patch("attendance_app.kiosk.datetime", wraps=datetime) as wall_clock:
                    wall_clock.now.return_value = h.anchor + timedelta(seconds=h.now)
                    admin_photo = client.get('/api/evidence/'+event_id)
                    self.assertEqual(admin_photo.status_code, 200)
                    self.assertEqual(admin_photo.headers['content-type'], 'image/jpeg')
                self.assertEqual(client.get('/api/admin/spoof-alerts').json()['total'], 0)
                response = client.post('/api/login', json={'username': 'person', 'password': 'test-person-123'},
                    headers={'X-CSRF-Token': csrf})
                self.assertEqual(response.status_code, 200)
                employee_events = client.get('/api/attendance?day=2026-11-02').json()['events']
                self.assertEqual([e['event_id'] for e in employee_events], [event_id])
                # Read at the same simulated time as the evidence write (30-day TTL).
                with patch("attendance_app.kiosk.datetime", wraps=datetime) as wall_clock:
                    wall_clock.now.return_value = h.anchor + timedelta(seconds=h.now)
                    employee_photo = client.get('/api/evidence/'+event_id)
                    self.assertEqual(employee_photo.status_code, 200)
                    self.assertEqual(employee_photo.content, admin_photo.content)
                    wall_clock.now.return_value += timedelta(days=31)
                    self.assertEqual(client.get('/api/evidence/'+event_id).status_code, 404)
                self.assertEqual(client.get('/api/admin/spoof-alerts').status_code, 403)
                self.assertEqual(client.get('/kiosk').status_code, 200)
            finally:
                client.close()
                service.close()
                app.state.enrollment.close()
                engine.close()


if __name__ == '__main__':
    unittest.main()
