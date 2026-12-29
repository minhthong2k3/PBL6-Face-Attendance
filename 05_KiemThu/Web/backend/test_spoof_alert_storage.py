"""Admin-only warning persistence using isolated synthetic observations."""
from datetime import datetime, timedelta, timezone
import json
import math
from pathlib import Path
import tempfile
import unittest

from attendance_app.attendance import AttendanceEngine
from attendance_app.spoof_alerts import Conflict, SpoofAlertStore
from attendance_app.store import Store


IMAGE = b"\xff\xd8synthetic-representative-image\xff\xd9"


class SpoofAlertStorageTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="spoof_alert_storage_")
        self.now = datetime.fromisoformat("2026-10-26T09:00:00+07:00")
        self.store = Store(Path(self.temp.name) / "test.sqlite3")
        self.attendance = AttendanceEngine(self.store.path, clock=lambda: self.now)
        with self.store.connect() as db:
            db.execute("""CREATE TABLE kiosk_evidence (
                event_id TEXT PRIMARY KEY REFERENCES attendance_events(event_id),
                employee_id TEXT NOT NULL,session_id TEXT NOT NULL)""")
        department = self.store.add_department("IT", "fixture")
        self.employee = self.store.create_account("person", "Người đã chấm", "not-real-password-123",
                                                 department_id=department["id"])
        self.other = self.store.create_account("other", "Mặt nghi ngờ", "not-real-password-123",
                                              department_id=department["id"])
        self.admin = self.store.create_account("admin", "Quản trị", "not-real-password-123", role="admin")
        self.attendance.set_schedule("2026-10-26", [dict(name="Sáng", in_open="08:00:00",
            in_close="09:15:00", work_start="09:00:00", work_end="10:00:00",
            out_open="09:00:00", out_close="10:15:00")])
        self.alerts = SpoofAlertStore(self.store, now=lambda: self.now)

    def tearDown(self):
        self.attendance.close()
        self.temp.cleanup()

    def record(self, **changes):
        args = dict(session_id="session-1", track_id=2, identity=self.other["id"], frame_id=1,
                    captured_at=self.now.isoformat(), pad_score=0.001, repeated=False, jpeg=IMAGE)
        args.update(changes)
        return self.alerts.record(**args)

    def commit(self, session="session-1", action="IN", event="event-1"):
        def save(db, result):
            db.execute("INSERT INTO kiosk_evidence VALUES (?,?,?)", (event, self.employee["id"], session))
        result = self.attendance.record(event, self.employee["id"], action, on_accept=save)
        self.assertEqual(result["status"], "accepted")
        return result

    def test_pending_hidden_then_commit_exposes_warning_without_changing_attendance(self):
        self.record()
        self.assertIsNone(self.alerts.get("session-1"))
        self.assertEqual(self.alerts.list()["total"], 0)
        with self.store.connect() as db:
            image_id = db.execute("SELECT image_id FROM spoof_alert_images").fetchone()[0]
        self.assertIsNone(self.alerts.read_image("session-1", image_id))
        self.commit()
        with self.store.connect() as db:
            before = [dict(row) for row in db.execute("SELECT * FROM attendance_periods")]
        alert = self.alerts.get("session-1")
        self.assertEqual(alert["level"], "review")
        self.assertEqual(alert["committed_events"][0]["display_name"], "Người đã chấm")
        self.assertEqual(alert["tracks"][0]["display_name"], "Mặt nghi ngờ")
        self.assertEqual(self.alerts.read_image("session-1", image_id), IMAGE)
        self.alerts.review("session-1", self.admin["id"], True, "Đã đối chiếu", alert["revision"])
        with self.store.connect() as db:
            after = [dict(row) for row in db.execute("SELECT * FROM attendance_periods")]
        self.assertEqual(after, before)

    def test_replayed_frame_does_not_increment_counts_or_revision(self):
        self.record()
        self.commit()
        old = self.alerts.get("session-1")
        self.assertFalse(self.record(repeated=True))
        self.assertEqual(self.alerts.get("session-1"), old)
        self.record(track_id=3, identity=None)
        alert = self.alerts.get("session-1")
        self.assertEqual(alert["low_frame_count"], 1)
        self.assertEqual(len(alert["tracks"]), 2)

    def test_repeated_escalation_uses_new_representative_for_that_track(self):
        self.record()
        self.commit()
        old = self.alerts.get("session-1")["images"][0]
        self.record(frame_id=2, captured_at=(self.now + timedelta(seconds=1)).isoformat(),
                    repeated=True, pad_score=0.0002, jpeg=b"\xff\xd8repeat\xff\xd9")
        alert = self.alerts.get("session-1")
        self.assertEqual(alert["level"], "repeated")
        self.assertEqual(alert["tracks"][0]["min_pad"], 0.0002)
        self.assertEqual(alert["tracks"][0]["low_count"], 2)
        self.assertEqual(alert["images"][0]["image_id"], old["image_id"])
        self.assertEqual(alert["images"][0]["pad_score"], 0.0002)

    def test_unknown_and_identity_change_never_label_as_one_employee(self):
        self.record(identity=None)
        self.record(frame_id=2)
        self.commit()
        track = self.alerts.get("session-1")["tracks"][0]
        self.assertIsNone(track["identity"])
        self.assertIn("thay đổi", track["display_name"])

    def test_maximum_four_representatives_per_session(self):
        for track in range(10):
            self.record(track_id=track)
        self.commit()
        self.assertEqual(len(self.alerts.get("session-1")["images"]), 4)
        self.assertEqual(len(self.alerts.get("session-1")["tracks"]), 10)

    def test_exact_30_day_expiry_and_purge_keep_metadata(self):
        self.record()
        self.commit()
        image_id = self.alerts.get("session-1")["images"][0]["image_id"]
        self.now += timedelta(days=30) - timedelta(microseconds=1)
        self.assertEqual(self.alerts.read_image("session-1", image_id), IMAGE)
        self.now += timedelta(microseconds=1)
        self.assertIsNone(self.alerts.read_image("session-1", image_id))
        self.assertFalse(self.alerts.get("session-1")["images"][0]["available"])
        self.assertEqual(self.alerts.purge_images(), 1)
        self.assertEqual(self.alerts.purge_images(), 0)
        self.assertEqual(self.alerts.get("session-1")["low_frame_count"], 1)

    def test_corrupt_or_wrong_session_image_not_served(self):
        self.record()
        self.commit()
        image_id = self.alerts.get("session-1")["images"][0]["image_id"]
        self.assertIsNone(self.alerts.read_image("session-other", image_id))
        with self.store.connect() as db:
            db.execute("UPDATE spoof_alert_images SET jpeg=? WHERE image_id=?", (b"broken", image_id))
        self.assertIsNone(self.alerts.read_image("session-1", image_id))

    def test_review_audit_optimistic_lock_and_new_frame_reopens(self):
        self.record()
        self.commit()
        reviewed = self.alerts.review("session-1", self.admin["id"], True, "  Đã xem  ", 1)
        self.assertTrue(reviewed["reviewed"])
        self.assertEqual(reviewed["note"], "Đã xem")
        self.assertEqual(reviewed["reviewed_by_name"], "Quản trị")
        with self.assertRaises(Conflict):
            self.alerts.review("session-1", self.admin["id"], True, "stale", 1)
        self.record(frame_id=2)
        reopened = self.alerts.get("session-1")
        self.assertFalse(reopened["reviewed"])
        self.assertEqual(reopened["note"], "Đã xem")
        self.assertEqual(reopened["revision"], 3)
        self.assertIsNone(reopened["reviewed_at"])
        with self.store.connect() as db:
            audit = db.execute("SELECT detail FROM account_audit WHERE action='spoof_alert_reviewed'").fetchall()
        self.assertEqual(len(audit), 1)
        detail = json.loads(audit[0][0])
        self.assertFalse(detail["before"]["reviewed"])
        self.assertEqual(detail["after"]["note"], "Đã xem")

    def test_invalid_pad_and_invalid_review_not_written(self):
        for score in (0.002, math.nextafter(.002,1), 0.1, 0.5, 0.9, -0.1,
                      float("nan"), float("inf"), -float("inf"), 1.01, True):
            with self.assertRaises(ValueError):
                self.record(pad_score=score)
        with self.store.connect() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM spoof_alert_observations").fetchone()[0],0)
        self.record()
        self.commit()
        for actor, note in ((self.employee["id"], "x"), (self.admin["id"], "x" * 2001)):
            with self.assertRaises(ValueError):
                self.alerts.review("session-1", actor, True, note, 1)
        with self.assertRaises(KeyError):
            self.alerts.review("missing", self.admin["id"], True, "x", 1)

    def test_invalid_or_missing_image_retains_warning(self):
        self.record(jpeg=b"not a jpeg")
        self.commit()
        alert = self.alerts.get("session-1")
        self.assertEqual(alert["low_frame_count"], 1)
        self.assertEqual(alert["images"], [])

    def test_zero_and_next_float_below_threshold_are_stored_without_rounding(self):
        for frame,score in enumerate((0,math.nextafter(.002,0)),1):
            self.assertTrue(self.record(frame_id=frame,pad_score=score))
        self.commit()
        self.assertEqual(self.alerts.get("session-1")["low_frame_count"],2)
        with self.store.connect() as db:
            scores=[r[0] for r in db.execute("SELECT pad_score FROM spoof_alert_observations ORDER BY frame_id")]
        self.assertEqual(scores,[0,math.nextafter(.002,0)])

    def test_historical_warning_from_old_threshold_is_preserved_on_restart(self):
        self.record()
        self.commit()
        # Reproduce a persisted row from the previous policy, not a new ingestion.
        with self.store.connect() as db:
            db.execute("UPDATE spoof_alert_observations SET pad_score=0.1")
            db.execute("UPDATE spoof_alert_images SET pad_score=0.1")
            before=[dict(r) for r in db.execute("SELECT * FROM attendance_events")]
        self.alerts.review("session-1",self.admin["id"],True,"Lịch sử đã xem",1)
        original=self.alerts.get("session-1")
        restarted=SpoofAlertStore(self.store,now=lambda:self.now)
        self.assertEqual(restarted.get("session-1"),original)
        self.assertEqual(original["tracks"][0]["min_pad"],0.1)
        self.assertTrue(original["reviewed"])
        with self.assertRaises(ValueError):
            self.record(frame_id=2,pad_score=0.1)
        self.assertEqual(restarted.get("session-1"),original)
        with self.store.connect() as db:
            self.assertEqual([dict(r) for r in db.execute("SELECT * FROM attendance_events")],before)

    def test_day_filter_pagination_and_restart(self):
        self.record()
        self.commit()
        self.now += timedelta(minutes=1)
        self.record(session_id="session-2")
        self.commit(session="session-2", action="OUT", event="event-2")
        restarted = SpoofAlertStore(self.store, now=lambda: self.now)
        page = restarted.list(day="2026-10-26", limit=1)
        self.assertEqual(page["total"], 2)
        self.assertEqual(page["alerts"][0]["session_id"], "session-2")
        self.assertEqual(restarted.list(offset=1, limit=1)["alerts"][0]["session_id"], "session-1")
        self.assertEqual(restarted.list(day="2026-10-25")["total"], 0)
        for kwargs in ({"day": "bad"}, {"offset": -1}, {"limit": 101}, {"limit": True}):
            with self.assertRaises(ValueError):
                restarted.list(**kwargs)


if __name__ == "__main__":
    unittest.main()
