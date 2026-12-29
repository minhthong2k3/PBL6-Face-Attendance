from contextlib import closing
from datetime import datetime
from pathlib import Path
import json
import sqlite3
import tempfile
import unittest

from fastapi.testclient import TestClient
from attendance_app.api import create_app
from attendance_app.attendance import AttendanceEngine

DAY = "2026-10-27"


def shift(hour, name=None):
    return dict(name=name or f"Buổi {hour}", in_open=f"{hour:02}:00:00",
                in_close=f"{hour:02}:05:00", work_start=f"{hour:02}:00:00",
                work_end=f"{hour:02}:05:00", out_open=f"{hour:02}:00:00",
                out_close=f"{hour:02}:05:00")


class ScheduleExtensions(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="schedule_extensions_")
        self.path = Path(self.temp.name) / "attendance.sqlite3"
        self.now = datetime.fromisoformat(f"{DAY}T06:00:00+07:00")
        self.engine = AttendanceEngine(self.path, lambda: self.now)

    def tearDown(self):
        self.engine.close()
        self.temp.cleanup()

    def at(self, value):
        self.now = datetime.fromisoformat(f"{DAY}T{value}+07:00")

    def record(self, hour, action, minute=0):
        self.at(f"{hour:02}:{minute:02}:00")
        result = self.engine.record(f"{hour}-{action}-{minute}", "employee", action)
        self.assertEqual(result["status"], "accepted", result)
        return result

    def save(self, shifts):
        result = self.engine.set_schedule(DAY, shifts)
        self.assertEqual(result["status"], "accepted", result)
        return result

    def test_four_shifts_and_three_and_half_credit_finalize_unchanged(self):
        self.save([shift(h) for h in (7, 8, 9, 10)])
        for h in (7, 8, 9, 10):
            self.record(h, "IN")
            self.record(h, "OUT", 3 if h == 10 else 5)
        summary = self.engine.summary("employee", DAY)
        self.assertEqual(summary["credit"], 3.5)
        self.now = datetime.fromisoformat("2026-10-28T00:00:00+07:00")
        saved = self.engine.summary("employee", DAY)
        self.assertTrue(saved["finalized"])
        self.assertEqual(saved["credit"], 3.5)
        self.assertEqual(self.save([])["shifts"], [])
        cleared = self.engine.summary("employee", DAY)
        self.assertTrue(cleared["finalized"])
        self.assertEqual(cleared["credit"], 0)
        self.assertEqual(cleared["shifts"], [])

    def test_append_while_open_keeps_original_out_and_event_versions(self):
        self.save([shift(7)])
        self.record(7, "IN")
        result = self.save([shift(7), shift(8), shift(9)])
        self.assertEqual(result["version"], 2)
        self.assertTrue(result["can_append_shifts"])
        self.assertEqual(result["locked_shift_names"], [])
        self.record(7, "OUT", 5)
        for h in (8, 9):
            self.record(h, "IN")
            self.record(h, "OUT", 5)
        self.assertEqual(self.engine.summary("employee", DAY)["credit"], 3)
        with closing(sqlite3.connect(self.path)) as db:
            versions = db.execute("SELECT schedule_version FROM attendance_events ORDER BY occurred_us").fetchall()
        self.assertEqual(versions, [(1,), (1,), (2,), (2,), (2,), (2,)])

    def test_append_after_completed_preserves_old_credit_and_audits(self):
        self.save([shift(7)])
        self.record(7, "IN"); self.record(7, "OUT", 5)
        result = self.save([shift(7), shift(8)])
        self.assertEqual(self.engine.summary("employee", DAY)["credit"], 1)
        self.assertEqual(self.save([shift(7), shift(8)])["version"], result["version"])
        with closing(sqlite3.connect(self.path)) as db:
            detail = db.execute("SELECT detail_json FROM attendance_audit WHERE action='schedule_set' ORDER BY rowid DESC LIMIT 1").fetchone()[0]
        self.assertEqual(json.loads(detail)["shifts"], result["shifts"])

    def test_remove_one_then_all_then_replace_cancels_removed_checkout(self):
        original = {**shift(7), "out_open": "07:04:00"}
        self.save([original, shift(8), shift(9)])
        self.record(7, "IN")
        self.assertEqual(self.save([shift(8)])["shifts"], [shift(8)])
        self.assertEqual(self.save([])["shifts"], [])
        self.assertEqual(self.engine.get_schedule(DAY)["shifts"], [])
        self.assertIsNone(self.engine.seconds_until_window("employee", "OUT", 300))
        self.assertEqual(self.engine.record("another-in", "other", "IN")["status"], "rejected")
        self.engine.set_schedule(DAY, [], holiday=True)
        self.at("07:05:00")
        self.assertEqual(self.engine.record("attempt-out", "employee", "OUT")["reason"], "no_open_period")
        self.assertEqual(self.engine.summary("employee", DAY)["credit"], 0)
        replacement = shift(8, "Renamed")
        self.assertEqual(self.save([replacement])["shifts"], [replacement])
        self.assertFalse(self.engine.get_schedule(DAY)["holiday"])
        self.record(8, "IN"); self.record(8, "OUT", 5)
        self.assertEqual(self.engine.summary("employee", DAY)["credit"], 1)

    def test_new_shift_can_start_in_the_past_or_at_current_time(self):
        self.save([shift(7)]); self.record(7, "IN"); self.record(7, "OUT", 5)
        self.at("08:00:00")
        for item in (shift(6), shift(8), {**shift(9), "in_open": "07:59:00"}):
            self.assertEqual(self.save([item])["shifts"], [item])
        self.assertEqual(self.engine.summary("employee", DAY)["credit"], 0)

    def test_non_adjacent_overlap_in_unsorted_list_is_rejected(self):
        for field, value in [("work_end", "09:01:00"), ("in_close", "09:01:00"), ("out_close", "09:01:00")]:
            first = {**shift(7), field: value}
            if field == "in_close": first["out_close"] = "09:02:00"
            with self.assertRaises(ValueError):
                self.engine.set_schedule(DAY, [first, shift(11), shift(9)])
        self.assertFalse(self.engine.get_schedule(DAY)["configured"])

    def test_stale_admin_cannot_erase_another_saved_schedule(self):
        old = self.save([shift(7)])["version"]
        new = self.save([shift(7), shift(8)])["version"]
        conflict = self.engine.set_schedule(DAY, [], expected_version=old)
        self.assertEqual(conflict["reason"], "schedule_conflict")
        self.assertEqual(self.engine.get_schedule(DAY)["shifts"], [shift(7), shift(8)])
        cleared = self.engine.set_schedule(DAY, [], expected_version=new)
        retry = self.engine.set_schedule(DAY, [], expected_version=new)
        self.assertEqual(retry["status"], "accepted")
        self.assertEqual(retry["version"], cleared["version"])

    def test_delete_and_readd_identical_shift_never_purges_new_attendance_on_retry(self):
        first = self.save([shift(7), shift(8)])
        self.record(7, "IN")
        replaced = self.engine.set_schedule(
            DAY, [shift(7), shift(8)], expected_version=first["version"],
            shift_origins=[None, shift(8)["name"]])
        self.assertEqual(replaced["status"], "accepted", replaced)
        self.assertGreater(replaced["version"], first["version"])
        self.assertEqual(self.engine.list_periods(), [])
        self.assertEqual(self.engine.list_events(), [])
        # A delayed kiosk retry still has the original id, while the new shift's
        # valid IN window is already open and has the very same name and times.
        self.assertEqual(self.engine.record("7-IN-0", "employee", "IN")["status"], "rejected")
        self.assertEqual(self.engine.list_events(), [])
        actual = self.engine.record("replacement-in", "employee", "IN")
        self.assertEqual(actual["status"], "accepted")
        self.engine.set_schedule(
            DAY, [shift(7), shift(8)], expected_version=first["version"],
            shift_origins=[None, shift(8)["name"]])
        self.assertEqual(self.engine.get_schedule(DAY)["version"], replaced["version"])
        self.assertEqual([e["event_id"] for e in self.engine.list_events()], ["replacement-in"])

    def test_rename_and_then_remove_uses_row_origin_not_the_reused_display_name(self):
        first = self.save([shift(7, "A"), shift(8, "B")])
        self.record(7, "IN"); self.record(7, "OUT", 5)
        self.record(8, "IN"); self.record(8, "OUT", 5)
        # Both original names still exist after this rename. Supply rows in
        # reverse time order so their origins cannot be paired after sorting.
        swapped = self.engine.set_schedule(
            DAY, [shift(8, "A"), shift(7, "B")], shift_origins=["B", "A"],
            expected_version=first["version"])
        self.assertEqual(swapped["status"], "accepted", swapped)
        self.assertEqual(len(self.engine.list_periods()), 2)
        self.assertEqual(self.engine.summary("employee", DAY)["credit"], 2)
        removed = self.engine.set_schedule(
            DAY, [shift(8, "A")], expected_version=swapped["version"], shift_origins=["A"])
        self.assertEqual(removed["status"], "accepted", removed)
        self.assertEqual([e["event_id"] for e in self.engine.list_events()], ["8-IN-0", "8-OUT-5"])
        self.assertEqual(self.engine.summary("employee", DAY)["credit"], 1)

    def test_missing_out_stays_zero_after_append_and_restart(self):
        self.save([shift(7)]); self.record(7, "IN")
        self.at("07:06:00"); self.save([shift(7), shift(8)])
        self.engine.close(); self.engine = AttendanceEngine(self.path, lambda: self.now)
        self.record(8, "IN"); self.record(8, "OUT", 5)
        summary = self.engine.summary("employee", DAY)
        self.assertEqual(summary["credit"], 1)
        self.assertEqual(summary["shifts"][0]["missing_out_count"], 1)

    def test_legacy_open_period_backfills_from_original_snapshot_and_survives_restart(self):
        original = shift(7)
        self.save([original])
        self.record(7, "IN")
        self.engine.close()
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("ALTER TABLE attendance_periods DROP COLUMN shift_json")
            db.execute(
                "INSERT INTO attendance_schedule_snapshots(day,holiday,shifts_json,version)"
                " VALUES (?,0,?,1)", (DAY, json.dumps([original])),
            )
            db.execute("UPDATE attendance_schedules SET shifts_json='[]',version=2 WHERE day=?", (DAY,))
        self.engine = AttendanceEngine(self.path, lambda: self.now)
        self.assertEqual(self.engine.get_schedule(DAY)["shifts"], [])
        self.record(7, "OUT", 5)
        self.assertEqual(self.engine.summary("employee", DAY)["credit"], 1)
        self.engine.close()
        self.engine = AttendanceEngine(self.path, lambda: self.now)
        self.assertEqual(self.engine.summary("employee", DAY)["seconds"], 300)

    def test_legacy_periods_follow_retained_shift_across_schedule_revisions(self):
        first, kept = shift(7), shift(8)
        self.save([first])
        self.record(7, "IN"); self.record(7, "OUT", 5)
        self.save([first, kept])
        self.record(8, "IN"); self.record(8, "OUT", 5)
        # On upgrade the historical day has schedule audit entries and periods
        # from two different revisions, but no row-origin table yet.
        self.engine.close()
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("DROP TABLE attendance_shift_versions")
        self.engine = AttendanceEngine(self.path, lambda: self.now)
        self.save([kept])
        self.assertEqual([e["event_id"] for e in self.engine.list_events()], ["8-IN-0", "8-OUT-5"])
        self.assertEqual(self.engine.summary("employee", DAY)["credit"], 1)

    def test_past_and_future_days_without_attendance_can_be_replaced(self):
        for day in ("2026-10-26", "2026-10-28"):
            self.assertEqual(self.engine.set_schedule(day, [shift(7)])["status"], "accepted")
            self.assertEqual(self.engine.set_schedule(day, [])["status"], "accepted")
            self.assertEqual(self.engine.get_schedule(day)["shifts"], [])
            self.assertFalse(self.engine.get_schedule(day)["day_closed"])


