"""Auto routing regression tests. Only temporary databases and synthetic clocks."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from attendance_app.api import create_app
from attendance_app.attendance import AttendanceEngine
from test_attendance import DAY, FakeClock, shift
from test_pi_local_authorize import AUTHORIZE, LOCAL_URL, PI_TLS, NoInferenceModels


class AutoRules(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "attendance.sqlite3"
        self.clock = FakeClock()
        self.engine = AttendanceEngine(self.path, self.clock)
        self.addCleanup(self.engine.close)

    def at(self, time):
        self.clock.set(f"{DAY}T{time}+07:00")

    def configure(self, shifts, holiday=False):
        self.assertEqual(self.engine.set_schedule(DAY, shifts, holiday)["status"], "accepted")

    def auto(self, key, **opts):
        return self.engine.record(key, "a", "AUTO", **opts)

    def test_no_schedule_or_holiday_never_creates_an_event(self):
        self.at("07:00:00")
        self.assertEqual(self.auto("1")["reason"], "schedule_not_configured")
        self.configure([], holiday=True)
        self.assertEqual(self.auto("2")["reason"], "holiday")
        self.assertEqual(self.engine.list_events(), [])

    def test_boundaries_and_no_fallback_from_early_out_to_in(self):
        self.configure([shift(in_close="07:02:00", out_open="07:04:00")])
        self.assertEqual(self.auto("1")["reason"], "outside_in_window")
        self.at("07:00:00")
        start = self.auto("2")
        self.assertEqual(start["reason"], "in_recorded")
        self.at("07:01:00")
        self.assertEqual(self.auto("3")["reason"], "outside_out_window")
        self.at("07:03:56")
        self.assertIsNone(self.engine.window_wait("a", "AUTO", 4))
        self.assertEqual(self.engine.window_wait("a", "AUTO", 5), ("OUT", 4))
        self.at("07:05:00")
        self.assertEqual(self.auto("4")["reason"], "out_recorded")
        self.assertEqual(self.auto("5")["reason"], "outside_in_window")
        self.assertEqual(self.engine.summary("a", DAY)["seconds"], 300)
        self.assertEqual(self.auto("2"), start)
        self.assertEqual(len(self.engine.list_events()), 2)

    def test_expired_out_cannot_close_previous_shift_or_block_next_in(self):
        self.configure([shift(), shift("Later", in_open="07:05:05", in_close="07:06:00",
            work_start="07:06:00", work_end="07:10:00", out_open="07:10:00", out_close="07:11:00")])
        self.at("07:01:00")
        self.assertEqual(self.auto("x")["action"], "IN")
        self.at("07:05:01")
        self.assertEqual(self.engine.window_wait("a", "AUTO", 6), ("IN", 4))
        self.at("07:05:05")
        self.assertEqual(self.auto("y")["reason"], "in_recorded")
        self.assertEqual([r["action"] for r in self.engine.list_events()], ["IN", "IN"])

    def test_replay_concurrently_in_an_overlapping_window(self):
        self.configure([shift()])
        self.at("07:01:00")
        other = AttendanceEngine(self.path, self.clock)
        self.addCleanup(other.close)
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda eng: eng.record("k", "a", "AUTO"), [self.engine, other]))
        self.assertEqual(results[0], results[1])
        self.assertEqual(results[0]["reason"], "in_recorded")
        self.assertEqual(other.record("k", "b", "AUTO")["reason"], "event_id_conflict")
        self.assertEqual(other.record("k", "a", "IN")["reason"], "event_id_conflict")
        self.assertEqual(len(other.list_events()), 1)
        self.at("07:02:00")
        self.assertEqual(self.auto("second-session")["reason"], "out_recorded")
        self.assertEqual(self.auto("k"), results[0])
        self.assertEqual(len(other.list_events()), 2)

    def test_rollback_and_revoked_admission_leave_no_phantom_out(self):
        self.configure([shift()])
        self.at("07:00:00")
        def fail(db, result):
            raise OSError("synthetic evidence failure")
        with self.assertRaises(OSError):
            self.auto("k", on_accept=fail)
        self.assertEqual(self.auto("k", admission_check=lambda db: False)["reason"], "admission_revoked")
        self.assertEqual(self.engine.list_events(), [])
        self.assertEqual(self.auto("k")["reason"], "in_recorded")

    def test_midnight_does_not_carry_over_a_previous_check_in(self):
        self.configure([shift()])
        self.at("07:00:00")
        self.auto("1")
        self.clock.set(datetime.fromisoformat("2026-10-21T00:00:00+07:00"))
        self.assertEqual(self.auto("2")["reason"], "schedule_not_configured")
        self.assertEqual(len(self.engine.list_events()), 1)


class AutoAPI(unittest.TestCase):
    def test_pi_auth_csrf_camera_gate_auto_default_and_legacy_calls(self):
        with tempfile.TemporaryDirectory() as directory:
            app = create_app(Path(directory), model_bundle=NoInferenceModels(), deployment=PI_TLS)
            with TestClient(app, base_url=LOCAL_URL, client=("127.0.0.1", 8888)) as c:
                path = "/api/kiosk/start"
                headers = {"origin": LOCAL_URL, "x-csrf-token": c.get("/api/session").json()["csrf_token"]}
                self.assertEqual(c.post(path, json={}, headers=headers).status_code, 403)
                self.assertEqual(c.post(AUTHORIZE, headers=headers).status_code, 200)
                self.assertEqual(c.post(path, json={}).status_code, 403)
                self.assertEqual(c.post(path, json={}, headers=headers).status_code, 400)
                with patch.object(app.state.kiosk, "start_session", return_value={"ok": True}) as start:
                    for payload, mode in [({}, "AUTO"), ({"direction":"IN"}, "IN"), ({"direction":"OUT"}, "OUT")]:
                        self.assertEqual(c.post(path, json=payload, headers=headers).status_code, 200)
                        start.assert_called_once_with(mode)
                        start.reset_mock()
                    for payload in [{"direction":"INVALID"}, {"employee_id":"a"}]:
                        self.assertEqual(c.post(path, json=payload, headers=headers).status_code, 422)
                    start.assert_not_called()

