import copy
import json
import unittest

from attendance_app.audit_view import (
    ACTION_LABELS, REASON_LABELS, UNRESOLVED_DETAIL, present_audit_entry,
)


EMPLOYEE_ID = "82e603ee9f394441a56a386fb28cc218"
ADMIN_ID = "020fe6a1c1f946fa86c3f177297eb3ca"
DEPARTMENT_ID = "99e603ee9f394441a56a386fb28cc218"
MISSING_ID = "88e603ee9f394441a56a386fb28cc218"


class AuditViewTests(unittest.TestCase):
    def setUp(self):
        self.accounts = {
            EMPLOYEE_ID: {"id": EMPLOYEE_ID, "display_name": "Nguyễn An", "username": "nguyen.an",
                          "role": "employee", "active": False, "password_hash": "hidden-password"},
            ADMIN_ID: {"id": ADMIN_ID, "display_name": "Quản trị", "username": "admin",
                       "role": "admin", "active": True},
        }
        self.departments = {
            DEPARTMENT_ID: {"id": DEPARTMENT_ID, "name": "Kỹ thuật", "active": False},
        }

    def present(self, action, detail=None, actor=ADMIN_ID, **other):
        return present_audit_entry({"action": action, "actor": actor, "detail": detail, **other},
                                   self.accounts, self.departments)

    def test_legacy_account_uuid_resolves_employee_and_admin_names(self):
        for action, identifier, username in (
            ("account_created", EMPLOYEE_ID, "nguyen.an"),
            ("admin_recovered", ADMIN_ID, "admin"),
            ("gallery_revoke", EMPLOYEE_ID, "nguyen.an"),
        ):
            with self.subTest(action=action):
                view = self.present(action, identifier)
                self.assertIn(f"Tên đăng nhập: {username}", view["detail_text"])
                self.assertIn("Quản trị (Tên đăng nhập: admin)", view["actor_label"])
                self.assertNotIn(identifier, str(view))
                self.assertNotIn("hidden-password", str(view))

    def test_deleted_account_and_department_keep_resolvable_names(self):
        person = self.present("account_deleted", f"{EMPLOYEE_ID}: Nghỉ việc: chuyển nơi ở")
        self.assertIn("Nguyễn An", person["detail_text"])
        self.assertIn("đã ngừng hoạt động", person["detail_text"])
        self.assertIn("Lý do: Nghỉ việc: chuyển nơi ở", person["detail_text"])
        department = self.present("department_deleted", DEPARTMENT_ID)
        self.assertIn("Kỹ thuật · đã ngừng hoạt động", department["detail_text"])
        self.assertNotIn(DEPARTMENT_ID, str(department))

    def test_created_department_supports_legacy_name_and_structured_id_or_name(self):
        for detail in ("Kỹ thuật", {"name": "Kỹ thuật"}, {"department_id": DEPARTMENT_ID}):
            with self.subTest(detail=detail):
                self.assertIn("Kỹ thuật", self.present("department_created", detail)["detail_text"])

    def test_missing_deleted_identity_is_unresolved_without_guessing(self):
        view = self.present("account_deleted", f"{MISSING_ID}: Nghỉ việc", actor=MISSING_ID)
        self.assertIn("Tài khoản chưa xác định", view["detail_text"])
        self.assertEqual(view["actor_label"], "Người thực hiện chưa xác định")
        self.assertIn("Nghỉ việc", view["detail_text"])
        self.assertNotIn(MISSING_ID, str(view))
        self.assertIn("Phòng ban chưa xác định", self.present("department_deleted", MISSING_ID)["detail_text"])

    def test_structured_account_details_work_as_mapping_and_json(self):
        detail = {"account_id": EMPLOYEE_ID, "reason": "Theo yêu cầu", "password": "never-show-this"}
        mapping = self.present("account_deleted", detail)
        encoded = self.present("account_deleted", json.dumps(detail))
        self.assertEqual(mapping, encoded)
        self.assertIn("Nguyễn An", mapping["detail_text"])
        self.assertIn("Theo yêu cầu", mapping["detail_text"])
        self.assertNotIn("never-show-this", str(mapping))

    def test_detail_json_storage_field_supported(self):
        view = present_audit_entry({"action": "schedule_edit_rejected", "actor": "system",
                                   "detail_json": '{"day":"2026-10-20","reason":"schedule_frozen"}'},
                                  self.accounts, self.departments)
        self.assertIn("20/10/2026", view["detail_text"])
        self.assertIn("không thể sửa", view["detail_text"])

    def test_system_actors_are_named_explicitly(self):
        for actor, label in (
            ("system", "Hệ thống"), ("kiosk", "Kiosk chấm công"),
            ("self_registration", "Người dùng tự đăng ký"),
            ("local_console", "Công cụ quản trị cục bộ"),
            ("local_bootstrap", "Công cụ khởi tạo cục bộ"),
            ("local_import", "Công cụ nhập dữ liệu cục bộ"),
        ):
            with self.subTest(actor=actor):
                self.assertEqual(self.present("account_created", EMPLOYEE_ID, actor)["actor_label"], label)
        self.assertIn("chưa xác định tài khoản", self.present("schedule_set", {}, "admin")["actor_label"])

    def test_schedule_summarizes_day_shifts_version_and_holiday(self):
        detail = {"day": "2026-10-20", "holiday": False, "version": 2,
                  "shifts": [{"name": "Ca sáng", "work_start": "08:00:00", "work_end": "12:00:00"}]}
        view = self.present("schedule_set", detail)
        for expected in ("20/10/2026", "1 ca", "Ca sáng", "08:00:00–12:00:00", "phiên bản 2"):
            self.assertIn(expected, view["detail_text"])
        holiday = self.present("schedule_set", {"day": "2026-10-20", "holiday": True, "shifts": []})
        self.assertIn("ngày nghỉ", holiday["detail_text"])

    def test_all_known_reasons_have_readable_labels(self):
        for reason, label in REASON_LABELS.items():
            with self.subTest(reason=reason):
                view = self.present("attendance_rejected", {"employee_id": EMPLOYEE_ID, "action": "OUT", "reason": reason}, "kiosk")
                self.assertIn("Chấm công Check-OUT", view["detail_text"])
                self.assertIn(label, view["detail_text"])
                self.assertNotIn(reason, view["detail_text"])

    def test_attendance_period_and_finalization_fields(self):
        detail = {"employee_id": EMPLOYEE_ID, "day": "2026-10-20", "period_id": "opaque-period",
                  "reason": "day_boundary", "credit": 0.5, "seconds": 150}
        expired = self.present("period_expired", detail)
        self.assertIn("Đã sang ngày mới", expired["detail_text"])
        finalized = self.present("day_finalized", detail)
        self.assertIn("công: 0,5", finalized["detail_text"])
        self.assertIn("150 giây", finalized["detail_text"])
        closed = self.present("period_closed_uncounted", {**detail, "reason": "Nhân viên quên Ra"})
        self.assertIn("không tính công", closed["detail_text"])
        self.assertIn("Nhân viên quên Ra", closed["detail_text"])
        rejected = self.present("close_uncounted_rejected", {"reason": "period_not_open", "note": "Kiểm tra lại"})
        self.assertIn("không còn mở", rejected["detail_text"])
        self.assertIn("Kiểm tra lại", rejected["detail_text"])
        for view in (expired, finalized, closed, rejected):
            self.assertNotIn("opaque-period", str(view))

    def test_gallery_prepared_ack_import_and_pad_threshold(self):
        prepared = self.present("enrollment_prepared", "opaque-job-id", actor=EMPLOYEE_ID)
        self.assertIn("Nguyễn An", prepared["detail_text"])
        self.assertIn("chờ kiosk", prepared["detail_text"])
        self.assertNotIn("opaque-job-id", str(prepared))
        for detail in ("12", {"version": 12}):
            self.assertIn("phiên bản 12", self.present("gallery_ack", detail)["detail_text"])
        imported = self.present("gallery_legacy_import", '{"count":0,"version":3,"vector_json":"private-vector"}')
        self.assertIn("0 tài khoản", imported["detail_text"])
        self.assertIn("phiên bản 3", imported["detail_text"])
        self.assertNotIn("private-vector", str(imported))
        pad = self.present("pad_threshold_changed", {"old": 0.8, "new": 0.95, "effective": "next_session", "experimental": True})
        self.assertIn("0,8 → 0,95", pad["detail_text"])
        self.assertIn("phiên kiosk tiếp theo", pad["detail_text"])
        self.assertIn("thử nghiệm", pad["detail_text"])

    def test_every_known_action_has_a_specific_human_label(self):
        for action, label in ACTION_LABELS.items():
            with self.subTest(action=action):
                view = self.present(action, {"employee_id": EMPLOYEE_ID, "day": "2026-10-20", "reason": "holiday"})
                self.assertEqual(view["action_label"], label)
                self.assertNotIn(action, str(view))
        self.assertIn("Mã yêu cầu", self.present("event_id_conflict", {"employee_id": EMPLOYEE_ID})["detail_text"])

    def test_unknown_actions_and_reasons_never_echo_arbitrary_payload(self):
        secret = "arbitrary-secret-token"
        view = self.present(secret, {"password": secret, "token": secret, "detail": secret}, actor=secret)
        self.assertEqual(view["action_label"], "Thao tác chưa xác định")
        self.assertEqual(view["detail_text"], UNRESOLVED_DETAIL)
        self.assertNotIn(secret, str(view))
        reason = self.present("attendance_rejected", {"reason": secret, "action": secret, "employee_id": secret})
        self.assertIn("Lý do chưa xác định", reason["detail_text"])
        self.assertNotIn(secret, str(reason))
        malformed_legacy = self.present("account_deleted", f"password: {secret}")
        self.assertNotIn(secret, str(malformed_legacy))

    def test_malformed_entries_and_details_are_safe(self):
        for detail in (None, [], 99, True, '{"password":"secret"', '["secret"]', "{" * 2000,
                       {"employee_id": [], "reason": {}, "action": [], "day": [],
                        "old": float("nan"), "new": float("inf"), "credit": 10**1000, "seconds": False,
                        "shifts": [None, {"name": {}, "work_start": []}], "holiday": False}):
            for action in ACTION_LABELS:
                with self.subTest(detail=type(detail).__name__, action=action):
                    view = self.present(action, detail, actor=[])
                    self.assertEqual(set(view), {"action_label", "actor_label", "detail_text"})
                    self.assertTrue(all(isinstance(value, str) and value for value in view.values()))
                    self.assertNotIn("secret", str(view))
        for entry in (None, [], "not-an-entry", {"action": {}, "actor": {}}):
            self.assertEqual(present_audit_entry(entry, None, None)["detail_text"], UNRESOLVED_DETAIL)

    def test_text_is_bounded_and_remains_plain_text_for_ui_escaping(self):
        self.accounts[EMPLOYEE_ID]["display_name"] = '<script>alert("name")</script>'
        self.accounts[EMPLOYEE_ID]["username"] = "name<account>"
        view = self.present("account_deleted", f"{EMPLOYEE_ID}: " + "a" * 4000)
        self.assertIn('<script>alert("name")</script>', view["detail_text"])
        self.assertIn("Tên đăng nhập: name<account>", view["detail_text"])
        self.assertLess(len(view["detail_text"]), 700)

    def test_inputs_are_never_mutated_and_raw_fields_are_not_returned(self):
        entry = {"id": 5, "at": "2026-10-20T08:00:00Z", "action": "account_deleted", "actor": ADMIN_ID,
                 "detail": {"account_id": EMPLOYEE_ID, "reason": "Nghỉ việc", "nested": [1, {"x": 2}]}}
        before = copy.deepcopy((entry, self.accounts, self.departments))
        view = present_audit_entry(entry, self.accounts, self.departments)
        self.assertEqual((entry, self.accounts, self.departments), before)
        self.assertEqual(set(view), {"action_label", "actor_label", "detail_text"})
        view["detail_text"] = "changed"
        self.assertEqual((entry, self.accounts, self.departments), before)


if __name__ == "__main__":
    unittest.main()