class ScheduleExtensionAPI(unittest.TestCase):
    def test_three_credits_sync_in_admin_employee_and_month(self):
        with tempfile.TemporaryDirectory(prefix="schedule_extension_api_") as folder:
            now = [datetime.fromisoformat(f"{DAY}T06:00:00+07:00")]
            app = create_app(Path(folder), clock=lambda: now[0])
            store, engine = app.state.store, app.state.engine
            store.create_account("admin", "QA Admin", "fixture-admin-123", role="admin")
            dept = store.add_department("QA", "fixture")
            employee = store.create_account("person", "QA Person", "fixture-person-123", department_id=dept["id"])
            with TestClient(app) as client:
                csrf = client.get("/api/session").json()["csrf_token"]
                def login(username, password):
                    nonlocal csrf
                    response = client.post("/api/login", json=dict(username=username, password=password), headers={"X-CSRF-Token": csrf})
                    self.assertEqual(response.status_code, 200)
                    csrf = response.json()["csrf_token"]
                def save(shifts, **options):
                    return client.put("/api/admin/schedule", json=dict(day=DAY, shifts=shifts, **options), headers={"X-CSRF-Token": csrf})
                login("admin", "fixture-admin-123")
                self.assertEqual(save([shift(7)]).status_code, 200)
                now[0] = datetime.fromisoformat(f"{DAY}T07:00:00+07:00")
                self.assertEqual(engine.record("7-in", employee["id"], "IN")["status"], "accepted")
                self.assertEqual(save([shift(7), shift(8), shift(9)]).status_code, 200)
                self.assertEqual(save([shift(7), shift(8)], expected_version=1).status_code, 409)
                for hour in (7, 8, 9):
                    if hour != 7:
                        now[0] = datetime.fromisoformat(f"{DAY}T{hour:02}:00:00+07:00")
                        engine.record(f"{hour}-in", employee["id"], "IN")
                    now[0] = datetime.fromisoformat(f"{DAY}T{hour:02}:05:00+07:00")
                    self.assertEqual(engine.record(f"{hour}-out", employee["id"], "OUT")["status"], "accepted")
                self.assertEqual(client.get(f"/api/dashboard?day={DAY}").json()["employees"][0]["credit"], 3)
                matrix = client.get("/api/admin/month-matrix?month=2026-10").json()
                self.assertEqual(matrix["rows"][0]["today_provisional"], 3)
                changed = save([shift(9)], expected_version=2)
                self.assertEqual(changed.status_code, 200, changed.text)
                calendar = client.get("/api/admin/schedule-month?month=2026-10").json()
                self.assertEqual(next(d for d in calendar["days"] if d["day"] == DAY)["shifts"], [shift(9)])
                login("person", "fixture-person-123")
                self.assertEqual(client.get(f"/api/schedule?day={DAY}").json()["shifts"], [shift(9)])
                self.assertEqual(client.get(f"/api/attendance?day={DAY}").json()["summary"]["credit"], 1)
                self.assertEqual(client.get(f"/api/dashboard?day={DAY}").json()["employees"][0]["credit"], 1)
                self.assertEqual(save([shift(7)]).status_code, 403)
                now[0] = datetime.fromisoformat("2026-10-28T00:00:00+07:00")
                self.assertEqual(client.get("/api/month?month=2026-10").json()["total_finalized"], 1)


if __name__ == "__main__":
    unittest.main()
