"""Report requests must use one server-clock snapshot, even at a deadline."""
from datetime import datetime
from pathlib import Path
import tempfile
import unittest

from fastapi.testclient import TestClient

from attendance_app.api import create_app


class ReportSnapshotTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="report_snapshot_")
        self.now = datetime.fromisoformat("2026-10-24T09:00:00+07:00")
        self.clock_calls = 0
        self.clock_values = None

        def clock():
            self.clock_calls += 1
            if self.clock_values:
                return self.clock_values[min(self.clock_calls - 1, len(self.clock_values) - 1)]
            return self.now

        self.app = create_app(Path(self.temp.name), clock=clock)
        self.engine = self.app.state.engine
        store = self.app.state.store
        dept = store.add_department("IT", "test")
        self.employee = store.create_account("person", "Nhân viên thử", "test-person-123",
                                             department_id=dept["id"])
        self.other = store.create_account("other", "Nhân viên khác", "test-other-123",
                                          department_id=dept["id"])
        store.create_account("admin", "Admin", "test-admin-123", role="admin")
        self.engine.set_schedule("2026-10-24", [dict(
            name="Buổi thử", in_open="08:59:00", in_close="09:05:00",
            work_start="09:00:00", work_end="09:05:00",
            out_open="09:00:00", out_close="09:06:00")])
        # Do not enter ASGI lifespan: no background maintenance or model/camera work.
        self.client = TestClient(self.app)
        self.login("person", "test-person-123")

    def tearDown(self):
        self.client.close()
        self.app.state.kiosk.close()
        self.app.state.enrollment.close()
        self.engine.close()
        self.temp.cleanup()

    def login(self, username, password):
        csrf = self.client.get("/api/session").json()["csrf_token"]
        response = self.client.post("/api/login", json={"username": username, "password": password},
                                    headers={"X-CSRF-Token": csrf})
        self.assertEqual(response.status_code, 200, response.text)

    def set_clock_edge(self, *values):
        self.clock_calls = 0
        self.clock_values = [datetime.fromisoformat(value) for value in values]

    def record(self, action, employee=None):
        employee = employee or self.employee
        result = self.engine.record(f"{employee['id']}-{action}", employee["id"], action)
        self.assertEqual(result["status"], "accepted", result)

    def test_month_keeps_current_day_provisional_at_midnight(self):
        self.record("IN")
        self.now = datetime.fromisoformat("2026-10-24T09:05:00+07:00")
        self.record("OUT")
        self.set_clock_edge("2026-10-24T23:59:59.999999+07:00", "2026-10-25T00:00:00+07:00")
        response = self.client.get("/api/month?month=2026-10")
        self.assertEqual(response.status_code, 200, response.text)
        payload = response.json()
        today, tomorrow = payload["days"][23:25]
        self.assertFalse(today["finalized"], payload)
        self.assertEqual(today["credit"], 1)
        self.assertTrue(tomorrow["future"])
        self.assertEqual(payload["total_finalized"], 0)
        self.assertEqual(self.clock_calls, 1)

    def test_attendance_period_and_summary_agree_at_out_deadline(self):
        self.record("IN")
        self.set_clock_edge("2026-10-24T09:06:00+07:00", "2026-10-24T09:06:00+07:00",
                            "2026-10-24T09:06:00.000001+07:00")
        response = self.client.get("/api/attendance?day=2026-10-24")
        self.assertEqual(response.status_code, 200, response.text)
        payload = response.json()
        self.assertEqual(payload["periods"][0]["status"], "open")
        self.assertEqual(payload["summary"]["shifts"][0]["open_count"], 1, payload)
        self.assertEqual(payload["summary"]["shifts"][0]["missing_out_count"], 0)
        self.assertEqual(self.clock_calls, 1)

    def test_dashboard_uses_same_deadline_for_every_employee(self):
        self.record("IN")
        self.record("IN", self.other)
        self.login("admin", "test-admin-123")
        self.set_clock_edge("2026-10-24T09:06:00+07:00", "2026-10-24T09:06:00+07:00",
                            "2026-10-24T09:06:00.000001+07:00")
        response = self.client.get("/api/dashboard?day=2026-10-24")
        self.assertEqual(response.status_code, 200, response.text)
        payload = response.json()
        self.assertEqual([p["status"] for p in payload["employees"]], ["inside", "inside"], payload)
        self.assertEqual(payload["totals"]["inside"], 2)
        self.assertEqual(payload["totals"]["missing"], 0)
        self.assertEqual(self.clock_calls, 1)

    def test_default_attendance_day_comes_from_same_snapshot(self):
        self.record("IN")
        self.now = datetime.fromisoformat("2026-10-24T09:05:00+07:00")
        self.record("OUT")
        self.set_clock_edge("2026-10-24T23:59:59.999999+07:00", "2026-10-25T00:00:00+07:00")
        payload = self.client.get("/api/attendance").json()
        self.assertEqual(payload["summary"]["day"], "2026-10-24")
        self.assertFalse(payload["summary"]["finalized"], payload)
        self.assertEqual(self.clock_calls, 1)

    def test_next_month_read_finalizes_yesterday_and_exposes_today(self):
        self.record("IN")
        self.now = datetime.fromisoformat("2026-10-24T09:05:00+07:00")
        self.record("OUT")
        self.set_clock_edge("2026-10-24T23:59:59.999999+07:00")
        before = self.client.get("/api/month?month=2026-10").json()
        self.assertFalse(before["days"][23]["finalized"])
        self.set_clock_edge("2026-10-25T00:00:00+07:00")
        after = self.client.get("/api/month?month=2026-10").json()
        self.assertTrue(after["days"][23]["finalized"])
        self.assertEqual(after["total_finalized"], 1)
        self.assertFalse(after["days"][24].get("future", False))
        self.assertFalse(after["days"][24]["finalized"])
        self.assertTrue(after["days"][25]["future"])
        self.assertEqual(self.clock_calls, 1)

    def test_after_deadline_expiration_agrees_without_creating_out(self):
        self.record("IN")
        self.set_clock_edge("2026-10-24T09:06:00.000001+07:00")
        response = self.client.get("/api/attendance?day=2026-10-24")
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(payload["periods"][0]["status"], "expired")
        self.assertIsNone(payload["periods"][0]["out_at"])
        self.assertEqual([event["action"] for event in payload["events"]], ["IN"])
        self.assertEqual(payload["summary"]["credit"], 0)
        self.assertEqual(payload["summary"]["shifts"][0]["open_count"], 0)
        self.assertEqual(payload["summary"]["shifts"][0]["missing_out_count"], 1)
        self.assertEqual(self.clock_calls, 1)

    def test_next_dashboard_read_expires_all_employees_together(self):
        self.record("IN")
        self.record("IN", self.other)
        self.login("admin", "test-admin-123")
        self.set_clock_edge("2026-10-24T09:06:00+07:00")
        before = self.client.get("/api/dashboard?day=2026-10-24").json()
        self.assertEqual(before["totals"]["inside"], 2)
        self.set_clock_edge("2026-10-24T09:06:00.000001+07:00")
        after = self.client.get("/api/dashboard?day=2026-10-24").json()
        self.assertEqual(after["totals"]["inside"], 0)
        self.assertEqual(after["totals"]["missing"], 2)
        self.assertTrue(all(person["credit"] == 0 for person in after["employees"]))
        self.assertEqual(self.clock_calls, 1)


if __name__ == "__main__":
    unittest.main()
