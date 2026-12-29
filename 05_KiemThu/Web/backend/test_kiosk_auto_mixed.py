"""One Start, independent IN/OUT decisions. Synthetic frames and a temporary DB."""
from datetime import datetime, timedelta, timezone
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest

from attendance_app.attendance import AttendanceEngine
from attendance_app.kiosk import KioskRecorder, KioskService
from attendance_app.store import Store
from test_early_tracks import Harness, face
from test_kiosk import FakeEnrollment, FakeModels, jpeg


class MixedAutoKioskTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.store = Store(root / "test.sqlite3")
        department = self.store.add_department("Test", "fixture")
        people = [self.store.create_account(name, name, "only-test-secret-123",
                  department_id=department["id"])["id"] for name in ("alpha", "beta", "gamma")]
        self.a, self.b, self.c = people
        self.h = SimpleNamespace(anchor=datetime(2026, 11, 2, tzinfo=timezone.utc), now=-1500)
        self.engine = AttendanceEngine(self.store.path,
            clock=lambda: self.h.anchor + timedelta(seconds=self.h.now))
        self.addCleanup(self.engine.close)
        snapshot = dict(version=1, generation=1, identities={person: [1.] for person in people})
        enrollment = FakeEnrollment(snapshot)
        self.service = KioskService(self.store, self.engine, enrollment, FakeModels(), root)
        self.addCleanup(self.service.close)
        self.recorder = KioskRecorder(self.store, self.engine, enrollment, snapshot)
        self.image = jpeg()
        self.faces = [face(self.a), face(self.b, x=170)]

    def start(self, out_open="07:00:00", in_open="07:00:00"):
        self.engine.set_schedule("2026-11-02", [
            dict(name="first", in_open="06:30", in_close="06:40", work_start="06:40",
                 work_end="07:00", out_open=out_open, out_close="07:05"),
            dict(name="second", in_open=in_open, in_close="07:05", work_start="07:05",
                 work_end="07:15", out_open="07:15", out_close="07:20")])
        # A arrived at 06:35. The synthetic camera starts at 07:00 local time.
        self.assertEqual(self.engine.record("arrival", self.a, "IN")["status"], "accepted")
        self.h = Harness(recorder=self.recorder, employees=[self.a, self.b, self.c], evidence=self.image)
        self.h.session.cancel()  # Harness starts an empty manual IN session by default.
        self.service._session = self.h.session
        self.session_id = self.h.session.start("AUTO")["session_id"]

    def assert_mixed_commit(self):
        public = self.service.status()
        self.assertEqual(public["phase"], "SUMMARY")
        self.assertEqual(public["session_id"], self.session_id)
        results = {row["identity"]: row for row in public["results"] if row["status"] == "COMMITTED"}
        self.assertEqual({person: row["action"] for person, row in results.items()},
                         {self.a: "OUT", self.b: "IN"})
        self.assertCountEqual([(p["employee_id"], p["shift_name"], p["status"])
                               for p in self.engine.list_periods()],
                              [(self.a, "first", "completed"), (self.b, "second", "open")])
        with self.store.connect() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM attendance_events").fetchone()[0], 3)
            rows = db.execute("""SELECT k.employee_id, e.employee_id, e.action, k.event_id,
                                 k.session_id, k.jpeg FROM kiosk_evidence k
                                 JOIN attendance_events e ON k.event_id=e.event_id""")
            self.assertCountEqual([tuple(r) for r in rows], [
                (person, person, action, results[person]["event_id"], self.session_id, self.image)
                for person, action in ((self.a, "OUT"), (self.b, "IN"))])

    def test_same_frame_departure_arrival_and_spoof(self):
        self.start()
        state = self.h.feed(self.faces + [face(self.c, pad=.001, x=330)])
        self.assertEqual({person: row["action"] for person, row in state["results"].items()},
                         {self.a: "OUT", self.b: "IN"})
        self.h.now = 12.
        blocked = [r["identity"] for r in self.service.status()["results"] if r["status"] == "BLOCKED"]
        self.assertEqual(blocked, [self.c])
        self.assert_mixed_commit()

    def test_independent_waits_and_repeated_start(self):
        self.start(out_open="07:00:03", in_open="07:00:05")
        state = self.h.feed(self.faces)
        self.assertEqual({r["identity"]: r["reason"] for r in state["session_report"]},
                         {self.a: "WAITING_OUT_WINDOW", self.b: "WAITING_IN_WINDOW"})
        with self.store.connect() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM attendance_requests").fetchone()[0], 1)
        again = self.h.session.start("AUTO")
        self.assertEqual(again["session_id"], self.session_id)
        self.assertEqual(again["remaining_seconds"], state["remaining_seconds"])
        state = self.h.feed(self.faces, (2., 2.5, 3.))
        self.assertEqual(list(state["results"]), [self.a])
        self.assertEqual(state["results"][self.a]["action"], "OUT")
        state = self.h.feed(self.faces, (3.5, 4., 4.5, 5.))
        self.assertTrue(state["ended_early"])
        self.assert_mixed_commit()

    def test_cancel_while_only_arrival_is_waiting(self):
        self.start(in_open="07:00:03")
        state = self.h.feed(self.faces)
        self.assertEqual(list(state["results"]), [self.a])
        self.assertEqual(self.service.cancel()["phase"], "SUMMARY")
        self.assertFalse(self.h.frame(3., self.faces)["ai_ran"])
        self.assertEqual([(event["employee_id"], event["action"]) for event in self.engine.list_events()],
                         [(self.a, "IN"), (self.a, "OUT")])
        with self.store.connect() as db:
            rows = db.execute("SELECT employee_id FROM kiosk_evidence")
            self.assertEqual([r["employee_id"] for r in rows], [self.a])
