from datetime import datetime
from pathlib import Path
import tempfile
import unittest

from fastapi.testclient import TestClient

from attendance_app.api import create_app


class N01AuditAPITests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="web_tracking_n01_audit_")
        self.addCleanup(self.temp.cleanup)
        self.app = create_app(Path(self.temp.name), clock=lambda: datetime.fromisoformat(
            "2026-10-22T09:00:00+07:00"))
        self.store = self.app.state.store
        self.admin = self.store.create_account("admin", "Quản trị thử", "audit-fixture-password", role="admin")
        self.dept = self.store.add_department("Phòng thử", self.admin["id"])
        self.employee = self.store.create_account("person", "Nhân viên thử", "audit-fixture-password",
                                                 department_id=self.dept["id"])
        self.client = TestClient(self.app)
        self.client.__enter__()
        self.addCleanup(self.client.__exit__, None, None, None)
        csrf = self.client.get("/api/session").json()["csrf_token"]
        response = self.client.post("/api/login", json={"username": "admin", "password": "audit-fixture-password"},
                                    headers={"X-CSRF-Token": csrf})
        self.assertEqual(response.status_code, 200)

    def test_readable_labels_preserve_raw_and_do_not_modify_storage(self):
        self.app.state.engine.record("n01-rejected", self.employee["id"], "IN")
        before = self.store.audit()
        engine_before = self.app.state.engine.audit()
        entries = self.client.get("/api/admin/audit").json()["entries"]
        self.assertEqual(self.store.audit(), before)
        self.assertEqual(self.app.state.engine.audit(), engine_before)
        rejected = next(e for e in entries if e["action"] == "attendance_rejected")
        self.assertEqual(rejected["action_label"], "Từ chối chấm công")
        self.assertEqual(rejected["actor_label"], "Kiosk chấm công")
        self.assertIn("Chưa thiết lập lịch làm việc", rejected["detail_text"])
        self.assertIn("Nhân viên thử", rejected["detail_text"])
        self.assertEqual(rejected["detail"], engine_before[0]["detail"])
        self.assertTrue(all(e["at"].endswith("+07:00") for e in entries))
        self.assertNotIn("password_hash", str(entries))
        self.assertNotIn("audit-fixture-password", str(entries))

    def test_inactive_employee_hidden_and_unrelated_admin_audit_still_resolves(self):
        with self.store.connect() as db:
            db.execute("UPDATE accounts SET active=0 WHERE id=?", (self.employee["id"],))
            db.execute("INSERT INTO account_audit(actor,action,detail) VALUES (?,?,?)",
                       (self.admin["id"], "account_deleted", self.employee["id"] + ": Tài khoản thử đã xong"))
        self.store.delete_department(self.dept["id"], self.admin["id"])
        entries = self.client.get("/api/admin/audit").json()["entries"]
        self.assertNotIn(self.employee["id"], str(entries))
        self.assertNotIn("Nhân viên thử", str(entries))
        self.assertNotIn("Tài khoản thử đã xong", str(entries))
        department = next(e for e in entries if e["action"] == "department_deleted")
        self.assertIn("Phòng thử", department["detail_text"])
        self.assertIn("đã ngừng hoạt động", department["detail_text"])
        self.assertIn("Quản trị thử", department["actor_label"])


if __name__ == "__main__":
    unittest.main()
