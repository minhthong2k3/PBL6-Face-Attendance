"""Seed employees follow ordinary deletion/enrollment lifecycle.

Temporary SQLite, orthogonal synthetic embeddings, manual fake camera packets.
These regressions test software behavior, not recognition or PAD accuracy.
"""
from datetime import datetime, timedelta
from pathlib import Path
import sqlite3
import tempfile
import time
import unittest

import numpy as np
from fastapi.testclient import TestClient

from attendance_app.api import COOKIE, create_app
from attendance_app.cli import bootstrap
from attendance_app.models import DynamicGallery
from attendance_app.vendor.attendance_tracking.evidence import Observation
from attendance_app.vendor.attendance_tracking.session import FrameBatch


PASSWORD = "synthetic-password-123"
SEEDS = (("thong", "NV001"), ("lao", "NV002"), ("phong", "NV003"), ("lynguyen", "NV004"))


def vector(axis):
    values = [0.] * 512
    values[axis] = 1.
    return values


class SyntheticPipeline:
    def __init__(self, snapshot):
        self.gallery = DynamicGallery(snapshot)


class SyntheticModels:
    def extract(self, data):
        return vector(int(data.split(b":", 1)[0]))

    def pipeline(self, snapshot, threshold):
        return SyntheticPipeline(snapshot)


class ManualCamera:
    boot_id = "synthetic-camera-boot"

    def stop(self):
        pass


class SeedEmployeeLifecycleTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="web_seed_lifecycle_")
        self.runtime = Path(self.temp.name)
        self.now = datetime.fromisoformat("2026-10-24T07:00:00+07:00")
        self.tick = 0.
        self.app = create_app(self.runtime, clock=lambda: self.now, model_bundle=SyntheticModels())
        self.store = self.app.state.store
        self.attendance = self.app.state.engine
        self.enrollment = self.app.state.enrollment
        self.kiosk = self.app.state.kiosk
        self.department = self.store.add_department("IT", "fixture")
        self.admin = self.store.create_account("admin", "Admin fixture", PASSWORD, role="admin")
        self.people = [self.store.create_account(username, f"Seed {label}", PASSWORD,
                        department_id=self.department["id"], legacy_gallery=label)
                       for username, label in SEEDS]
        self.legacy = {label: vector(i) for i, (_, label) in enumerate(SEEDS)}
        self.enrollment.import_legacy(self.legacy)
        self.client = TestClient(self.app, client=("127.0.0.1", 52345))
        self.client.__enter__()
        self.csrf = self.client.get("/api/session").json()["csrf_token"]
        self.assertEqual(self.kiosk.activate_idle()["status"], "ready")
        self.attendance.set_schedule("2026-10-24", [dict(name="Fixture shift", in_open="06:59:00",
            in_close="07:05:00", work_start="07:00:00", work_end="07:05:00",
            out_open="07:00:00", out_close="07:06:00")])

    def tearDown(self):
        self.client.__exit__(None, None, None)
        self.temp.cleanup()

    def send(self, method, path, data=None):
        return self.client.request(method, path, json=data, headers={"x-csrf-token": self.csrf})

    def login_admin(self):
        response = self.send("POST", "/api/login", {"username": "admin", "password": PASSWORD})
        self.assertEqual(response.status_code, 200, response.text)
        self.csrf = response.json()["csrf_token"]

    def delete(self, person):
        url = f"/api/admin/employees/{person['id']}"
        receipt = self.client.get(url + "/deletion-preview")
        self.assertEqual(receipt.status_code, 200, receipt.text)
        response = self.send("DELETE", url + "?review_token=" + receipt.json()["review_token"])
        self.assertEqual(response.status_code, 200, response.text)

    def enroll(self, person, axis):
        images = [f"{axis}:{i}:new-registration".encode() for i in range(20)]
        self.enrollment.submit(person["id"], images)
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            status = self.enrollment.status(person["id"])
            if status["job"] and status["job"]["status"] not in {"queued", "processing"}:
                break
            time.sleep(.01)
        else:
            self.fail("Synthetic enrollment did not finish")
        self.assertEqual(status["job"]["status"], "pending", status)
        self.kiosk.activate_idle()
        self.assertTrue(self.enrollment.status(person["id"])["ready"])

    def start_manual_session(self):
        self.kiosk.clock = lambda: self.tick
        self.kiosk._camera = ManualCamera()
        self.kiosk.start_session("IN")
        session = self.kiosk._session
        anchor, started = session._started_utc, self.tick
        session.utc_now = lambda: anchor + timedelta(seconds=self.tick-started)
        return session

    def frame(self, session, seq, tick, entries):
        self.tick = tick
        observations = tuple(Observation(track_id=tid, frame_id=seq,
            captured_at=tick, completed_at=tick, identity=identity,
            recognition_score=1. if identity else None, pad_score=1.,
            recognition_ok=identity is not None, pad_ok=True, quality_ok=True, association_ok=True)
            for tid, identity in entries)
        batch = FrameBatch(**session.token(), frame_id=seq, captured_at=tick, completed_at=tick,
            captured_utc=session.utc_now(), pixel_digest=f"synthetic-frame-{seq}",
            detected_count=len(observations), observations=observations,
            crops={tid: b"\xff\xd8synthetic-evidence\xff\xd9" for tid, _ in entries})
        accepted = session.ingest(batch)
        if accepted:
            session.finalize_ready()
        return accepted

    def test_all_four_seeds_delete_public_register_and_reenroll_same_face(self):
        first = self.attendance.record("seed-old-in", self.people[0]["id"], "IN")
        self.assertEqual(first["status"], "accepted")
        self.now += timedelta(minutes=5)
        self.assertEqual(self.attendance.record("seed-old-out", self.people[0]["id"], "OUT")["status"], "accepted")
        self.assertEqual(len(self.attendance.list_events(self.people[0]["id"])), 2)
        for axis, old in enumerate(self.people):
            with self.subTest(username=old["username"]):
                token, _ = self.store.new_session(old["id"])
                self.login_admin()
                self.delete(old)
                self.assertIsNone(self.store.session(token))
                self.assertIsNone(self.store.authenticate(old["username"], PASSWORD))
                self.assertIsNone(self.store.account(old["id"]))
                self.kiosk.activate_idle()
                gallery = DynamicGallery(self.enrollment.active_snapshot())
                self.assertIsNone(gallery.match(np.asarray(vector(axis)), .4950935542583466, 0.)["identity"])
                response = self.send("POST", "/api/register", dict(username=old["username"],
                    display_name="Recreated " + old["username"], password=PASSWORD,
                    department_id=self.department["id"]))
                self.assertEqual(response.status_code, 200, response.text)
                self.csrf = response.json()["csrf_token"]
                new = response.json()["user"]
                self.assertNotEqual(new["id"], old["id"])
                self.assertEqual(new["role"], "employee")
                self.assertIsNone(new["legacy_gallery"])
                self.assertFalse(self.enrollment.status(new["id"])["ready"])
                self.assertEqual(self.attendance.list_events(new["id"]), [])
                self.enroll(new, axis)
                matched = DynamicGallery(self.enrollment.active_snapshot()).match(np.asarray(vector(axis)), .4950935542583466, 0.)
                self.assertEqual(matched["identity"], new["id"])
                self.assertNotIn(old["id"], self.enrollment.active_snapshot()["identities"])
        self.assertEqual(self.attendance.list_events(self.people[0]["id"]), [])

    def test_delete_failure_rolls_back_account_gallery_and_session(self):
        old = self.people[0]
        token, _ = self.store.new_session(old["id"])
        snapshot = self.enrollment.active_snapshot()
        audits = self.store.audit()
        with self.store.connect() as db:
            db.execute("""CREATE TRIGGER fixture_purge_failure BEFORE DELETE ON accounts
                          BEGIN SELECT RAISE(ABORT,'fixture rollback'); END""")
        with self.assertRaisesRegex(sqlite3.IntegrityError, "fixture rollback"):
            self.store.purge_employee(old["id"], self.attendance)
        self.assertTrue(self.store.account(old["id"])["active"])
        self.assertIsNotNone(self.store.authenticate(old["username"], PASSWORD))
        self.assertIsNotNone(self.store.session(token))
        self.assertEqual(self.enrollment.active_snapshot(), snapshot)
        self.assertEqual(self.store.audit(), audits)
        self.assertEqual(self.store.account(old["id"])["legacy_gallery"], "NV001")

    def test_rename_legacy_ly_preserves_password_face_and_history(self):
        person = self.people[3]
        def rename(username):
            return self.store.update_employee(person["id"], self.admin["id"],
                person["display_name"], username, "", "", self.department["id"])
        rename("ly")  # Existing installations used this two-character name.
        self.assertEqual(self.attendance.record("rename-old-in", person["id"], "IN")["status"], "accepted")
        history = self.attendance.list_events(person["id"])
        gallery = self.enrollment.active_snapshot()
        token, _ = self.store.new_session(person["id"])
        with self.store.connect() as db:
            old_hash = db.execute("SELECT password_hash FROM accounts WHERE id=?", (person["id"],)).fetchone()[0]
        result = rename("lynguyen")
        self.assertEqual(result["id"], person["id"])
        self.assertEqual(result["legacy_gallery"], "NV004")
        self.assertIsNone(self.store.authenticate("ly", PASSWORD))
        self.assertEqual(self.store.authenticate("lynguyen", PASSWORD)["id"], person["id"])
        self.assertIsNone(self.store.session(token))
        self.assertEqual(self.enrollment.active_snapshot(), gallery)
        self.assertEqual(self.attendance.list_events(person["id"]), history)
        with self.store.connect() as db:
            self.assertEqual(db.execute("SELECT password_hash FROM accounts WHERE id=?", (person["id"],)).fetchone()[0], old_hash)
        self.assertNotIn(PASSWORD, str(self.store.audit()))

    def test_deleted_seeds_do_not_resurrect_on_legacy_import_or_bootstrap(self):
        self.login_admin()
        for person in self.people:
            self.delete(person)
        self.kiosk.activate_idle()
        self.assertEqual(self.enrollment.active_snapshot()["identities"], {})
        self.assertEqual(self.enrollment.import_legacy(self.legacy), {"status": "already_imported", "count": 0})
        bootstrap(self.runtime)
        self.assertEqual(self.store.accounts(), [])
        self.assertEqual(self.store.accounts(include_inactive=True), [])
        self.kiosk.activate_idle()
        self.assertEqual(self.enrollment.active_snapshot()["identities"], {})

    def test_empty_valid_gallery_runs_unknown_session_without_attendance(self):
        self.login_admin()
        for person in self.people:
            self.delete(person)
        self.kiosk.activate_idle()
        state = self.kiosk.status()
        self.assertTrue(state["ready"])
        self.assertEqual(state["gallery_count"], 0)
        gallery = DynamicGallery(self.enrollment.active_snapshot())
        self.assertIsNone(gallery.match(np.asarray(vector(0)), .4950935542583466, 0.)["identity"])
        session = self.start_manual_session()
        for seq,tick in enumerate((9.,9.6,10.2), 1):
            self.assertTrue(self.frame(session, seq, tick, [(1,None)]))
        row = self.kiosk.status()["results"][0]
        self.assertIsNone(row["identity"])
        self.assertEqual(row["reason"], "UNKNOWN_IDENTITY")
        self.assertEqual(row["display_name"], "Unknown — Chưa rõ danh tính")
        self.assertEqual(self.attendance.list_events(), [])

    def test_missing_gallery_does_not_become_valid_empty_gallery(self):
        # Invalidates active/pending state without generating a valid empty ACK.
        with self.store.connect() as db:
            db.execute("UPDATE gallery_versions SET state='revoked'")
            db.execute("UPDATE enrollment_state SET active_version=NULL")
        self.kiosk.invalidate_gallery()
        self.kiosk._camera = ManualCamera()
        self.assertFalse(self.kiosk.status()["ready"])
        with self.assertRaises(ValueError):
            self.kiosk.start_session("IN")
        self.assertEqual(self.attendance.list_events(), [])

    def test_mid_session_deletion_stops_cached_identity_preserves_committed_event(self):
        session = self.start_manual_session()
        committed, deleted = self.people[:2]
        self.assertTrue(self.frame(session, 1, 9., [(1,committed["id"])]))
        self.assertTrue(self.frame(session, 2, 9.6, [(1,committed["id"])]))
        # Second identity enters late and has only one positive observation.
        self.assertTrue(self.frame(session, 3, 10.2, [(1,committed["id"]),(2,deleted["id"])]))
        self.assertEqual(session.status()["results"][committed["id"]]["status"], "COMMITTED")
        saved = self.attendance.list_events(committed["id"])
        self.assertEqual(len(saved), 1)
        self.login_admin()
        self.delete(deleted)
        self.assertEqual(session.status()["blocked_reason"], "GALLERY_REVOKED")
        self.assertEqual(session.status()["phase"], "FAULT")
        self.assertIsNone(self.kiosk._tracker_engine)
        self.assertIsNone(self.kiosk._vision)
        self.assertIsNone(self.kiosk._snapshot)
        self.assertEqual(session.status()["results"][committed["id"]]["status"], "COMMITTED")
        self.assertFalse(self.frame(session, 4, 10.6, [(2,deleted["id"])]))
        self.assertEqual(self.attendance.list_events(deleted["id"]), [])
        self.assertEqual(self.attendance.list_events(committed["id"]), saved)
        self.kiosk.activate_idle()
        self.assertNotIn(deleted["id"], self.enrollment.active_snapshot()["identities"])
        self.assertIsNone(DynamicGallery(self.enrollment.active_snapshot()).match(np.asarray(vector(1)), .4950935542583466, 0.)["identity"])


if __name__ == "__main__":
    unittest.main()
