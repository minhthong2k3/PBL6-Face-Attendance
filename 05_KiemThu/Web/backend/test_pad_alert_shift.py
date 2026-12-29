"""Shift attribution and erasure of alerts without a committed kiosk event."""
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sqlite3
import tempfile
import unittest

from attendance_app.attendance import AttendanceEngine
from attendance_app.shift_evidence import alert_shift_id, scope_key
from attendance_app.spoof_alerts import SpoofAlertStore
from attendance_app.store import Store


DAY = "2026-12-24"
FIRST = dict(name="A", in_open="06:00", in_close="06:05", work_start="06:05",
             work_end="07:00", out_open="07:00", out_close="07:05")
SECOND = dict(name="B", in_open="08:00", in_close="08:05", work_start="08:05",
              work_end="09:00", out_open="09:00", out_close="09:05")


def at(value):
    return datetime.fromisoformat(f"{DAY}T{value}+07:00").astimezone(timezone.utc)


class EventlessAlertShiftTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.now = at("05:00")
        self.store = Store(Path(temp.name) / "test.db")
        self.engine = AttendanceEngine(self.store.path, clock=lambda: self.now)
        self.addCleanup(self.engine.close)
        self.alerts = SpoofAlertStore(self.store, now=lambda: self.now)

    def binding(self, when):
        with self.store.connect() as db:
            return alert_shift_id(db, when)

    def record(self, session, when):
        self.alerts.record_batch([dict(
            session_id=session, track_id=1, identity=None, frame_id=i,
            captured_at=(at(when) + timedelta(milliseconds=500*i)).isoformat(),
            pad_score=.001, repeated=i == 4, conflict=False,
            jpeg=b"\xff\xd8fixture\xff\xd9" if i == 4 else None) for i in range(5)])

    def test_missing_schedule_holiday_and_ambiguous_in_out_are_unbound(self):
        with closing(sqlite3.connect(":memory:")) as db:
            self.assertIsNone(alert_shift_id(db, self.now))
        self.assertIsNone(self.binding(at("06:00")))
        self.engine.set_schedule(DAY, [FIRST], holiday=True)
        self.assertIsNone(self.binding(at("06:00")))
        self.engine.set_schedule(DAY, [FIRST, dict(SECOND, in_open="07:04")])
        self.assertIsNone(self.binding(at("07:04")))
        self.assertIsNone(self.binding(at("06:30")))
        self.assertNotEqual(self.binding(at("07:00")), self.binding(at("07:06")))

    def test_exact_business_day_and_window_edges(self):
        self.engine.set_schedule(DAY, [FIRST])
        before = self.binding(at("06:00"))
        self.assertIsNotNone(before)
        self.assertEqual(before, self.binding(at("07:05")))
        self.assertIsNone(self.binding(at("06:05") + timedelta(microseconds=1)))
        self.now = at("06:03")
        self.engine.set_schedule(DAY, [dict(FIRST, name="replacement")])
        self.assertIsNone(self.binding(at("06:01")))
        self.assertNotEqual(before, self.binding(at("06:04")))

    def test_remove_one_shift_without_a_single_committed_period(self):
        original = self.engine.set_schedule(DAY, [FIRST, SECOND])
        self.now = at("10:00")
        self.record("drop", "06:01")
        self.record("keep", "08:01")
        self.record("outside", "07:15")
        self.record("mixed", "06:01")
        with self.store.connect() as db:
            db.execute("CREATE TABLE kiosk_evidence(session_id TEXT, event_id TEXT, employee_id TEXT)")
            db.execute("INSERT INTO kiosk_evidence VALUES('mixed','e','person')")
            db.execute("""INSERT INTO account_audit(actor,action,detail)
                VALUES('admin','spoof_alert_reviewed','{"session_id":"drop","note":"ok"}')""")
        renamed = dict(FIRST, name="renamed")
        self.engine.set_schedule(DAY, [renamed, SECOND], shift_origins=["A", "B"],
                                 expected_version=original["version"])
        with self.store.connect() as db:
            self.assertIsNotNone(db.execute("SELECT 1 FROM spoof_alert_images WHERE session_id='drop'").fetchone())
        self.engine.set_schedule(DAY, [SECOND])
        self.record("drop", "06:01")  # retries cannot bring back removed photos
        with self.store.connect() as db:
            for table in ("spoof_alerts", "spoof_alert_observations", "spoof_alert_images"):
                self.assertEqual({r[0] for r in db.execute(f"SELECT session_id FROM {table}")},
                                 {"outside", "keep", "mixed"})
            self.assertIsNotNone(db.execute("SELECT 1 FROM spoof_purged_scopes WHERE scope_key=?",
                                            (scope_key("drop"),)).fetchone())
            self.assertIsNone(db.execute("SELECT 1 FROM account_audit WHERE action='spoof_alert_reviewed'").fetchone())
            self.assertIsNone(db.execute("SELECT 1 FROM attendance_periods").fetchone())

    def test_eventless_delete_rolls_back_with_schedule(self):
        self.engine.set_schedule(DAY, [FIRST])
        self.now = at("06:02")
        self.record("blocked", "06:01")
        with self.store.connect() as db:
            db.execute("""CREATE TRIGGER test_block BEFORE DELETE ON spoof_alerts
                BEGIN SELECT RAISE(ABORT, 'test rollback'); END""")
        with self.assertRaises(sqlite3.IntegrityError):
            self.engine.set_schedule(DAY, [])
        self.assertEqual(len(self.engine.get_schedule(DAY)["shifts"]), 1)
        with self.store.connect() as db:
            self.assertIsNotNone(db.execute("SELECT 1 FROM spoof_alert_images").fetchone())
            self.assertEqual(db.execute("SELECT COUNT(*) FROM spoof_alert_observations").fetchone()[0],5)
