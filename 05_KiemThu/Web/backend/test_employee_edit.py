import json
from pathlib import Path
import tempfile
import unittest

from attendance_app.audit_view import present_audit_entry
from attendance_app.store import Store, password_matches


OLD_PASSWORD = "old-synthetic-password"
NEW_PASSWORD = "  new-synthetic-password  "


class EmployeeEditTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="employee_edit_test_")
        self.addCleanup(self.temp.cleanup)
        self.store = Store(Path(self.temp.name) / "test.sqlite3")
        self.department = self.store.add_department("IT", "fixture")
        self.other_department = self.store.add_department("Nhân sự", "fixture")
        self.admin = self.store.create_account("admin", "Admin fixture", OLD_PASSWORD, role="admin")
        self.person = self.store.create_account("ly", "Nguyễn Lý", OLD_PASSWORD,
                                                self.department["id"], legacy_gallery="NV004",
                                                email="ly@example.test", gender="Nam", birth_date="2000-01-02")
        with self.store.connect() as db:
            db.execute("UPDATE accounts SET enrollment_status='ready' WHERE id=?", (self.person["id"],))
        self.person = self.store.account(self.person["id"])

    def update(self, **overrides):
        params = {"account_id": self.person["id"], "actor": self.admin["id"],
                  "display_name": self.person["display_name"], "username": self.person["username"],
                  "email": self.person["email"], "gender": self.person["gender"],
                  "department_id": self.person["department_id"]}
        params.update(overrides)
        return self.store.update_employee(**params)

    def raw_account(self):
        with self.store.connect() as db:
            return dict(db.execute("SELECT * FROM accounts WHERE id=?", (self.person["id"],)).fetchone())

    def test_profile_edit_preserves_identity_gallery_enrollment_and_password(self):
        before = self.raw_account()
        result = self.update(display_name="  Tên mới  ", username="LY", email="  new@example.test  ",
                             gender="Nữ", department_id=self.other_department["id"])
        after = self.raw_account()
        for field in ("id", "role", "active", "legacy_gallery", "enrollment_status", "birth_date",
                      "created_at", "password_hash"):
            self.assertEqual(after[field], before[field], field)
        self.assertEqual(result["username"], "ly")
        self.assertEqual(result["email"], "new@example.test")
        self.assertEqual(result["display_name"], "Tên mới")
        self.assertEqual(result["department_name"], "Nhân sự")
        self.assertEqual(result["gender"], "Nữ")
        self.assertNotIn("password_hash", result)
        self.assertNotIn("password", result)
        self.assertEqual(self.store.authenticate("ly", OLD_PASSWORD)["id"], before["id"])

    def test_profile_only_change_does_not_revoke_sessions(self):
        token, _ = self.store.new_session(self.person["id"])
        self.update(display_name="Lý được sửa", email="", gender="", password="")
        self.assertIsNotNone(self.store.session(token))

    def test_username_change_revokes_only_target_sessions_and_keeps_same_id(self):
        target_token, _ = self.store.new_session(self.person["id"])
        admin_token, _ = self.store.new_session(self.admin["id"])
        self.update(username="New.User-01")
        self.assertIsNone(self.store.session(target_token))
        self.assertIsNotNone(self.store.session(admin_token))
        self.assertIsNone(self.store.authenticate("ly", OLD_PASSWORD))
        self.assertEqual(self.store.authenticate("new.user-01", OLD_PASSWORD)["id"], self.person["id"])

    def test_new_password_preserves_whitespace_and_revokes_target_sessions(self):
        token, _ = self.store.new_session(self.person["id"])
        result = self.update(password=NEW_PASSWORD)
        self.assertIsNone(self.store.session(token))
        self.assertIsNone(self.store.authenticate("ly", OLD_PASSWORD))
        self.assertIsNone(self.store.authenticate("ly", NEW_PASSWORD.strip()))
        self.assertEqual(self.store.authenticate("ly", NEW_PASSWORD)["id"], self.person["id"])
        self.assertTrue(password_matches(NEW_PASSWORD, self.raw_account()["password_hash"]))
        self.assertNotIn(NEW_PASSWORD, str(result))

    def test_active_username_collision_is_case_insensitive_and_atomic(self):
        self.store.create_account("other", "Other fixture", OLD_PASSWORD, self.department["id"])
        before = self.raw_account()
        audit_before = self.store.audit()
        token, _ = self.store.new_session(self.person["id"])
        with self.assertRaisesRegex(ValueError, "đã được sử dụng"):
            self.update(username="OTHER", display_name="Not saved", password=NEW_PASSWORD)
        self.assertEqual(self.raw_account(), before)
        self.assertEqual(self.store.audit(), audit_before)
        self.assertIsNotNone(self.store.session(token))

    def test_inactive_username_can_be_reused(self):
        other = self.store.create_account("other", "Other fixture", OLD_PASSWORD, self.department["id"])
        self.store.delete_account(other["id"], self.admin["id"], "Fixture")
        self.assertEqual(self.update(username="OTHER")["username"], "other")

    def test_admin_and_inactive_or_missing_targets_cannot_be_edited(self):
        for account_id in (self.admin["id"], "missing-id"):
            with self.subTest(account_id=account_id), self.assertRaisesRegex(ValueError, "nhân viên hoạt động"):
                self.update(account_id=account_id)
        self.store.delete_account(self.person["id"], self.admin["id"], "Fixture")
        with self.assertRaisesRegex(ValueError, "nhân viên hoạt động"):
            self.update()

    def test_department_must_be_active_and_exist(self):
        removed = self.store.add_department("Removed fixture", self.admin["id"])
        self.store.delete_department(removed["id"], self.admin["id"])
        for department_id in (None, "", "missing", removed["id"]):
            with self.subTest(department_id=department_id), self.assertRaisesRegex(ValueError, "phòng ban"):
                self.update(department_id=department_id)

    def test_bad_profile_inputs_are_rejected_without_changing_account(self):
        before = self.raw_account()
        cases = [
            {"display_name": value} for value in (None, "", " x ", "a" * 101)
        ] + [
            {"username": value} for value in (None, "x", "x" * 41, "two words", "a@b", "lý", "Kx", "user/01")
        ] + [
            {"email": value} for value in (None, "nv003", "a@b", "a@@b.test", "a b@example.test", "a" * 201)
        ] + [
            {"gender": value} for value in (None, "invalid", "Male")
        ] + [
            {"password": value} for value in (1, "a" * 9, "a" * 129)
        ]
        for case in cases:
            with self.subTest(field=list(case)[0]):
                with self.assertRaises(ValueError):
                    self.update(**case)
                self.assertEqual(self.raw_account(), before)

    def test_audit_has_safe_before_after_and_no_password_material(self):
        old_hash = self.raw_account()["password_hash"]
        self.update(display_name="Tên mới", username="ly-new", email="new@example.test", gender="Khác",
                    department_id=self.other_department["id"], password=NEW_PASSWORD)
        entry = self.store.audit()[0]
        self.assertEqual(entry["action"], "account_updated")
        self.assertEqual(entry["actor"], self.admin["id"])
        data = json.loads(entry["detail"])
        self.assertEqual(set(data), {"account_id", "before", "after", "password_changed"})
        self.assertTrue(data["password_changed"])
        self.assertEqual(data["before"]["username"], "ly")
        self.assertEqual(data["after"]["username"], "ly-new")
        self.assertEqual(data["before"]["department_name"], "IT")
        self.assertEqual(data["after"]["department_name"], "Nhân sự")
        for secret in (OLD_PASSWORD, NEW_PASSWORD, old_hash, self.raw_account()["password_hash"]):
            self.assertNotIn(secret, entry["detail"])
        self.assertNotIn("password_hash", entry["detail"])
        self.assertEqual(set(data["after"]), {"display_name", "username", "email", "gender", "department_id", "department_name"})
        view = present_audit_entry(entry, {self.person["id"]: self.store.account(self.person["id"]),
                                          self.admin["id"]: self.admin}, {})
        self.assertEqual(view["action_label"], "Sửa thông tin nhân viên")
        for text in ("ly → ly-new", "IT → Nhân sự", "Mật khẩu: đã thay đổi", "Tên mới"):
            self.assertIn(text, view["detail_text"])

    def test_audit_presenter_does_not_echo_unexpected_secret_fields(self):
        payload = {"account_id": self.person["id"], "password": NEW_PASSWORD,
                   "before": {"password_hash": "old-secret-hash"},
                   "after": {"password_hash": "new-secret-hash"}, "password_changed": True}
        view = present_audit_entry({"action": "account_updated", "actor": self.admin["id"], "detail": payload}, {}, {})
        for secret in (NEW_PASSWORD, "old-secret-hash", "new-secret-hash"):
            self.assertNotIn(secret, str(view))
        self.assertIn("Mật khẩu: đã thay đổi", view["detail_text"])

    def test_unchanged_password_is_reported_as_unchanged_and_never_logged(self):
        self.update(password="")
        data = json.loads(self.store.audit()[0]["detail"])
        self.assertFalse(data["password_changed"])
        self.assertNotIn(OLD_PASSWORD, str(data))


if __name__ == "__main__":
    unittest.main()
