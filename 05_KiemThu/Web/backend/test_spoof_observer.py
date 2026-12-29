"""Synthetic frame-policy checks, not a biometric accuracy evaluation."""
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import math
import unittest

from attendance_app.kiosk import WindowsSessionController
from attendance_app.spoof_observer import SpoofObserver
from attendance_app.vendor.attendance_tracking.evidence import Observation, EvidencePolicy
from attendance_app.vendor.attendance_tracking.session import FrameBatch, SessionPolicy


class MemoryStorage:
    def __init__(self):
        self.rows = []
        self.broken = False

    def record_batch(self, records):
        if self.broken:
            raise OSError("fixture storage offline")
        self.rows.extend(records)


class SpoofObserverTests(unittest.TestCase):
    def setUp(self):
        self.tick = 0.
        self.anchor = datetime(2026, 10, 26, tzinfo=timezone.utc)
        self.saved = []
        outer = self
        class Recorder:
            def record(self, **args):
                if not args["admission_check"]():
                    return {"status": "REJECTED"}
                outer.saved.append(args["employee_id"])
                return {"status": "COMMITTED", "event_id": "fixture"}
        self.storage = MemoryStorage()
        self.observer = SpoofObserver(self.storage)
        self.session = WindowsSessionController(Recorder(), "profile", ["real", "other"],
            alert_observer=self.observer, monotonic=lambda: self.tick,
            utc_now=lambda: self.anchor + timedelta(seconds=self.tick), boot_id="boot",
            evidence_policy=EvidencePolicy.windows_relaxed(),
            policy=SessionPolicy(same_identity_mode="one_live_one_rejected_v1", max_frame_age_seconds=1.5))
        self.session.start("IN")

    def batch(self, frame, tick, scores=(.001,), **changes):
        self.tick = tick
        observations = tuple(Observation(track_id=i+1, frame_id=frame,
            captured_at=tick, completed_at=tick, identity="real" if i==0 else "other",
            recognition_score=.95, pad_score=score, recognition_ok=True,
            pad_ok=score >= .7, quality_ok=True, association_ok=True) for i, score in enumerate(scores))
        return replace(FrameBatch(**self.session.token(), frame_id=frame, captured_at=tick,
            completed_at=tick, captured_utc=self.anchor + timedelta(seconds=tick),
            pixel_digest=f"frame-{frame}", detected_count=len(observations),
            observations=observations, crops={i+1: b"sameframe" for i in range(len(scores))}), **changes)

    def feed(self, frame, tick, scores=(.001,)):
        self.assertTrue(self.session.ingest(self.batch(frame,tick,scores)))
        self.session.finalize_ready()
        self.observer.flush()

    def test_single_low_frame_stays_private_polling_never_votes(self):
        batch = self.batch(1, .1)
        self.assertTrue(self.session.ingest(batch))
        for _ in range(5):
            self.session.status()
        self.assertFalse(self.session.ingest(batch))
        self.observer.flush()
        self.assertEqual(self.storage.rows, [])

    def test_repeated_requires_five_spaced_samples_same_track(self):
        for frame,tick in enumerate((.1,.2,.3,.6,1.1,1.7,2.3),1):
            self.feed(frame,tick)
        self.assertEqual([r["repeated"] for r in self.storage.rows], [False]*6+[True])

    def test_window_expires_and_different_tracks_do_not_combine(self):
        for frame,tick in enumerate((.1,.6,4.0),1):
            self.feed(frame,tick,(.001,.0015))
        self.assertFalse(any(r["repeated"] for r in self.storage.rows))

    def test_threshold_and_higher_scores_do_not_warn(self):
        for frame,score in enumerate((.002,math.nextafter(.002,1),.1,.5,.6,.99),1):
            self.feed(frame,frame*.1,(score,))
        self.assertEqual(self.storage.rows,[])

    def test_zero_and_score_immediately_below_threshold_warn_without_rounding(self):
        for frame,score in enumerate((0,.001,math.nextafter(.002,0),0,0),1):
            self.feed(frame,frame*.5,(score,))
        self.assertEqual([r["pad_score"] for r in self.storage.rows],
                         [0,.001,math.nextafter(.002,0),0,0])
        self.assertEqual(self.saved,[])

    def test_invalid_scores_and_geometry_do_not_warn(self):
        for frame,field in ((1,"quality_ok"),(2,"association_ok")):
            batch=self.batch(frame,frame*.1)
            batch=replace(batch,observations=(replace(batch.observations[0],**{field:False}),))
            self.observer.observe(batch)
        for frame,score in enumerate((float("nan"),float("inf"),-float("inf"),-.001,1.01,True),3):
            batch=self.batch(frame,frame*.1)
            batch=replace(batch,observations=(replace(batch.observations[0],pad_score=score),))
            self.observer.observe(batch)
        self.observer.flush()
        self.assertEqual(self.storage.rows,[])

    def test_repeat_window_includes_exactly_three_seconds_but_not_more(self):
        for end,expected in ((4.0,True),(4.000001,False)):
            with self.subTest(end=end):
                storage=MemoryStorage()
                observer=SpoofObserver(storage)
                for frame,tick in enumerate((1.0,1.5,2.0,2.5,end),1):
                    observer.observe(self.batch(frame,tick))
                observer.flush()
                self.assertEqual(any(r["repeated"] for r in storage.rows),expected)

    def test_high_frames_between_low_samples_do_not_count_as_low_votes(self):
        for frame,(tick,score) in enumerate(((1.0,.001),(1.25,.002),
                (1.5,.001),(1.75,.99),(2.0,.001),(2.5,.001),(3.,.001)),1):
            self.feed(frame,tick,(score,))
        self.assertEqual([r["frame_id"] for r in self.storage.rows],[1,3,5,6,7])
        self.assertEqual([r["repeated"] for r in self.storage.rows],[False]*4+[True])

    def test_stale_wrong_session_and_identical_pixels_do_not_warn(self):
        self.feed(1,.1)
        stale=self.batch(2,.2)
        self.tick=2.
        self.assertFalse(self.session.ingest(stale))
        wrong=replace(self.batch(3,2.1),session_id="old-session")
        self.assertFalse(self.session.ingest(wrong))
        identical=replace(self.batch(4,2.2),pixel_digest="frame-1")
        self.assertFalse(self.session.ingest(identical))
        self.observer.flush()
        self.assertEqual(self.storage.rows,[])

    def test_unknown_low_face_still_warns_and_cannot_commit(self):
        batch=self.batch(1,.1)
        batch=replace(batch,observations=(replace(batch.observations[0],identity=None,recognition_ok=False),))
        self.assertTrue(self.session.ingest(batch))
        self.observer.flush()
        for i in range(2,6):
            batch = self.batch(i, i*.6)
            self.assertTrue(self.session.ingest(replace(batch,observations=(
                replace(batch.observations[0],identity=None,recognition_ok=False),))))
        self.observer.flush()
        self.assertIsNone(self.storage.rows[0]["identity"])
        self.assertEqual(self.saved,[])

    def test_committed_result_survives_later_low_frame_and_cancel(self):
        self.feed(1,9.6,(.99,))
        self.feed(2,10.0,(.99,))
        self.assertEqual(self.saved,["real"])
        self.feed(3,10.6,(.001,))
        self.session.cancel()
        self.assertEqual(self.saved,["real"])
        self.assertEqual(self.session.status()["session_report"][0]["status"],"COMMITTED")
        self.assertEqual(self.storage.rows,[])

    def test_storage_failure_retries_without_breaking_attendance(self):
        for i,tick in enumerate((7.,7.6,8.2,8.8),1):
            self.feed(i,tick,(.4,.001))
        self.storage.broken=True
        with self.assertLogs("attendance_app.spoof_observer",level="ERROR"):
            self.feed(5,9.6,(.99,.001))
        self.feed(6,10.0,(.99,.001))
        self.assertEqual(self.saved,["real"])
        self.assertTrue(self.observer.storage_error)
        self.storage.broken=False
        self.observer.flush()
        self.assertFalse(self.observer.storage_error)
        self.assertEqual(len(self.storage.rows),6)

    def test_invalid_or_changed_identity_resets_repeat_chain(self):
        self.feed(1,.1)
        self.feed(2,.6)
        batch=self.batch(3,1.1)
        self.assertTrue(self.session.ingest(replace(batch,observations=(
            replace(batch.observations[0],association_ok=False),))))
        self.feed(4,1.6)
        batch=self.batch(5,2.1)
        self.assertTrue(self.session.ingest(replace(batch,observations=(
            replace(batch.observations[0],identity="other"),))))
        self.observer.flush()
        self.assertFalse(any(r["repeated"] for r in self.storage.rows))

    def test_representative_annotation_marks_correct_box_without_changing_model_frame(self):
        import cv2
        import numpy as np
        frame=np.full((120,160,3),180,dtype=np.uint8)
        original=frame.copy()
        for i,tick in enumerate((.1,.7,1.3,1.9),1):
            self.feed(i,tick)
        self.assertEqual(self.storage.rows, [])
        batch=self.batch(5,2.5)
        self.assertTrue(self.session.ingest(batch))
        self.observer.annotate(5,frame,[{"track_id":1,"box":[40,30,60,70]}])
        self.observer.flush()
        np.testing.assert_array_equal(frame,original)
        image=cv2.imdecode(np.frombuffer(self.storage.rows[-1]["jpeg"],np.uint8),cv2.IMREAD_COLOR)
        self.assertEqual(image.shape,frame.shape)
        self.assertGreater(int(image[30,40,2]),int(image[30,40,0])+60)
        self.assertTrue(all(r["jpeg"] is None for r in self.storage.rows[:-1]))
        self.feed(6,3.1)
        self.assertIsNone(self.storage.rows[-1]["jpeg"])

    def test_sliding_window_reanchors_after_first_sample_expires(self):
        for i,t in enumerate((.1,.52,1.04,1.56,2.08,3.24),1):
            self.feed(i,t)
        self.assertTrue(self.storage.rows[-1]["repeated"])

    def test_alternating_tracks_geometry_and_lost_faces_do_not_pool(self):
        for i in range(1,10):
            self.feed(i,.15*i,(.001,.001))
        self.feed(10,1.5,())
        for i in range(11,20):
            self.feed(i,.15*i,(.001,.001))
        self.assertEqual(self.storage.rows, [])

    def test_escalation_from_ten_dense_frames_replaces_image(self):
        for i in range(1,11):
            self.feed(i,.05*i)
        self.assertEqual(len(self.storage.rows),10)
        self.assertFalse(self.storage.rows[-1]["repeated"])
        self.assertIsNotNone(self.storage.rows[-1]["jpeg"])
        for i,t in enumerate((.7,1.3,1.9,2.5),11):
            self.feed(i,t)
        self.assertTrue(self.storage.rows[-1]["repeated"])
        self.assertIsNotNone(self.storage.rows[-1]["jpeg"])
