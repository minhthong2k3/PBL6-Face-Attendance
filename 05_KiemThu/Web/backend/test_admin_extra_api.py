from datetime import datetime
from pathlib import Path
import tempfile
import unittest

from fastapi.testclient import TestClient
from attendance_app.api import create_app


class AdminExtraAPITests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="admin_extra_api_")
        self.now = datetime.fromisoformat("2026-10-23T10:00:00+07:00")
        self.app = create_app(Path(self.temp.name), clock=lambda: self.now)
        self.store = self.app.state.store
        self.dept = self.store.add_department("IT", "fixture")
        self.admin = self.store.create_account("admin", "QA Admin", "fixture-admin-123", role="admin")
        self.person = self.store.create_account("ly", "QA Lý", "fixture-person-123",
                                              self.dept["id"], email="ly@example.test")
        self.client = TestClient(self.app)
        self.client.__enter__()
        self.csrf = self.client.get("/api/session").json()["csrf_token"]
        self.path = "/api/admin/employees/" + self.person["id"]

    def tearDown(self):
        self.client.__exit__(None, None, None)
        self.temp.cleanup()

    def send(self, method, path, body):
        return self.client.request(method, path, json=body, headers={"X-CSRF-Token": self.csrf})

    def login(self, admin=True):
        data = {"username": "admin" if admin else "ly",
                "password": "fixture-admin-123" if admin else "fixture-person-123"}
        response = self.send("POST", "/api/login", data)
        self.assertEqual(response.status_code, 200, response.text)
        self.csrf = response.json()["csrf_token"]

    def body(self, **extra):
        return {"display_name": "QA Lý sửa", "username": "ly", "email": "ly-new@example.test",
                "gender": "Nam", "department_id": self.dept["id"], "password": None, **extra}

    def reports(self):
        return ["/api/admin/dashboard-details?day=2026-10-23",
                "/api/admin/schedule-month?month=2026-10",
                "/api/admin/month-matrix?month=2026-10"]

    def test_new_endpoints_require_admin(self):
        for path in self.reports():
            self.assertEqual(self.client.get(path).status_code, 401)
        self.assertEqual(self.send("PATCH", self.path, self.body()).status_code, 401)
        self.login(admin=False)
        for path in self.reports():
            self.assertEqual(self.client.get(path).status_code, 403)
        self.assertEqual(self.send("PATCH", self.path, self.body()).status_code, 403)
        self.assertEqual(self.store.account(self.person["id"])["display_name"], "QA Lý")

    def test_edit_csrf_origin_and_role_injection(self):
        self.login()
        self.assertEqual(self.client.patch(self.path, json=self.body()).status_code, 403)
        result = self.client.patch(self.path, json=self.body(), headers={
            "X-CSRF-Token": self.csrf, "Origin": "https://evil.invalid"})
        self.assertEqual(result.status_code, 403)
        self.assertEqual(self.send("PATCH", self.path, self.body(role="admin")).status_code, 422)
        self.assertEqual(self.store.account(self.person["id"])["role"], "employee")

    def test_update_keeps_identity_and_blank_password(self):
        self.login()
        result = self.send("PATCH", self.path, self.body(password=""))
        self.assertEqual(result.status_code, 200, result.text)
        person = result.json()["employee"]
        self.assertEqual(person["id"], self.person["id"])
        self.assertEqual(person["created_at"], self.person["created_at"])
        self.assertEqual(person["email"], "ly-new@example.test")
        self.assertNotIn("password_hash", person)
        self.assertIsNotNone(self.store.authenticate("ly", "fixture-person-123"))
        audit = self.client.get("/api/admin/audit").json()["entries"]
        updated = next(e for e in audit if e["action"] == "account_updated")
        self.assertIn("email", updated["detail"].lower())
        self.assertNotIn("fixture-person-123", str(audit))

    def test_new_password_errors_do_not_echo_secrets(self):
        self.login()
        for secret, code in [("x" * 129, 422), ("short", 400)]:
            result = self.send("PATCH", self.path, self.body(password=secret))
            self.assertEqual(result.status_code, code)
            self.assertNotIn(secret, result.text)
        secret = "new-password-123"
        result = self.send("PATCH", self.path, self.body(password=secret))
        self.assertEqual(result.status_code, 200)
        self.assertNotIn(secret, result.text)
        self.assertNotIn(secret, self.client.get("/api/admin/audit").text)
        self.assertIsNotNone(self.store.authenticate("ly", secret))
        self.assertIsNone(self.store.authenticate("ly", "fixture-person-123"))

    def test_reports_contract_and_validation(self):
        self.login()
        dashboard = self.client.get(self.reports()[0])
        self.assertEqual(dashboard.status_code, 200, dashboard.text)
        self.assertEqual(dashboard.headers["Cache-Control"], "no-store")
        self.assertEqual(dashboard.json()["not_checked_in"][0]["email"], "ly@example.test")
        self.assertNotIn("password_hash", dashboard.text)
        calendar = self.client.get(self.reports()[1]).json()
        self.assertEqual(len(calendar["days"]), 31)
        matrix = self.client.get(self.reports()[2]).json()
        self.assertEqual(len(matrix["rows"]), 1)
        self.assertEqual(len(matrix["rows"][0]["days"]), 31)
        self.assertIsNone(matrix["rows"][0]["days"][-1]["credit"])
        for path in ("/api/admin/schedule-month?month=2026-99",
                     "/api/admin/month-matrix?month=2026-1",
                     "/api/admin/dashboard-details?day=bad"):
            self.assertEqual(self.client.get(path).status_code, 400, path)
        self.assertEqual(self.client.get(self.reports()[2] + "&employee_id=missing").status_code, 404)
        self.assertEqual(self.client.get(self.reports()[2] + "&employee_id=" + self.admin["id"]).status_code, 404)

    def test_static_additions_keep_original_modules(self):
        page = self.client.get("/admin").text
        for asset in ("app.css", "app.js", "enrollment.js", "kiosk.js", "admin_extra.js", "admin_extra.css"):
            self.assertIn(asset, page)
            self.assertEqual(self.client.get("/static/" + asset).status_code, 200)


if __name__ == "__main__":
    unittest.main()
