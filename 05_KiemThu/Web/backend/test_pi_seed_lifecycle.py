"""Seeded Pi employees have the ordinary account/enrollment lifecycle.

Only temporary SQLite databases, synthetic orthogonal 512-vectors and mock
image decoding are used. These are authorization/lifecycle regressions, not
face-recognition, anti-spoofing, camera or Pi performance acceptance tests.
"""
from contextlib import redirect_stdout
from datetime import datetime
import base64
import io
from pathlib import Path
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from attendance_app.api import create_app
from attendance_app.attendance import AttendanceEngine
from attendance_app.cli import bootstrap, prepare_models
from attendance_app.enrollment import EnrollmentService
from attendance_app.kiosk import KioskRecorder
from attendance_app.models import DynamicGallery, RECOGNITION_THRESHOLD
from attendance_app.store import Store
from attendance_app.vendor.attendance_tracking.evidence import Observation
from attendance_app.vendor.attendance_tracking.session import FrameBatch


SEEDS = (("thong", "NV001"), ("lao", "NV002"),
         ("phong", "NV003"), ("lynguyen", "NV004"))
PASSWORD = "synthetic-test-only-123"


def vector(axis):
    result = [0.0] * 512
    result[axis] = 1.0
    return result


class SyntheticModels:
    def __init__(self, root=None):
        pass

    @staticmethod
    def extract(data):
        return vector(int(data.split(b":")[0]))

    @staticmethod
    def legacy_gallery():
        return {"identities": {label: vector(axis) for axis, (_, label) in enumerate(SEEDS)}}

    @staticmethod
    def pipeline(snapshot, threshold):
        return SimpleNamespace(gallery=DynamicGallery(snapshot))

    @staticmethod
    def smoke():
        return {"synthetic_compatibility_fixture": True}


def seed(runtime):
    # Test credentials are never read from or written to the user's runtime.
    with patch("attendance_app.cli.secrets.token_urlsafe", return_value=PASSWORD), redirect_stdout(io.StringIO()):
        fresh = not (runtime / "attendance.sqlite3").exists()
        bootstrap(runtime)
    # Production bootstrap creates just the admin. Seed legacy mappings only for tests.
    if fresh:
        store = Store(runtime / "attendance.sqlite3")
        department = store.departments()[0]["id"]
        for name, label in SEEDS:
            store.create_account(name, name.title(), PASSWORD, department_id=department, legacy_gallery=label)


class PiSeedBootstrapTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="pi_seed_bootstrap_test_")
        self.runtime = Path(self.temp.name)
        seed(self.runtime)
        self.store = Store(self.runtime / "attendance.sqlite3")

    def tearDown(self):
        self.temp.cleanup()

    def test_bootstrap_preserves_four_existing_employees_and_is_idempotent(self):
        with self.store.connect() as db:
            before = [tuple(row) for row in db.execute(
                "SELECT id,username,password_hash,role,legacy_gallery,active FROM accounts ORDER BY username")]
        self.assertEqual(len(before), 5)
        employees = {row[1]: row for row in before if row[3] == "employee"}
        self.assertEqual(set(employees), {name for name, _ in SEEDS})
        for name, label in SEEDS:
            self.assertEqual(employees[name][4:], (label, 1))
        private_credentials = self.runtime / "TAI_KHOAN_KHOI_TAO.txt"
        original_file = private_credentials.read_bytes()
        seed(self.runtime)
        self.assertEqual(private_credentials.read_bytes(), original_file)
        with self.store.connect() as db:
            after = [tuple(row) for row in db.execute(
                "SELECT id,username,password_hash,role,legacy_gallery,active FROM accounts ORDER BY username")]
        self.assertEqual(after, before)

    def test_prepare_and_bootstrap_rerun_never_restore_deleted_seed_gallery(self):
        service = EnrollmentService(self.store, self.runtime, extractor=SyntheticModels.extract)
        try:
            service.import_legacy(SyntheticModels.legacy_gallery()["identities"])
            # import_legacy stages a version. prepare_models activates it while idle.
            with patch("attendance_app.models.ModelBundle", SyntheticModels), redirect_stdout(io.StringIO()):
                prepare_models(self.runtime)
            old = service.active_snapshot()
            self.assertEqual(len(old["identities"]), 4)
            removed = self.store.authenticate("thong", PASSWORD)
            engine = AttendanceEngine(self.store.path)
            try:
                self.store.purge_employee(removed["id"], engine)
            finally:
                engine.close()
            slips = (self.runtime / "TAI_KHOAN_KHOI_TAO.txt").read_text(encoding="utf-8")
            self.assertNotIn("Username: thong\n", slips)
            self.assertIn("Username: admin\n", slips)
            self.assertNotIn("Username: lao\n", slips)
            department_id = self.store.departments()[0]["id"]
            replacement = self.store.create_account("thong", "New ordinary employee", PASSWORD,
                                                    department_id=department_id)
            seed(self.runtime)
            with patch("attendance_app.models.ModelBundle", SyntheticModels), redirect_stdout(io.StringIO()):
                prepare_models(self.runtime)
                prepare_models(self.runtime)
            active = service.active_snapshot()
            self.assertEqual(len(active["identities"]), 3)
            self.assertNotIn(removed["id"], active["identities"])
            self.assertNotIn(replacement["id"], active["identities"])
            self.assertFalse(service.status(replacement["id"])["ready"])
            self.assertFalse(DynamicGallery(active).match(vector(0), RECOGNITION_THRESHOLD, 0.0)["recognition_ok"])
            self.assertEqual(service.import_legacy(SyntheticModels.legacy_gallery()["identities"]),
                             {"status": "already_imported", "count": 0})
        finally:
            self.assertTrue(service.close())

    def test_delete_before_first_import_does_not_attach_source_gallery_by_reused_username(self):
        removed = self.store.authenticate("lynguyen", PASSWORD)
        engine = AttendanceEngine(self.store.path)
        try:
            self.store.purge_employee(removed["id"], engine)
        finally:
            engine.close()
        replacement = self.store.create_account("lynguyen", "New ordinary employee", PASSWORD,
                                               department_id=self.store.departments()[0]["id"])
        seed(self.runtime)
        service = EnrollmentService(self.store, self.runtime, extractor=SyntheticModels.extract)
        try:
            service.import_legacy(SyntheticModels.legacy_gallery()["identities"])
            # import_legacy stages a version. prepare_models activates it while idle.
            with patch("attendance_app.models.ModelBundle", SyntheticModels), redirect_stdout(io.StringIO()):
                prepare_models(self.runtime)
            snapshot = service.active_snapshot()
            self.assertEqual(len(snapshot["identities"]), 3)
            self.assertNotIn(removed["id"], snapshot["identities"])
            self.assertNotIn(replacement["id"], snapshot["identities"])
            self.assertFalse(service.status(replacement["id"])["ready"])
            self.assertIsNone(DynamicGallery(snapshot).match(vector(3), RECOGNITION_THRESHOLD, 0.0)["identity"])
        finally:
            self.assertTrue(service.close())


class PiSeedAPILifecycleTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="pi_seed_api_test_")
        self.runtime = Path(self.temp.name)
        seed(self.runtime)
        self.now = datetime.fromisoformat("2026-10-24T08:00:00+07:00")
        self.app = create_app(self.runtime, clock=lambda: self.now, model_bundle=SyntheticModels())
        self.store = self.app.state.store
        self.enrollment = self.app.state.enrollment
        self.kiosk = self.app.state.kiosk
        self.enrollment.import_legacy(SyntheticModels.legacy_gallery()["identities"])
        self.client = TestClient(self.app, client=("127.0.0.1", 56001))
        self.client.__enter__()
        self.csrf = self.client.get("/api/session").json()["csrf_token"]
        self.people = {p["username"]: p for p in self.store.accounts()}
        self.department_id = self.store.departments()[0]["id"]
        self.login("admin")
        self.assertTrue(self.kiosk.status()["ready"])

    def tearDown(self):
        self.client.__exit__(None, None, None)
        self.temp.cleanup()

    def send(self, method, path, body=None):
        return self.client.request(method, path, json=body, headers={"x-csrf-token": self.csrf})

    def login(self, name):
        response = self.send("POST", "/api/login", {"username": name, "password": PASSWORD})
        self.assertEqual(response.status_code, 200, response.text)
        self.csrf = response.json()["csrf_token"]

    def remove(self, person):
        response = self.send("DELETE", "/api/admin/employees/" + person["id"])
        self.assertEqual(response.status_code, 200, response.text)

    def register(self, name):
        response = self.send("POST", "/api/register", {
            "username": name, "display_name": "New employee " + name, "password": PASSWORD,
            "department_id": self.department_id, "email": name + "@example.invalid",
        })
        self.assertIn(response.status_code, (200, 201), response.text)
        self.csrf = response.json()["csrf_token"]
        return response.json()["user"]

    def test_admin_can_delete_all_four_seeds_and_gallery_matches_become_unknown(self):
        original = self.enrollment.active_snapshot()
        for axis, (name, _) in enumerate(SEEDS):
            person = self.people[name]
            with self.subTest(username=name):
                before = DynamicGallery(self.enrollment.active_snapshot()).match(vector(axis), RECOGNITION_THRESHOLD, 0.0)
                self.assertEqual(before["identity"], person["id"])
                session_token, _ = self.store.new_session(person["id"])
                self.remove(person)
                self.assertIsNone(self.store.authenticate(name, PASSWORD))
                self.assertIsNone(self.store.session(session_token))
                self.assertEqual(self.kiosk.activate_idle()["status"], "ready")
                snapshot = self.enrollment.active_snapshot()
                after = DynamicGallery(snapshot).match(vector(axis), RECOGNITION_THRESHOLD, 0.0)
                self.assertFalse(after["recognition_ok"])
                self.assertIsNone(after["identity"])
                self.assertNotIn(person["id"], snapshot["identities"])
                with self.store.connect() as db:
                    row = db.execute("SELECT active,legacy_gallery,enrollment_status FROM accounts WHERE id=?",
                                     (person["id"],)).fetchone()
                    self.assertIsNone(row)
                    self.assertIsNone(db.execute("SELECT 1 FROM enrollment_templates WHERE account_id=?",
                                                 (person["id"],)).fetchone())
                    self.assertFalse(self.enrollment.validate_snapshot_in_transaction(db, original, person["id"]))
        self.assertEqual(self.enrollment.active_snapshot()["identities"], {})
        self.assertTrue(self.kiosk.status()["ready"])
        # Simulate a running camera only; never open a real capture device.
        self.kiosk._camera = SimpleNamespace(boot_id="synthetic-camera")
        try:
            self.assertEqual(self.kiosk.start_session("IN")["phase"], "COLLECTING")
            session = self.kiosk._session
            now = self.kiosk.clock()
            unknown = Observation(1, 1, now, now, None, None, 0.99999, False, True, True)
            batch = FrameBatch(**session.token(), frame_id=1, captured_at=now, completed_at=now,
                               captured_utc=session._utc(), pixel_digest="synthetic-unknown",
                               detected_count=1, observations=(unknown,))
            self.assertTrue(session.ingest(batch))
            self.assertEqual(session.finalize_ready(), [])
            rows = self.kiosk.status()["results"]
            self.assertEqual(rows[0]["display_name"], "Unknown — Chưa rõ danh tính")
            self.assertEqual(rows[0]["status"], "BLOCKED")
            with self.store.connect() as db:
                self.assertEqual(db.execute("SELECT COUNT(*) FROM attendance_events").fetchone()[0], 0)
        finally:
            self.kiosk.cancel()
            self.kiosk._camera = None

    def test_deleted_seed_cannot_commit_even_with_cached_old_recognition_snapshot(self):
        person = self.people["thong"]
        old = self.enrollment.active_snapshot()
        recorder = KioskRecorder(self.store, self.app.state.engine, self.enrollment, old)
        self.app.state.engine.set_schedule("2026-10-24", [dict(name="Synthetic shift", in_open="07:55:00",
            in_close="08:05:00", work_start="08:00:00", work_end="08:05:00",
            out_open="08:00:00", out_close="08:06:00")])
        self.remove(person)
        calls = []
        outcome = recorder.record(session_id="synthetic-stale-session", employee_id=person["id"],
            direction="IN", observed_at_utc=self.now, profile_id="synthetic-test",
            evidence_jpeg=b"\xff\xd8\xff\xd9", admission_check=lambda: calls.append(1) or True,
            evidence_summary={"synthetic": True})
        self.assertEqual(outcome["status"], "EMPLOYEE_DISABLED")
        self.assertEqual(calls, [])
        with self.store.connect() as db:
            for table in ("attendance_events", "attendance_periods", "kiosk_evidence"):
                self.assertEqual(db.execute("SELECT COUNT(*) FROM " + table).fetchone()[0], 0)

    def test_all_four_names_can_register_again_without_inheriting_gallery_then_enroll_twenty(self):
        for axis, (name, _) in enumerate(SEEDS):
            with self.subTest(username=name):
                self.login("admin")
                original = self.people[name]
                self.remove(original)
                self.kiosk.activate_idle()
                person = self.register(name)
                self.assertNotEqual(person["id"], original["id"])
                self.assertEqual(person["role"], "employee")
                status = self.client.get("/api/enrollment").json()
                self.assertEqual(status["enrollment_status"], "not_enrolled")
                self.assertFalse(status["ready"])
                self.assertIsNone(status["job"])
                self.assertNotIn(person["id"], self.enrollment.active_snapshot()["identities"])
                self.assertEqual(self.enrollment.import_legacy(SyntheticModels.legacy_gallery()["identities"])["count"], 0)
                images = [base64.b64encode(f"{axis}:{index}:new-enrollment".encode()).decode() for index in range(20)]
                response = self.send("POST", "/api/enrollment", {"source": "webcam", "images": images})
                self.assertEqual(response.status_code, 202, response.text)
                deadline = time.monotonic() + 5
                while time.monotonic() < deadline:
                    status = self.client.get("/api/enrollment").json()
                    if status["job"]["status"] not in {"queued", "processing"}:
                        break
                    time.sleep(0.01)
                self.assertIn(status["job"]["status"], ("pending", "active"), status)
                self.assertEqual(status["job"]["processed"], 20)
                self.kiosk.activate_idle()
                status = self.client.get("/api/enrollment").json()
                self.assertTrue(status["ready"], status)
                snapshot = self.enrollment.active_snapshot()
                self.assertNotIn(original["id"], snapshot["identities"])
                matched = DynamicGallery(snapshot).match(vector(axis), RECOGNITION_THRESHOLD, 0.0)
                self.assertEqual(matched["identity"], person["id"])
                with self.store.connect() as db:
                    self.assertIsNone(db.execute("SELECT legacy_gallery FROM accounts WHERE id=?", (person["id"],)).fetchone()[0])


if __name__ == "__main__":
    unittest.main()
