"""Replay synthetic PAD sessions through the real tracker, kiosk and temporary SQLite."""
from datetime import datetime, timedelta, timezone
from pathlib import Path
import tempfile
import unittest

from attendance_app.attendance import AttendanceEngine
from attendance_app.kiosk import KioskRecorder, KioskService
from attendance_app.store import Store
from test_early_tracks import Harness, face
from test_kiosk import FakeEnrollment, FakeModels, jpeg


class PadReviewSessionTests(unittest.TestCase):
    day = "2026-11-02"

    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="pad_review_")
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.store = Store(root / "trial.sqlite3")
        department = self.store.add_department("Test", "fixture")
        self.employee = self.store.create_account("sample", "Sample", "not-real-1234",
                                                  department_id=department["id"])["id"]
        snapshot = dict(version=1, generation=1, identities={self.employee: [1.]})
        enrollment = FakeEnrollment(snapshot)
        self.engine = AttendanceEngine(self.store.path)
        self.addCleanup(self.engine.close)
        self.kiosk = KioskService(self.store, self.engine, enrollment, FakeModels(), root)
        self.addCleanup(self.kiosk.close)
        recorder = KioskRecorder(self.store, self.engine, enrollment, snapshot)
        self.h = Harness(recorder=recorder, employees=[self.employee], evidence=jpeg())
        self.engine.clock = lambda: self.h.anchor + timedelta(seconds=self.h.now)
        self.kiosk.alerts.now = self.engine.clock
        self.kiosk.early_tracks = True
        self.kiosk.update_settings(.7, "fixture")
        self.kiosk.activate_idle()
        self.kiosk._session = self.h.session
        self.h.session.alert_observer = self.h.observer = self.kiosk.alert_observer
        # Harness starts in manual IN mode. Exercise the Pi single-button path.
        self.h.session.cancel()
        self.h.session.start("AUTO")

    def schedule(self):
        self.engine.set_schedule(self.day, [dict(name="trial", in_open="07:00:00",
            in_close="07:01:00", work_start="07:00:00", work_end="07:05:00",
            out_open="07:04:00", out_close="07:06:00")])

    def finish(self, expected_events=0):
        self.h.now = 12.
        self.kiosk._last_view = self.h.engine.last_view
        state = self.kiosk.status()
        self.assertEqual(state["phase"], "SUMMARY")
        self.kiosk.alert_observer.flush()
        with self.store.connect() as db:
            for table in ("attendance_events", "kiosk_evidence"):
                self.assertEqual(db.execute("SELECT COUNT(*) FROM " + table).fetchone()[0],
                                 expected_events, table)
        return {row["track_id"]: row for row in state["results"]}

    def alert(self, level):
        page = self.kiosk.alerts.list(self.day)
        self.assertEqual(page["total"], 1)
        row, = page["alerts"]
        self.assertEqual(row["level"], level)
        self.assertEqual(row["session_id"], self.h.session.session_id)
        # Polling a completed session must not change its alert revision.
        self.kiosk.status()
        self.kiosk.alert_observer.flush()
        self.assertEqual(self.kiosk.alerts.get(row["session_id"]), row)
        return row

    def test_same_identity_conflict_only_after_deadline_without_fictitious_low_pad(self):
        self.schedule()
        pair = [face(self.employee), face(self.employee, x=170)]
        self.h.feed(pair, (10., 10.5, 11., 11.5, 11.9))
        self.assertTrue(self.kiosk.status()["busy"])
        self.assertEqual(self.kiosk.alerts.list()["total"], 0)
        result = self.finish()
        self.assertEqual({item["reason"] for item in result.values()}, {"SAME_ID_CONFLICT"})
        alert = self.alert("review")
        self.assertEqual(alert["committed_events"], [])
        self.assertEqual(alert["low_frame_count"], 0)
        self.assertTrue(alert["tracks"])
        for track in alert["tracks"]:
            self.assertTrue(track["conflict"])
            self.assertEqual(track["low_count"], 0)
            self.assertIsNone(track["min_pad"])

    def test_same_identity_resolution_remains_independent_of_admin_threshold(self):
        self.schedule()
        pair = [face(self.employee), face(self.employee, .001, 170)]
        self.h.feed(pair, (.1, .7, 1.3, 1.9))
        self.assertEqual(self.kiosk.status()["results"][0]["status"], "COMMITTED")
        self.assertEqual(self.kiosk.alerts.list()["total"], 0)
        self.h.frame(2.5, pair)
        result = self.finish(expected_events=1)
        self.assertEqual(result[1]["status"], "COMMITTED")
        self.assertFalse(result[1].get("alert_spoof"))
        self.assertEqual(result[2]["reason"], "SAME_ID_SPOOF_BLOCKED")
        self.assertTrue(result[2]["alert_spoof"])
        alert = self.alert("repeated")
        self.assertEqual([e["action"] for e in alert["committed_events"]], ["IN"])
        self.assertEqual([t["track_id"] for t in alert["tracks"]], [2])
        self.assertFalse(alert["tracks"][0].get("conflict"))
        self.engine.set_schedule(self.day, [])
        self.assertIsNone(self.kiosk.alerts.get(alert["session_id"]))

    def test_unknown_strong_evidence_without_schedule_survives_loss(self):
        self.h.feed([face(None, .0004)], (.1, .7, 1.3, 1.9, 2.5))
        self.h.frame(3., [])
        self.finish()
        alert = self.alert("repeated")
        self.assertEqual(alert["committed_events"], [])
        self.assertIsNone(alert["tracks"][0]["identity"])
        self.assertEqual(alert["tracks"][0]["low_count"], 5)
        self.assertEqual(datetime.fromisoformat(alert["first_seen"]),
                         datetime(2026, 11, 2, 0, 0, 0, 100000, timezone.utc))
        # A later-created shift covering that time does not own this alert.
        self.schedule()
        self.engine.set_schedule(self.day, [])
        self.assertEqual(self.kiosk.alerts.get(alert["session_id"]), alert)

    def test_scheduled_spoof_without_commit_is_erased_with_the_shift(self):
        self.schedule()
        self.h.feed([face(self.employee, .001)], (.1, .7, 1.3, 1.9, 2.5))
        self.finish()
        alert = self.alert("repeated")
        session = alert["session_id"]
        image, = alert["images"]
        self.assertTrue(self.kiosk.alerts.read_image(session, image["image_id"]))
        self.engine.set_schedule(self.day, [])
        self.assertIsNone(self.kiosk.alerts.get(session))
        self.assertIsNone(self.kiosk.alerts.read_image(session, image["image_id"]))
        self.assertEqual(self.kiosk.alerts.list(self.day)["total"], 0)

    def test_holiday_does_not_hide_low_track_or_flag_real_face(self):
        self.engine.set_schedule(self.day, [], holiday=True)
        pair = [face(self.employee), face(None, .001, 170)]
        self.h.feed(pair, (.1, .7, 1.3, 1.9, 2.5))
        result = self.finish()
        self.assertEqual(result[1]["reason"], "HOLIDAY")
        self.assertFalse(result[1].get("alert_spoof"))
        self.assertTrue(result[2]["alert_spoof"])
        alert = self.alert("repeated")
        self.assertEqual(alert["committed_events"], [])
        self.assertEqual([t["track_id"] for t in alert["tracks"]], [2])

    def test_no_schedule_genuine_face_does_not_trigger_review(self):
        self.h.feed([face(self.employee)])
        result = self.finish()
        self.assertEqual(result[1]["reason"], "SCHEDULE_NOT_CONFIGURED")
        self.assertFalse(result[1].get("alert_low_pad"))
        self.assertEqual(self.kiosk.alerts.list()["total"], 0)

    def test_outside_window_refusal_keeps_only_strong_warning(self):
        self.engine.set_schedule(self.day, [dict(name="later", in_open="08:00:00",
            in_close="08:01:00", work_start="08:00:00", work_end="08:05:00",
            out_open="08:04:00", out_close="08:06:00")])
        self.h.feed([face(self.employee), face(None, .001, 170)], (.1, .7, 1.3, 1.9, 2.5))
        result = self.finish()
        self.assertEqual(result[1]["reason"], "OUTSIDE_IN_WINDOW")
        self.assertFalse(result[1].get("alert_low_pad"))
        self.assertEqual([t["track_id"] for t in self.alert("repeated")["tracks"]], [2])

    def test_transient_same_identity_does_not_survive_disappearance(self):
        self.h.feed([face(self.employee), face(self.employee, x=170)])
        self.h.frame(2., [])
        self.finish()
        self.assertEqual(self.kiosk.alerts.list()["total"], 0)

    def test_sparse_low_frames_and_low_final_frame_trigger_retry_only(self):
        # The final frame in the false-rejection trial was extremely low.
        # Eight dips, grouped in four pairs, still do not justify an alert.
        for when in (8., 9., 10., 11.):
            self.h.frame(when, [face(self.employee, .001)])
            self.h.frame(when + .1, [face(self.employee, .001)])
        result = self.finish()
        self.assertTrue(result[1]["alert_low_pad"])
        self.assertFalse(result[1]["alert_spoof"])
        self.assertEqual(self.kiosk.alerts.list()["total"], 0)

    def test_ten_dense_low_frames_without_spaced_proof_need_review(self):
        self.h.feed([face(self.employee, .001)], tuple(i / 10 for i in range(1, 11)))
        result = self.finish()
        self.assertTrue(result[1]["alert_low_pad"])
        self.assertFalse(result[1]["alert_spoof"])
        alert = self.alert("review")
        self.assertEqual(alert["tracks"][0]["low_count"], 10)
        self.assertFalse(alert["tracks"][0].get("conflict"))

    def test_short_dip_followed_by_success_is_not_an_alert(self):
        self.schedule()
        self.h.feed([face(self.employee, .001)], (.1, .4, .7))
        self.h.feed([face(self.employee)], (1., 1.5, 2., 2.6))
        result = self.finish(expected_events=1)
        self.assertEqual(result[1]["status"], "COMMITTED")
        self.assertFalse(result[1].get("alert_spoof"))
        self.assertEqual(self.kiosk.alerts.list()["total"], 0)

    def test_interrupted_short_chains_do_not_pool_before_terminal_conflict(self):
        self.h.feed([face(self.employee,.001)], (.1,.6,1.1))
        self.h.frame(1.3, [])
        self.h.feed([face(self.employee,.001)], (1.7,2.3,2.9))
        self.finish()
        self.assertEqual(self.kiosk.alerts.list()["total"],0)

    def test_conflict_with_same_low_samples_does_not_double_count(self):
        pair = [face(self.employee,.001), face(self.employee,.001,170)]
        self.h.feed(pair,(9.,9.6,10.2,10.8,11.4))
        self.finish()
        alert = self.alert("repeated")
        self.assertEqual(alert["low_frame_count"],5)
        self.assertEqual(len(alert["tracks"]),2)
        for track in alert["tracks"]:
            self.assertTrue(track["conflict"])
            self.assertEqual(track["low_count"],5)

    def test_cancellation_does_not_promote_transient_conflict(self):
        self.h.feed([face(self.employee),face(self.employee,x=170)], (.1,.6,1.1))
        self.h.session.cancel()
        self.finish()
        self.assertEqual(self.kiosk.alerts.list()["total"],0)

    def test_invalid_geometry_and_empty_frames_are_not_pad_evidence(self):
        tiny = face(None, None)
        tiny["quality"] = False
        self.h.feed([tiny], tuple(i / 5 for i in range(1, 16)))
        self.h.frame(3.2, [])
        self.finish()
        self.assertEqual(self.kiosk.alerts.list()["total"], 0)


if __name__ == "__main__":
    unittest.main()
