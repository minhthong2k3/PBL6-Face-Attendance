from datetime import datetime, timedelta
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from attendance_app.admin_reports import dashboard_details, month_matrix, schedule_month
from attendance_app.attendance import AttendanceEngine
from attendance_app.store import Store


DAY = "2026-10-20"


class Clock:
    def __init__(self):
        self.set("06:00:00")

    def set(self, value):
        self.value = datetime.fromisoformat(
            value if "T" in value else f"{DAY}T{value}+07:00")

    def __call__(self):
        return self.value


def shift(name="Sáng", start="07:00:00", end="07:05:00"):
    return {"name": name, "in_open": start, "in_close": end,
            "work_start": start, "work_end": end,
            "out_open": start, "out_close": end}


class AdminReportTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="admin_reports_")
        self.path = Path(self.temp.name) / "reports.sqlite3"
        self.clock = Clock()
        self.store = Store(self.path)
        self.engine = AttendanceEngine(self.path, self.clock)
        self.department = self.store.add_department("Phòng thử", "fixture")
        self.employee = self.store.create_account(
            "ly", "Lý kiểm thử", "fixture-password", self.department["id"],
            email="ly@example.test")
        self.other = self.store.create_account(
            "other", "Người chưa vào", "fixture-password", self.department["id"])
        self.admin = self.store.create_account(
            "administrator", "Quản trị", "fixture-password", role="admin")
        self.engine.set_schedule(DAY, [shift()])
        self.counter = 0

    def tearDown(self):
        self.engine.close()
        self.temp.cleanup()

    def record(self, at, action, person=None):
        self.clock.set(at)
        self.counter += 1
        result = self.engine.record(f"report-event-{self.counter}",
                                    (person or self.employee)["id"], action)
        self.assertEqual(result["status"], "accepted", result)
        return result

    def dashboard(self, day=DAY):
        return dashboard_details(self.store, self.engine, day, self.clock)

    def matrix(self, employee_id=None):
        return month_matrix(self.store, self.engine, "2026-10", self.clock(), employee_id)

    def row(self, matrix, person=None):
        return next(row for row in matrix["rows"]
                    if row["employee_id"] == (person or self.employee)["id"])

    def cell(self, row, day=DAY):
        return next(cell for cell in row["days"] if cell["day"] == day)

    def evidence(self, event, *, expired=False, payload=b"fixture-image"):
        # Only the report's metadata contract is needed; no camera/model is used.
        expiry = self.clock() + timedelta(days=-1 if expired else 1)
        with self.store.connect() as db:
            db.execute("CREATE TABLE IF NOT EXISTS kiosk_evidence"
                       " (event_id TEXT,employee_id TEXT,expires_at TEXT,jpeg BLOB)")
            db.execute("INSERT INTO kiosk_evidence VALUES (?,?,?,?)",
                       (event["event_id"], event["employee_id"], expiry.isoformat(), payload))

    def test_working_and_completed_pairs_have_independent_rows(self):
        first = self.record("07:00:00", "IN")
        self.record("07:01:00", "OUT")
        self.record("07:02:00", "IN")
        self.record("07:03:00", "OUT")
        opened = self.record("07:04:00", "IN")
        self.clock.set("07:04:30")
        report = self.dashboard()
        self.assertEqual(len(report["checked_out"]), 2)
        self.assertEqual(len(report["working"]), 1)
        self.assertEqual(report["checked_out"][0]["period_id"], first["period_id"])
        self.assertEqual(report["working"][0]["period_id"], opened["period_id"])
        self.assertEqual(report["working"][0]["elapsed_seconds"], 30)
        self.assertEqual(report["checked_out"][0]["elapsed_seconds"], 60)
        self.assertIsNone(report["working"][0]["out_at"])
        self.assertEqual([row["employee_id"] for row in report["not_checked_in"]],
                         [self.other["id"]])

    def test_only_currently_active_employees_on_dashboard(self):
        self.record("07:00:00", "IN")
        with self.store.connect() as db:
            db.execute("UPDATE accounts SET active=0 WHERE id=?", (self.employee["id"],))
        report = self.dashboard()
        self.assertEqual(report["working"], [])
        self.assertEqual(report["checked_out"], [])
        self.assertEqual(len(report["not_checked_in"]), 1)
        self.assertEqual(report["not_checked_in"][0]["employee_id"], self.other["id"])

    def test_expired_in_does_not_become_checked_out_or_not_checked_in(self):
        self.record("07:00:00", "IN")
        self.clock.set("07:06:00")
        report = self.dashboard()
        self.assertEqual(report["working"], [])
        self.assertEqual(report["checked_out"], [])
        self.assertEqual([row["employee_id"] for row in report["not_checked_in"]],
                         [self.other["id"]])
        self.assertEqual(self.engine.list_periods()[0]["status"], "expired")

    def test_admin_close_uncounted_is_not_a_checkout(self):
        result = self.record("07:00:00", "IN")
        self.engine.close_uncounted(result["period_id"], self.admin["id"], "Quên Ra")
        self.assertEqual(self.dashboard()["checked_out"], [])
        cell = self.cell(self.row(self.matrix()))
        self.assertEqual(cell["missing_count"], 1)
        self.assertEqual(cell["credit"], 0)
        self.assertEqual(self.engine.list_events()[0]["action"], "IN")
        self.assertEqual(len(self.engine.list_events()), 1)

    def test_evidence_uses_checkin_for_open_and_checkout_for_completed(self):
        entered = self.record("07:00:00", "IN")
        self.evidence(entered)
        working = self.dashboard()["working"][0]
        self.assertEqual(working["evidence_event_id"], entered["event_id"])
        self.assertEqual(working["evidence_url"], "/api/evidence/" + entered["event_id"])
        left = self.record("07:01:00", "OUT")
        completed = self.dashboard()["checked_out"][0]
        self.assertIsNone(completed["evidence_url"])
        self.evidence(left)
        self.assertEqual(self.dashboard()["checked_out"][0]["evidence_event_id"],
                         left["event_id"])

    def test_expired_or_purged_evidence_is_null_without_hiding_period(self):
        entered = self.record("07:00:00", "IN")
        self.evidence(entered, expired=True)
        self.assertIsNone(self.dashboard()["working"][0]["evidence_url"])
        with self.store.connect() as db:
            db.execute("UPDATE kiosk_evidence SET jpeg=NULL, expires_at='2099-01-01T00:00:00+00:00'")
        self.assertEqual(len(self.dashboard()["working"]), 1)
        self.assertIsNone(self.dashboard()["working"][0]["evidence_event_id"])

    def test_mismatched_evidence_employee_is_not_linked(self):
        entered = self.record("07:00:00", "IN")
        self.evidence(entered)
        with self.store.connect() as db:
            db.execute("UPDATE kiosk_evidence SET employee_id=?", (self.other["id"],))
        self.assertIsNone(self.dashboard()["working"][0]["evidence_url"])

    def test_rejected_in_does_not_remove_person_from_not_checked_in(self):
        self.assertEqual(self.engine.record("outside", self.employee["id"], "IN")["status"],
                         "rejected")
        self.assertEqual(len(self.dashboard()["not_checked_in"]), 2)

    def test_schedule_month_has_true_calendar_and_no_implicit_weekend(self):
        self.engine.set_schedule("2026-10-25", [shift()])  # Sunday is explicitly working.
        self.engine.set_schedule("2026-10-26", [], holiday=True)
        report = schedule_month(self.engine, "2026-10")
        self.assertEqual(len(report["days"]), 31)
        days = {item["day"]: item for item in report["days"]}
        self.assertFalse(days["2026-10-24"]["configured"])
        self.assertFalse(days["2026-10-25"]["holiday"])
        self.assertEqual(days["2026-10-25"]["shifts"][0]["work_start"], "07:00:00")
        self.assertTrue(days["2026-10-26"]["holiday"])
        self.assertEqual(len(schedule_month(self.engine, "2028-02")["days"]), 29)

    def test_matrix_preserves_engine_credit_and_separates_future_and_today(self):
        self.record("07:00:00", "IN")
        self.record("07:02:30", "OUT")
        self.engine.set_schedule("2026-10-21", [], holiday=True)
        matrix = self.matrix()
        row = self.row(matrix)
        cell = self.cell(row)
        self.assertEqual(len(row["days"]), 31)
        self.assertEqual(cell["credit"], self.engine.summary(self.employee["id"], DAY)["credit"])
        self.assertEqual(cell["credit"], 0.5)
        self.assertFalse(cell["finalized"])
        self.assertEqual(row["total_finalized"], 0)
        self.assertEqual(row["today_provisional"], 0.5)
        future = self.cell(row, "2026-10-21")
        self.assertTrue(future["future"])
        self.assertIsNone(future["credit"])
        self.assertTrue(future["holiday"])

    def test_finalized_history_hides_legacy_inactive_employee_and_admin(self):
        self.record("07:00:00", "IN")
        self.record("07:05:00", "OUT")
        with self.store.connect() as db:
            db.execute("UPDATE accounts SET active=0 WHERE id=?", (self.employee["id"],))
        self.clock.set("2026-10-21T00:00:00+07:00")
        matrix = self.matrix()
        self.assertEqual([row["employee_id"] for row in matrix["rows"]], [self.other["id"]])
        with self.assertRaises(ValueError):
            self.matrix(self.employee["id"])

    def test_lateness_counts_first_in_per_shift_not_every_return(self):
        self.engine.set_schedule(DAY, [shift(), shift("Chiều", "13:00:00", "13:05:00")])
        self.record("07:00:30", "IN")
        self.record("07:03:00", "OUT")
        self.record("07:04:00", "IN")
        self.record("07:05:00", "OUT")
        self.record("13:01:00", "IN")
        self.record("13:05:00", "OUT")
        matrix = self.matrix()
        row = self.row(matrix)
        cell = self.cell(row)
        self.assertEqual(cell["late_seconds"], 90)
        self.assertEqual(row["total_late_seconds"], 90)
        self.assertEqual(cell["credit"], 1)  # 0.5 + 0.5, no new lateness deduction.
        self.assertEqual(self.cell(self.row(matrix, self.other))["late_seconds"], 0)

    def test_reused_shift_name_in_new_schedule_preserves_lateness_and_credit(self):
        self.record("07:00:30", "IN")
        changed = shift(start="08:00:00", end="08:05:00")
        result = self.engine.set_schedule(DAY, [changed])
        self.assertEqual(result["status"], "accepted")
        self.assertEqual(self.record("07:03:00", "OUT")["status"], "accepted")
        cell = self.cell(self.row(self.matrix()))
        self.assertEqual(cell["late_seconds"], 30)
        self.assertEqual(cell["credit"], 0.5)
        self.assertEqual(self.record("08:01:00", "IN")["status"], "accepted")
        self.assertEqual(self.record("08:05:00", "OUT")["status"], "accepted")
        cell = self.cell(self.row(self.matrix()))
        self.assertEqual(cell["late_seconds"], 90)
        self.assertEqual(cell["credit"], 1)
        self.assertEqual(cell["seconds"], 390)
        self.engine.set_schedule(DAY, [], holiday=True)
        cell = self.cell(self.row(self.matrix()))
        self.assertEqual(cell["late_seconds"], 0)
        self.assertEqual(cell["credit"], 0)
        self.assertEqual(cell["seconds"], 0)
        calendar = next(item for item in schedule_month(self.engine, "2026-10")["days"] if item["day"] == DAY)
        self.assertEqual(calendar["shifts"], [])
        self.assertTrue(calendar["holiday"])

    def test_reports_do_not_expose_password_or_images_or_create_events(self):
        self.record("07:00:00", "IN")
        events_before = self.engine.list_events()
        encoded = json.dumps({"dashboard": self.dashboard(), "matrix": self.matrix()},
                             ensure_ascii=False)
        for secret in ("password", "scrypt", "fixture-password", "legacy_gallery", "jpeg"):
            self.assertNotIn(secret, encoded)
        self.assertEqual(events_before, self.engine.list_events())

    def test_invalid_dates_months_employee_and_naive_clock_rejected(self):
        for month in ("2026-1", "2026-00", "2026-13", "0000-01", "../x", None):
            with self.assertRaises(ValueError):
                schedule_month(self.engine, month)
        for day in ("2026-10-40", "20261020", "bad", None):
            with self.assertRaises(ValueError):
                self.dashboard(day)
        for employee in (self.admin["id"], "not-found", ""):
            with self.assertRaises(ValueError):
                self.matrix(employee)
        with self.assertRaises(ValueError):
            dashboard_details(self.store, self.engine, DAY, datetime(2026, 10, 20))

    def test_each_report_reconciles_once(self):
        for report in (lambda: self.dashboard(), lambda: self.matrix(),
                       lambda: schedule_month(self.engine, "2026-10")):
            with patch.object(self.engine, "_reconcile", wraps=self.engine._reconcile) as reconcile:
                report()
                self.assertEqual(reconcile.call_count, 1)

    def test_matrix_uses_one_clock_at_midnight(self):
        self.record("07:00:00", "IN")
        self.record("07:05:00", "OUT")
        before = datetime.fromisoformat("2026-10-20T23:59:59+07:00")
        after = datetime.fromisoformat("2026-10-21T00:00:00+07:00")
        with patch.object(self.engine, "clock", create=True):
            calls = []
            def boundary_clock():
                calls.append(1)
                return before if len(calls) == 1 else after
            report = month_matrix(self.store, self.engine, "2026-10", boundary_clock)
        self.assertEqual(len(calls), 1)
        cells = self.row(report)["days"]
        self.assertFalse(cells[19]["finalized"])
        self.assertEqual(cells[19]["credit"], 1)
        self.assertTrue(cells[20]["future"])
        self.assertIsNone(cells[20]["credit"])
        next_report = month_matrix(self.store, self.engine, "2026-10", after)
        self.assertTrue(self.row(next_report)["days"][19]["finalized"])
        self.assertFalse(self.row(next_report)["days"][20]["future"])

    def test_batch_matrix_matches_existing_summary(self):
        self.record("07:00:30", "IN")
        self.record("07:03:00", "OUT")
        self.clock.set("2026-10-21T01:00:00+07:00")
        result = self.matrix()
        for person in (self.employee, self.other):
            for cell in self.row(result, person)["days"]:
                if cell["future"]:
                    continue
                existing = self.engine.summary(person["id"], cell["day"])
                for field in ("credit", "seconds", "holiday", "finalized"):
                    self.assertEqual(cell[field], existing[field])


if __name__ == "__main__":
    unittest.main()
