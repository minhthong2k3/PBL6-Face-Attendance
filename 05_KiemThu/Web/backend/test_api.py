from datetime import datetime
import json
from pathlib import Path
import tempfile
import unittest

from fastapi.testclient import TestClient

from attendance_app.api import COOKIE, create_app
from attendance_app.cli import bootstrap


class PortalTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="web_tracking_test_")
        self.now = datetime.fromisoformat("2026-10-20T07:00:00+07:00")
        self.app = create_app(Path(self.temp.name), clock=lambda: self.now)
        self.store = self.app.state.store
        self.engine = self.app.state.engine
        self.dept = self.store.add_department("IT", "test")
        self.admin = self.store.create_account("admin", "Admin", "test-admin-123", role="admin")
        self.employee = self.store.create_account("person", "Nhân viên thử", "test-person-123",
                                                 department_id=self.dept["id"])
        self.other = self.store.create_account("other", "Nhân viên khác", "test-other-123",
                                              department_id=self.dept["id"])
        self.client = TestClient(self.app)
        self.client.__enter__()
        self.csrf = self.client.get("/api/session").json()["csrf_token"]

    def tearDown(self):
        self.client.__exit__(None, None, None)
        self.temp.cleanup()

    def send(self, method, path, data=None, **kwargs):
        return self.client.request(method, path, json=data,
                                   headers={"X-CSRF-Token": self.csrf, **kwargs.pop("headers", {})},
                                   **kwargs)

    def login(self, username="admin", password="test-admin-123"):
        response = self.send("POST", "/api/login", {"username": username, "password": password})
        self.assertEqual(response.status_code, 200, response.text)
        self.csrf = response.json()["csrf_token"]
        return response

    def configure(self):
        shift = dict(name="Buổi thử", in_open="06:59:00", in_close="07:05:00",
                     work_start="07:00:00", work_end="07:05:00",
                     out_open="07:00:00", out_close="07:06:00")
        return self.engine.set_schedule("2026-10-20", [shift])

    def test_public_pages_health_and_assets(self):
        for path in ("/", "/login", "/admin", "/employee", "/kiosk",
                     "/static/app.js", "/static/app.css"):
            self.assertEqual(self.client.get(path).status_code, 200, path)
        result = self.client.get("/api/health").json()
        self.assertFalse(result["camera_enabled"])
        self.assertEqual(self.client.get("/api/admin/employees").status_code, 401)
        self.assertEqual(self.client.get("/runtime/TAI_KHOAN_KHOI_TAO.txt").status_code, 404)

    def test_session_cookie_and_csrf(self):
        before = self.client.cookies.get(COOKIE)
        response = self.client.post("/api/login", json={"username": "admin", "password": "test-admin-123"})
        self.assertEqual(response.status_code, 403)
        result = self.login()
        self.assertNotEqual(before, self.client.cookies.get(COOKIE))
        cookie = result.headers["set-cookie"]
        self.assertIn("HttpOnly", cookie)
        self.assertIn("SameSite=strict", cookie)
        self.assertEqual(self.send("POST", "/api/logout", headers={"Origin": "https://evil.invalid"}).status_code, 403)

    def test_employee_cannot_read_other_or_write_admin(self):
        self.login("person", "test-person-123")
        for path in ("/api/admin/employees", "/api/admin/audit",
                     f"/api/attendance?employee_id={self.other['id']}",
                     f"/api/month?month=2026-10&employee_id={self.other['id']}"):
            self.assertEqual(self.client.get(path).status_code, 403, path)
        self.assertEqual(self.send("POST", "/api/admin/departments", {"name": "New"}).status_code, 403)
        self.assertEqual(self.send("DELETE", f"/api/admin/employees/{self.other['id']}",
                                   {"reason": "not allowed"}).status_code, 403)
        self.assertEqual(len(self.client.get("/api/dashboard").json()["employees"]), 1)

    def test_signup_immediate_no_role_injection(self):
        body = {"username": "new-user", "display_name": "Người mới", "password": "new-password-123",
                "department_id": self.dept["id"]}
        self.assertEqual(self.send("POST", "/api/register", {**body, "role": "admin"}).status_code, 422)
        response = self.send("POST", "/api/register", body)
        self.assertEqual(response.status_code, 200, response.text)
        self.csrf = response.json()["csrf_token"]
        user = response.json()["user"]
        self.assertEqual(user["role"], "employee")
        self.assertIsNone(user["legacy_gallery"])
        self.assertEqual(user["enrollment_status"], "not_integrated")
        self.assertNotIn("password_hash", user)
        self.assertEqual(self.send("POST", "/api/register", body).status_code, 400)

    def test_reviewed_deletion_clears_history_and_allows_fresh_signup(self):
        self.configure()
        self.engine.record("first-in", self.employee["id"], "IN")
        self.now = datetime.fromisoformat("2026-10-20T07:05:00+07:00")
        self.login("person", "test-person-123")
        old_cookie, _ = self.store.new_session(self.employee["id"])
        self.login()
        path = f"/api/admin/employees/{self.employee['id']}"
        previous = self.client.get(path + "/deletion-preview").json()
        self.assertEqual(previous["total_credits"], 0)
        self.engine.record("first-out", self.employee["id"], "OUT")
        response = self.send("DELETE", path, params={"review_token": previous["review_token"]})
        self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual(self.send("DELETE", path).status_code, 409)
        self.assertEqual(self.client.delete(path).status_code, 403)
        preview = self.client.get(path + "/deletion-preview").json()
        self.assertEqual(preview["employee"]["id"], self.employee["id"])
        self.assertEqual(preview["employee"]["username"], "person")
        self.assertEqual(preview["total_credits"], 1)
        self.assertEqual(preview["months"], [{"month": "2026-10", "credits": 1}])
        self.assertEqual(preview["provisional_credit"], 1)
        self.assertIsNotNone(self.store.session(old_cookie))
        response = self.send("DELETE", path, params={"review_token": preview["review_token"]})
        self.assertEqual(response.status_code, 200)
        self.assertIsNone(self.store.session(old_cookie))
        self.assertIsNone(self.store.authenticate("person", "test-person-123"))
        self.assertIsNone(self.store.account(self.employee["id"]))
        new = self.store.create_account("person", "Nhân viên thử", "different-password",
                                        department_id=self.dept["id"])
        self.assertNotEqual(new["id"], self.employee["id"])
        self.assertEqual(self.engine.list_events(new["id"]), [])
        self.assertIsNone(new["legacy_gallery"])
        self.assertEqual(self.engine.list_periods(self.employee["id"]), [])
        self.assertEqual(self.engine.list_events(self.employee["id"]), [])
        self.assertNotIn(self.employee["id"], self.client.get("/api/admin/audit").text)

    def test_department_in_use_cannot_be_deleted(self):
        self.login()
        self.assertEqual(self.send("DELETE", f"/api/admin/departments/{self.dept['id']}").status_code, 400)
        response = self.send("POST", "/api/admin/departments", {"name": "Sales"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.send("DELETE", f"/api/admin/departments/{response.json()['id']}").status_code, 200)

    def test_legacy_cleanup_keeps_paid_until_review_with_reused_login(self):
        self.configure()
        paid, zero = self.employee["id"], self.other["id"]
        self.engine.record("legacy-in", paid, "IN")
        self.now = datetime.fromisoformat("2026-10-20T07:05:00+07:00")
        self.engine.record("legacy-out", paid, "OUT")
        with self.store.connect() as db:
            db.execute("UPDATE accounts SET active=0 WHERE id IN (?,?)", (paid, zero))
        active = self.store.create_account("person", self.employee["display_name"], "synthetic-pass",
                                           department_id=self.dept["id"])
        diagnostics = Path(self.temp.name) / "diagnostics" / "fixture"
        diagnostics.mkdir(parents=True)
        session = diagnostics / "session.json"
        session.write_text(json.dumps({"results": {paid: 1, active["id"]: 2}, "clock": None}))
        self.client.__exit__(None, None, None)
        self.app = create_app(Path(self.temp.name), clock=lambda: self.now)
        self.client = TestClient(self.app)
        self.client.__enter__()
        self.csrf = self.client.get("/api/session").json()["csrf_token"]
        self.login()
        self.assertIsNone(self.store.account(zero))
        self.assertIsNotNone(self.store.account(paid))
        self.assertEqual(self.client.get("/api/admin/pending-deletions").json(), {"items":[{"id":paid}]})
        for path in ("/api/admin/employees", "/api/dashboard", "/api/admin/dashboard-details",
                     "/api/admin/month-matrix?month=2026-10", "/api/admin/audit",
                     "/api/attendance?day=2026-10-20"):
            response = self.client.get(path)
            self.assertEqual(response.status_code, 200, path)
            self.assertNotIn(paid, response.text, path)
            self.assertNotIn(zero, response.text, path)
        path = f"/api/admin/employees/{paid}"
        preview = self.client.get(path + "/deletion-preview").json()
        self.assertEqual(preview["total_credits"], 1)
        self.assertEqual(self.send("DELETE", path, params={"review_token":preview["review_token"]}).status_code, 200)
        self.assertEqual(json.loads(session.read_text()), {"results":{active["id"]:2}, "clock":None})
        self.assertIsNone(self.store.account(paid))
        self.assertTrue(self.store.account(active["id"])["active"])
        self.assertEqual(self.client.get("/api/admin/pending-deletions").json(), {"items":[]})

    def test_c2_api_does_not_allow_out_backfill(self):
        self.configure()
        opened = self.engine.record("test-in", self.employee["id"], "IN")
        self.login()
        path = f"/api/admin/periods/{opened['period_id']}/close"
        response = self.send("POST", path, {"reason": "Quên chấm Ra"})
        self.assertEqual(response.status_code, 200, response.text)
        period = self.engine.list_periods()[0]
        self.assertIsNone(period["out_at"])
        self.assertEqual(period["status"], "closed_uncounted")
        self.assertEqual(self.engine.summary(self.employee["id"], "2026-10-20")["credit"], 0)
        self.assertEqual(self.send("POST", path, {"reason": "Sửa", "out_at": "2026-10-20T07:05:00"}).status_code, 422)
        self.assertEqual(self.send("POST", path, {"reason": "Thử đóng lại"}).status_code, 409)
        self.assertEqual(self.send("POST", "/api/kiosk/events", {}).status_code, 404)

    def test_schedule_can_change_to_holiday_after_checkin_and_is_audited(self):
        self.login()
        self.configure()
        self.engine.record("open", self.employee["id"], "IN")
        response = self.send("PUT", "/api/admin/schedule",
                             {"day": "2026-10-20", "holiday": True, "shifts": []})
        self.assertEqual(response.status_code, 200, response.text)
        schedule = self.engine.get_schedule("2026-10-20")
        self.assertTrue(schedule["holiday"])
        self.assertEqual(schedule["shifts"], [])
        audit = self.client.get("/api/admin/audit").json()["entries"]
        self.assertTrue(all(e["at"] for e in audit))

    def test_month_excludes_today_until_day_ends(self):
        self.configure()
        self.engine.record("in", self.employee["id"], "IN")
        self.now = datetime.fromisoformat("2026-10-20T07:05:00+07:00")
        self.engine.record("out", self.employee["id"], "OUT")
        self.login("person", "test-person-123")
        result = self.client.get("/api/month?month=2026-10").json()
        self.assertEqual(result["total_finalized"], 0)
        self.assertEqual(result["days"][19]["credit"], 1)
        self.assertFalse(result["days"][19]["finalized"])
        self.now = datetime.fromisoformat("2026-10-21T00:00:00+07:00")
        result = self.client.get("/api/month?month=2026-10").json()
        self.assertEqual(result["total_finalized"], 1)

    def test_admin_recovery_console_revokes_sessions(self):
        self.login()
        token = self.client.cookies.get(COOKIE)
        self.store.recover_admin("admin", "new-admin-password")
        self.assertIsNone(self.store.session(token))
        self.assertIsNone(self.store.authenticate("admin", "test-admin-123"))
        self.assertIsNotNone(self.store.authenticate("admin", "new-admin-password"))

    def test_untrusted_host_no_open_redirect(self):
        self.assertEqual(self.client.get("/api/session", headers={"Host": "evil.invalid"}).status_code, 400)

    def test_audit_normalizes_sqlite_utc_and_engine_utc7(self):
        self.login()
        self.configure()
        with self.store.connect() as db:
            db.execute("UPDATE account_audit SET at='2026-10-20 01:00:00'")
        entries = self.client.get("/api/admin/audit").json()["entries"]
        self.assertTrue(entries[0]["at"].startswith("2026-10-20T08:00:00"))
        self.assertTrue(all(e["at"].endswith("+07:00") for e in entries))

    def test_bootstrap_is_idempotent_and_has_only_admin(self):
        from attendance_app.store import Store
        with tempfile.TemporaryDirectory(prefix="web_tracking_bootstrap_test_") as directory:
            runtime = Path(directory)
            bootstrap(runtime)
            store = Store(runtime / "attendance.sqlite3")
            initial = (runtime / "TAI_KHOAN_KHOI_TAO.txt").read_bytes()
            self.assertEqual(store.accounts(), [])
            with store.connect() as db:
                before = [tuple(row) for row in db.execute("SELECT username, role, active, password_hash FROM accounts")]
            self.assertEqual([row[:3] for row in before], [("admin", "admin", 1)])
            bootstrap(runtime)
            self.assertEqual((runtime / "TAI_KHOAN_KHOI_TAO.txt").read_bytes(), initial)
            self.assertEqual(store.accounts(), [])
            with store.connect() as db:
                after = [tuple(row) for row in db.execute("SELECT username, role, active, password_hash FROM accounts")]
            self.assertEqual(after, before)


if __name__ == "__main__":
    unittest.main()
