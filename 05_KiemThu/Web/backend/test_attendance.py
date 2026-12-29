from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import sqlite3
import tempfile
import threading
import unittest
from pathlib import Path

from attendance_app.attendance import AttendanceEngine, BUSINESS_TZ, merge_intervals


DAY = "2026-10-20"


class FakeClock:
    def __init__(self, value=f"{DAY}T06:59:00+07:00"):
        self.set(value)

    def set(self, value):
        self.value = datetime.fromisoformat(value) if isinstance(value, str) else value

    def __call__(self):
        return self.value


def shift(name="Morning", **values):
    return {
        "name": name, "in_open": "07:00:00", "in_close": "07:05:00",
        "work_start": "07:00:00", "work_end": "07:05:00",
        "out_open": "07:00:00", "out_close": "07:05:00", **values,
    }


class AttendanceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = Path(self.temp.name) / "attendance.sqlite3"
        self.clock = FakeClock()
        self.engine = AttendanceEngine(self.path, self.clock)
        self.engines = [self.engine]
        self.counter = 0

    def tearDown(self):
        for engine in self.engines:
            engine.close()
        self.temp.cleanup()

    def at(self, clock, action, employee="employee-1", event_id=None):
        self.clock.set(f"{DAY}T{clock}+07:00")
        self.counter += 1
        return self.engine.record(event_id or f"event-{self.counter}", employee, action)

    def configure(self, shifts=None, holiday=False):
        result = self.engine.set_schedule(DAY, shifts or [shift()], holiday)
        self.assertEqual(result["status"], "accepted")

    def summary(self):
        return self.engine.summary("employee-1", DAY)

    def reopen(self):
        engine = AttendanceEngine(self.path, self.clock)
        self.engines.append(engine)
        return engine

    def test_unconfigured_day_and_holiday_have_no_defaults(self):
        self.assertFalse(self.engine.get_schedule(DAY)["configured"])
        self.assertEqual(self.at("07:00:00", "IN")["reason"], "schedule_not_configured")
        self.configure(holiday=True)
        self.assertEqual(self.at("07:00:00", "IN")["reason"], "holiday")
        self.assertEqual(self.engine.list_events(), [])
        self.assertEqual(self.summary()["credit"], 0)

    def test_all_exact_credit_boundaries(self):
        self.configure()
        for index, (duration, expected) in enumerate([
            (149_000_000, 0), (149_999_999, 0), (150_000_000, 0.5),
            (299_000_000, 0.5), (299_999_999, 0.5), (300_000_000, 1),
        ]):
            employee = f"boundary-{index}"
            self.at("07:00:00", "IN", employee)
            self.clock.set(datetime.fromisoformat(f"{DAY}T07:00:00+07:00")
                           + timedelta(microseconds=duration))
            result = self.engine.record(f"out-{index}", employee, "OUT")
            self.assertEqual(result["status"], "accepted")
            summary = self.engine.summary(employee, DAY)
            self.assertEqual(summary["credit"], expected, duration)
            self.assertEqual(summary["duration_us"], duration)
            self.assertFalse(summary["finalized"])

    def test_many_pairs_do_not_fill_gaps(self):
        self.configure()
        self.at("07:00:00", "IN")
        self.at("07:02:00", "OUT")
        self.at("07:03:00", "IN")
        self.at("07:05:00", "OUT")
        self.assertEqual(self.summary()["seconds"], 240)
        self.assertEqual(self.summary()["credit"], 0.5)
        self.assertEqual(len(self.engine.list_events()), 4)
        self.assertEqual(len(self.engine.list_periods()), 2)

    def test_early_in_late_out_are_clipped(self):
        self.configure([shift(in_open="06:50:00", out_close="07:10:00")])
        self.at("06:50:00", "IN")
        self.at("07:10:00", "OUT")
        self.assertEqual(self.summary()["seconds"], 300)
        self.assertEqual(self.summary()["credit"], 1)

    def test_in_window_open_close_boundaries(self):
        self.configure()
        self.assertEqual(self.at("06:59:59.999999", "IN")["reason"], "outside_in_window")
        self.assertEqual(self.at("07:00:00", "IN", "at-open")["status"], "accepted")
        self.assertEqual(self.at("07:05:00", "IN", "at-close")["status"], "accepted")
        self.assertEqual(self.at("07:05:00.000001", "IN", "after-close")["reason"],
                         "outside_in_window")
        self.assertEqual(self.at("07:00:00.000001", "IN", "inside-open")["status"], "accepted")

    def test_out_window_open_close_boundaries(self):
        self.configure([shift(out_open="07:02:00")])
        self.at("07:00:00", "IN")
        self.assertEqual(self.at("07:01:59.999999", "OUT")["reason"], "outside_out_window")
        self.assertEqual(self.at("07:02:00", "OUT")["status"], "accepted")
        self.at("07:03:00", "IN")
        self.assertEqual(self.at("07:05:00", "OUT")["status"], "accepted")
        self.assertEqual(self.summary()["seconds"], 240)

    def test_one_open_and_out_without_in(self):
        self.configure()
        self.assertEqual(self.at("07:00:00", "OUT")["reason"], "no_open_period")
        first = self.at("07:00:00", "IN")
        duplicate = self.at("07:01:00", "IN")
        self.assertEqual(duplicate["reason"], "already_open")
        self.assertEqual(duplicate["period_id"], first["period_id"])
        self.assertEqual(len(self.engine.list_periods()), 1)
        self.assertEqual(len(self.engine.list_events()), 1)

    def test_no_out_created_when_pair_expires(self):
        self.configure()
        first = self.at("07:00:00", "IN")
        self.clock.set(f"{DAY}T07:05:00+07:00")
        self.assertEqual(self.engine.reconcile()["expired"], 0)
        self.clock.set(f"{DAY}T07:05:00.000001+07:00")
        self.assertEqual(self.engine.reconcile()["expired"], 1)
        self.assertEqual(self.engine.reconcile()["expired"], 0)
        period = self.engine.list_periods()[0]
        self.assertEqual(period["status"], "expired")
        self.assertIsNone(period["out_at"])
        self.assertEqual(period["expires_at"], f"{DAY}T07:05:00.000000+07:00")
        self.assertEqual(period["processed_at"], f"{DAY}T07:05:00.000001+07:00")
        self.assertEqual(self.summary()["seconds"], 0)
        self.assertEqual(self.at("07:05:01", "OUT")["reason"], "period_expired")
        self.assertEqual([e["action"] for e in self.engine.list_events()], ["IN"])
        self.assertEqual(self.engine.close_uncounted(first["period_id"], "admin", "note")["status"],
                         "rejected")

    def test_missing_pair_preserves_completed_three_minutes(self):
        self.configure()
        self.at("07:00:00", "IN")
        self.at("07:03:00", "OUT")
        self.at("07:04:00", "IN")
        self.clock.set(f"{DAY}T07:06:00+07:00")
        summary = self.summary()
        self.assertEqual(summary["seconds"], 180)
        self.assertEqual(summary["credit"], 0.5)
        self.assertEqual(summary["shifts"][0]["missing_out_count"], 1)
        self.assertEqual(summary["shifts"][0]["completed_count"], 1)

    def test_schedule_versions_and_open_period_removal_on_holiday(self):
        self.configure()
        original = self.engine.get_schedule(DAY)["version"]
        self.at("07:00:00", "IN")
        result = self.engine.set_schedule(DAY, [], holiday=True)
        self.assertEqual(result["status"], "accepted")
        self.assertGreater(result["version"], original)
        self.assertTrue(result["holiday"])
        self.assertFalse(result["frozen"])
        self.clock.set(f"{DAY}T07:06:00+07:00")
        self.assertEqual(self.engine.set_schedule(DAY, [shift(out_close="09:00:00")])["status"],
                         "accepted")
        self.assertEqual(self.engine.list_periods(), [])
        self.assertEqual(self.engine.list_events(), [])
        self.assertEqual(self.summary()["credit"], 0)

    def test_duplicate_ids_are_durable_and_payload_conflicts_denied(self):
        self.configure()
        first = self.at("07:00:00", "IN", event_id="same-id")
        self.clock.set(f"{DAY}T07:03:00+07:00")
        self.assertEqual(self.engine.record("same-id", "employee-1", "IN"), first)
        self.assertEqual(self.reopen().record("same-id", "employee-1", "IN"), first)
        self.assertEqual(self.engine.record("same-id", "employee-2", "IN")["reason"],
                         "event_id_conflict")
        self.assertEqual(self.engine.record("same-id", "employee-1", "OUT")["reason"],
                         "event_id_conflict")
        self.assertEqual(len(self.engine.list_events()), 1)
        self.assertEqual(len(self.engine.list_periods()), 1)

    def test_rejected_request_id_is_also_durable(self):
        self.configure()
        rejected = self.at("06:59:00", "IN", event_id="retry")
        self.clock.set(f"{DAY}T07:00:00+07:00")
        self.assertEqual(self.reopen().record("retry", "employee-1", "IN"), rejected)
        self.assertEqual(self.engine.list_events(), [])

    def test_out_commit_retry_after_deadline_returns_original_acceptance(self):
        self.configure()
        self.at("07:00:00", "IN")
        accepted = self.at("07:05:00", "OUT", event_id="out-at-close")
        self.clock.set(f"{DAY}T07:06:00+07:00")
        self.assertEqual(self.reopen().record("out-at-close", "employee-1", "OUT"), accepted)
        self.assertEqual(self.engine.list_periods()[0]["status"], "completed")
        self.assertEqual(self.summary()["credit"], 1)
        self.assertEqual(len(self.engine.list_events()), 2)

    def test_two_shifts_produce_one_and_half_credit(self):
        self.configure([shift(), shift(
            "Afternoon", in_open="13:00:00", in_close="13:05:00",
            work_start="13:00:00", work_end="13:05:00",
            out_open="13:00:00", out_close="13:05:00",
        )])
        self.at("07:00:00", "IN")
        self.at("07:05:00", "OUT")
        self.at("13:00:00", "IN")
        self.at("13:02:30", "OUT")
        self.assertEqual(self.summary()["credit"], 1.5)
        self.assertEqual(self.summary()["seconds"], 450)

    def test_restart_catches_up_and_finalizes_exactly_once(self):
        self.configure()
        self.at("07:00:00", "IN")
        self.at("07:03:00", "OUT")
        self.at("07:04:00", "IN")
        self.clock.set("2026-10-22T08:00:00+07:00")
        restarted = self.reopen()
        summary = restarted.summary("employee-1", DAY)
        self.assertTrue(summary["finalized"])
        self.assertEqual(summary["credit"], 0.5)
        self.assertEqual(summary["seconds"], 180)
        self.assertEqual(self.reopen().summary("employee-1", DAY), summary)
        self.assertEqual(restarted.reconcile()["finalized"], 0)
        audits = restarted.audit(1000)
        self.assertEqual(sum(a["action"] == "period_expired" for a in audits), 1)
        self.assertEqual(sum(a["action"] == "day_finalized" for a in audits), 1)

    def test_midnight_is_new_day_and_no_browser_timestamp(self):
        self.configure([shift(
            in_open="23:55:00", in_close="23:59:59", work_start="23:55:00",
            work_end="23:59:59", out_open="23:55:00", out_close="23:59:59",
        )])
        self.at("23:55:00", "IN")
        self.clock.set("2026-10-21T00:00:00+07:00")
        rejected = self.engine.record("new-day-out", "employee-1", "OUT")
        self.assertEqual(rejected["reason"], "no_open_period")
        self.assertTrue(self.summary()["finalized"])
        self.assertIsNone(self.engine.list_periods()[0]["out_at"])
        with self.assertRaises(TypeError):
            self.engine.record("fake", "employee-1", "OUT", occurred_at=f"{DAY}T23:59:59+07:00")

    def test_daily_finalization_waits_for_midnight(self):
        self.configure()
        self.at("07:00:00", "IN")
        self.at("07:05:00", "OUT")
        self.clock.set(f"{DAY}T23:59:59.999999+07:00")
        self.assertFalse(self.summary()["finalized"])
        self.clock.set("2026-10-21T00:00:00+07:00")
        self.assertTrue(self.summary()["finalized"])
        self.assertEqual(self.summary()["credit"], 1)

    def test_close_uncounted_releases_state_never_creates_out(self):
        self.configure()
        first = self.at("07:00:00", "IN")
        self.clock.set(f"{DAY}T07:01:00+07:00")
        result = self.engine.close_uncounted(first["period_id"], "admin-1", "Employee left")
        self.assertEqual(result["status"], "accepted")
        self.assertEqual(result["period"]["status"], "closed_uncounted")
        self.assertIsNone(result["period"]["out_at"])
        self.assertEqual(self.summary()["seconds"], 0)
        self.at("07:02:00", "IN")
        self.at("07:05:00", "OUT")
        self.assertEqual(self.summary()["credit"], 0.5)
        self.assertEqual(len(self.engine.list_events()), 3)
        self.assertEqual(self.engine.close_uncounted(first["period_id"], "admin-1", "Retry")["status"],
                         "rejected")

    def test_admin_cannot_close_completed_pair_or_restore_missing(self):
        self.configure()
        first = self.at("07:00:00", "IN")
        self.at("07:05:00", "OUT")
        result = self.engine.close_uncounted(first["period_id"], "admin", "Cannot modify")
        self.assertEqual(result["reason"], "period_not_open")
        self.assertEqual(self.summary()["credit"], 1)
        self.assertFalse(hasattr(self.engine, "restore"))
        self.assertEqual(self.at("07:05:00", "RESTORE")["reason"], "invalid_action")

    def test_timezone_conversion_is_business_local(self):
        self.configure()
        self.clock.set(f"{DAY}T00:00:00+00:00")
        result = self.engine.record("utc-in", "employee-1", "IN")
        self.assertEqual(result["occurred_at"], f"{DAY}T07:00:00.000000+07:00")
        self.clock.set(f"{DAY}T00:05:00+00:00")
        self.engine.record("utc-out", "employee-1", "OUT")
        self.assertEqual(self.summary()["credit"], 1)

    def test_naive_clock_and_backward_clock_rejected(self):
        self.configure()
        self.at("07:02:00", "IN")
        self.assertEqual(self.at("07:01:00", "OUT")["reason"], "clock_regression")
        self.clock.set(datetime(2026, 10, 20, 7, 3))
        with self.assertRaises(ValueError):
            self.engine.record("naive", "employee-1", "OUT")
        self.clock.set(f"{DAY}T07:03:00+07:00")
        self.assertEqual(self.engine.record("after-naive", "employee-1", "OUT")["status"], "accepted")

    def test_schedule_validation(self):
        invalid = [
            [shift(work_end="07:00:00")],
            [shift(work_start="07:06:00")],
            [shift(in_close="06:59:00")],
            [shift(out_open="07:06:00")],
            [shift(out_close="24:00:00")],
            [shift(in_open="7:00")],
            [shift(in_open="07:00:00.1")],
            [shift(), shift()],
            [shift(), shift("B"), shift("C")],
            [shift(), shift("B", in_open="07:04:00")],
            [shift(), shift(
                "B", in_open="07:05:00", in_close="07:10:00",
                work_start="07:05:00", work_end="07:10:00",
                out_open="07:06:00", out_close="07:10:00",
            )],
            [shift(), shift(
                "B", in_open="07:06:00", in_close="07:10:00",
                work_start="07:06:00", work_end="07:10:00",
                out_open="07:05:00", out_close="07:10:00",
            )],
        ]
        for value in invalid:
            with self.subTest(value=value), self.assertRaises(ValueError):
                self.engine.set_schedule(DAY, value)
        for bad in ("2026-2-20", "2026-02-30", "20261020", None):
            with self.subTest(day=bad), self.assertRaises(ValueError):
                self.engine.get_schedule(bad)

    def test_filtering_uses_employee_id_not_name(self):
        self.configure()
        self.at("07:00:00", "IN", "old-internal-id")
        self.at("07:05:00", "OUT", "old-internal-id")
        self.assertEqual(self.engine.summary("new-internal-id", DAY)["credit"], 0)
        self.assertEqual(self.engine.list_events("new-internal-id"), [])
        self.assertEqual(len(self.engine.list_periods("old-internal-id", DAY)), 1)

    def test_atomic_out_and_expiry_across_two_connections(self):
        self.configure()
        self.at("07:00:00", "IN")
        other_clock = FakeClock(f"{DAY}T07:05:00+07:00")
        other = AttendanceEngine(self.path, other_clock)
        self.engines.append(other)
        self.clock.set(f"{DAY}T07:05:00.000001+07:00")
        barrier = threading.Barrier(2)

        def expire():
            barrier.wait()
            return self.engine.reconcile()

        def checkout():
            barrier.wait()
            return other.record("race-out", "employee-1", "OUT")

        with ThreadPoolExecutor(max_workers=2) as pool:
            a, b = pool.submit(expire), pool.submit(checkout)
            a.result(timeout=10)
            result = b.result(timeout=10)
        period = self.engine.list_periods()[0]
        self.assertIn(period["status"], ("completed", "expired"))
        self.assertEqual(period["status"] == "completed", result["status"] == "accepted")
        outs = [e for e in self.engine.list_events() if e["action"] == "OUT"]
        self.assertEqual(len(outs), int(period["status"] == "completed"))
        if period["status"] == "expired":
            self.assertIsNone(period["out_at"])

    def test_concurrent_duplicate_request_is_one_event(self):
        self.configure()
        self.clock.set(f"{DAY}T07:00:00+07:00")
        other = self.reopen()
        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [
                pool.submit(engine.record, "concurrent-id", "employee-1", "IN")
                for engine in (self.engine, other)
            ]
            results = [future.result(timeout=10) for future in futures]
        self.assertEqual(results[0], results[1])
        self.assertEqual(len(self.engine.list_events()), 1)
        self.assertEqual(len(self.engine.list_periods()), 1)

    def test_database_constraints_prevent_fake_missing_out(self):
        self.configure()
        first = self.at("07:00:00", "IN")
        db = sqlite3.connect(self.path)
        try:
            with self.assertRaises(sqlite3.IntegrityError):
                db.execute("UPDATE attendance_periods SET out_us=1 WHERE period_id=?",
                           (first["period_id"],))
        finally:
            db.close()

    def test_merge_intervals_does_not_double_count_overlap(self):
        self.assertEqual(merge_intervals([(0, 10), (5, 20), (20, 30), (40, 50), (60, 60)]),
                         [(0, 30), (40, 50)])


if __name__ == "__main__":
    unittest.main()
