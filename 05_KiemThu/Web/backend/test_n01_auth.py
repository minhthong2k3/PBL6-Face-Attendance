from contextlib import redirect_stdout
from datetime import datetime
from io import StringIO
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from attendance_app.api import COOKIE, create_app
from attendance_app.cli import bootstrap


FIXTURE_PASSWORD = "n01-synthetic-password-123"
FULL_EMAIL = "employee.long.address.for.regression+n01@department.attendance.example.test"


class NoInferenceModels:
    def extract(self, data):
        raise AssertionError("Authentication tests must not extract face data")

    def pipeline(self, snapshot, threshold):
        raise AssertionError("Authentication tests must not load a model pipeline")


class N01AuthTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="web_tracking_n01_auth_")
        self.addCleanup(self.temp.cleanup)
        runtime = Path(self.temp.name)
        # Set up legacy employees with synthetic credentials in an isolated DB.
        with patch("attendance_app.cli.secrets.token_urlsafe", return_value=FIXTURE_PASSWORD):
            with redirect_stdout(StringIO()):
                bootstrap(runtime)
        self.app = create_app(
            runtime,
            clock=lambda: datetime.fromisoformat("2026-10-22T09:00:00+07:00"),
            model_bundle=NoInferenceModels(),
        )
        self.store = self.app.state.store
        self.department = self.store.departments()[0]
        for name, label in (("lynguyen", "NV004"), ("thong", "NV001")):
            self.store.create_account(name, name.title(), FIXTURE_PASSWORD,
                                      department_id=self.department["id"], legacy_gallery=label)
        self.seeded_ly = next(person for person in self.store.accounts() if person["username"] == "lynguyen")
        self.other = next(person for person in self.store.accounts() if person["username"] == "thong")
        self.client = TestClient(self.app)
        self.client.__enter__()
        self.addCleanup(self.client.__exit__, None, None, None)
        self.csrf = self.client.get("/api/session").json()["csrf_token"]

    def send(self, path, body):
        return self.client.post(path, json=body, headers={"X-CSRF-Token": self.csrf})

    def login(self, username):
        response = self.send("/api/login", {"username": username, "password": FIXTURE_PASSWORD})
        self.assertEqual(response.status_code, 200, response.text)
        self.csrf = response.json()["csrf_token"]
        return response

    def test_bootstrapped_ly_can_login_without_changing_accounts_or_passwords(self):
        with self.store.connect() as db:
            before = [tuple(row) for row in db.execute("SELECT * FROM accounts ORDER BY id")]
        previous_cookie = self.client.cookies.get(COOKIE)

        response = self.login("lynguyen")

        self.assertEqual(response.json()["user"]["id"], self.seeded_ly["id"])
        self.assertEqual(response.json()["user"]["legacy_gallery"], "NV004")
        self.assertNotIn("password_hash", response.json()["user"])
        self.assertNotEqual(self.client.cookies.get(COOKIE), previous_cookie)
        self.assertEqual(self.client.get("/api/session").json()["user"]["id"], self.seeded_ly["id"])
        with self.store.connect() as db:
            after = [tuple(row) for row in db.execute("SELECT * FROM accounts ORDER BY id")]
        self.assertEqual(after, before)

    def test_bootstrapped_ly_wrong_password_is_denied(self):
        response = self.send("/api/login", {"username": "lynguyen", "password": "incorrect-fixture-password"})

        self.assertEqual(response.status_code, 401, response.text)
        self.assertIsNone(self.client.get("/api/session").json()["user"])
        self.assertEqual(self.client.get("/api/dashboard").status_code, 401)

    def test_login_still_rejects_invalid_usernames(self):
        for username in ("l", "l y", "ly/", "x" * 41):
            with self.subTest(username=username):
                response = self.send("/api/login", {"username": username, "password": FIXTURE_PASSWORD})
                self.assertEqual(response.status_code, 422, response.text)

    def test_signup_keeps_three_character_minimum(self):
        body = {
            "username": "ab",
            "display_name": "Synthetic employee",
            "password": FIXTURE_PASSWORD,
            "department_id": self.department["id"],
        }
        response = self.send("/api/register", body)
        self.assertEqual(response.status_code, 422, response.text)
        self.assertIsNone(self.store.authenticate("ab", FIXTURE_PASSWORD))
        self.assertIsNone(self.client.get("/api/session").json()["user"])

        response = self.send("/api/register", {**body, "username": "abc"})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["user"]["username"], "abc")
        self.assertEqual(response.json()["user"]["role"], "employee")

    def test_full_email_is_persisted_and_visible_to_own_account_and_admin(self):
        response = self.send("/api/register", {
            "username": "email-fixture",
            "display_name": "Synthetic email employee",
            "password": FIXTURE_PASSWORD,
            "department_id": self.department["id"],
            "email": FULL_EMAIL,
        })
        self.assertEqual(response.status_code, 200, response.text)
        self.csrf = response.json()["csrf_token"]
        account_id = response.json()["user"]["id"]
        self.assertEqual(response.json()["user"]["email"], FULL_EMAIL)
        with self.store.connect() as db:
            self.assertEqual(db.execute("SELECT email FROM accounts WHERE id=?", (account_id,)).fetchone()[0], FULL_EMAIL)
        self.assertEqual(self.client.get("/api/session").json()["user"]["email"], FULL_EMAIL)
        own_people = self.client.get("/api/dashboard").json()["employees"]
        self.assertEqual([person["id"] for person in own_people], [account_id])
        self.assertEqual(own_people[0]["email"], FULL_EMAIL)

        self.login("admin")
        for path in ("/api/admin/employees", "/api/dashboard"):
            with self.subTest(path=path):
                response = self.client.get(path)
                self.assertEqual(response.status_code, 200, response.text)
                person = next(person for person in response.json()["employees"] if person["id"] == account_id)
                self.assertEqual(person["email"], FULL_EMAIL)
                self.assertNotIn("password_hash", person)

        self.login("lynguyen")
        self.assertNotIn(FULL_EMAIL, self.client.get("/api/dashboard").text)
        self.assertEqual(self.client.get("/api/admin/employees").status_code, 403)

    def test_ly_cannot_access_another_employees_records(self):
        self.login("lynguyen")
        for path in (
            "/api/admin/employees",
            "/api/admin/audit",
            f"/api/attendance?employee_id={self.other['id']}",
            f"/api/month?month=2026-10&employee_id={self.other['id']}",
        ):
            with self.subTest(path=path):
                self.assertEqual(self.client.get(path).status_code, 403)
        dashboard = self.client.get("/api/dashboard").json()["employees"]
        self.assertEqual([person["id"] for person in dashboard], [self.seeded_ly["id"]])
        self.assertEqual(self.client.get("/api/attendance").status_code, 200)


if __name__ == "__main__":
    unittest.main()
