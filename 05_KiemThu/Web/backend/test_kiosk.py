"""Kiosk software regressions using synthetic frames; never opens a camera."""
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import io
from pathlib import Path
import tempfile
import unittest

from PIL import Image

from attendance_app.attendance import AttendanceEngine
from attendance_app.kiosk import (KioskRecorder, KioskService, FullFrameVision,
                                  WindowsSessionController, DEFAULT_PAD)
from attendance_app.store import Store
from attendance_app.vendor.attendance_tracking.evidence import EvidencePolicy, Observation
from attendance_app.vendor.attendance_tracking.session import FrameBatch, SessionController, SessionPolicy


def jpeg():
    stream = io.BytesIO()
    Image.new("RGB", (640, 480), "gray").save(stream, format="JPEG")
    return stream.getvalue()


class FakeEnrollment:
    def __init__(self, snapshot):
        self.snapshot = deepcopy(snapshot)
        self.valid = True
        self.checks = 0

    def active_snapshot(self):
        return deepcopy(self.snapshot) if self.valid else None

    def activate_pending(self, loader):
        return {"status": "none"}

    def validate_snapshot_in_transaction(self, db, snapshot, account_id=None):
        self.checks += 1
        return (self.valid and snapshot["version"] == self.snapshot["version"]
                and account_id in snapshot["identities"])


class FakeModels:
    def __init__(self):
        self.calls = 0

    def pipeline(self, snapshot, threshold):
        self.calls += 1
        return object()


class FakeOwner:
    def __init__(self):
        self.held = False
        self.acquisitions = 0
        self.releases = 0

    def acquire(self):
        self.held = True
        self.acquisitions += 1

    def release(self):
        self.held = False
        self.releases += 1


class KioskAdapterTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="kiosk_unit_")
        self.runtime = Path(self.temp.name)
        self.now = datetime.fromisoformat("2026-10-21T07:00:00+07:00")
        self.store = Store(self.runtime / "test.sqlite3")
        self.attendance = AttendanceEngine(self.store.path, clock=lambda: self.now)
        self.department = self.store.add_department("IT", "fixture")
        self.employee = self.store.create_account("person", "Synthetic person", "not-real-secret-123",
            department_id=self.department["id"])
        self.snapshot = {"version": 1, "generation": 1, "identities": {self.employee["id"]: [1.0]}}
        self.enrollment = FakeEnrollment(self.snapshot)
        self.models = FakeModels()
        self.owner = FakeOwner()
        self.service = KioskService(self.store, self.attendance, self.enrollment, self.models,
                                    self.runtime, owner_factory=lambda: self.owner)
        self.recorder = KioskRecorder(self.store, self.attendance, self.enrollment, self.snapshot)
        self.attendance.set_schedule("2026-10-21", [dict(name="demo", in_open="06:59:00",
            in_close="07:05:00", work_start="07:00:00", work_end="07:05:00",
            out_open="07:00:00", out_close="07:06:00")])
        self.image = jpeg()

    def tearDown(self):
        self.service.close()
        self.attendance.close()
        self.temp.cleanup()

    def record(self, **changes):
        args = dict(session_id="session-1", employee_id=self.employee["id"], direction="IN",
            observed_at_utc=self.now.astimezone(timezone.utc), profile_id="test-profile",
            evidence_jpeg=self.image, admission_check=lambda: True,
            evidence_summary={"track_id": 1, "frame_ids": [1, 2], "sample_count": 2})
        args.update(changes)
        return self.recorder.record(**args)

    def count(self, table):
        with self.store.connect() as db:
            return db.execute("SELECT COUNT(*) FROM " + table).fetchone()[0]

    def test_constructor_and_gallery_ack_do_not_open_camera(self):
        self.assertFalse(self.service.status()["camera_enabled"])
        self.assertEqual(self.owner.acquisitions, 0)
        self.service.activate_idle()
        self.assertEqual(self.models.calls, 1)
        self.assertEqual(self.owner.acquisitions, 0)
        self.assertTrue(self.service.status()["ready"])

    def test_commit_is_atomic_with_fullframe_and_retry_is_idempotent(self):
        result = self.record()
        self.assertEqual(result["status"], "COMMITTED")
        # A lost ACK retry does not require fresh biometric admission or create
        # a second image/period; it returns the original committed operation.
        again = self.record(admission_check=lambda: False)
        self.assertEqual(again, result)
        for table in ("attendance_events", "attendance_periods", "attendance_requests", "kiosk_evidence"):
            self.assertEqual(self.count(table), 1, table)
        with self.store.connect() as db:
            row = db.execute("SELECT * FROM kiosk_evidence").fetchone()
            self.assertEqual(bytes(row["jpeg"]), self.image)
            self.assertEqual(Image.open(io.BytesIO(row["jpeg"])).size, (640, 480))
            self.assertEqual(datetime.fromisoformat(row["expires_at"]) - self.now, timedelta(days=30))

    def test_evidence_failure_rolls_back_attendance_and_retry_can_commit(self):
        with self.store.connect() as db:
            db.execute("""CREATE TRIGGER deny_evidence BEFORE INSERT ON kiosk_evidence
                BEGIN SELECT RAISE(ABORT,'fixture storage failure'); END""")
        result = self.record()
        self.assertEqual(result["status"], "ERROR")
        for table in ("attendance_events", "attendance_periods", "attendance_requests", "kiosk_evidence"):
            self.assertEqual(self.count(table), 0, table)
        with self.store.connect() as db:
            db.execute("DROP TRIGGER deny_evidence")
        self.assertEqual(self.record()["status"], "COMMITTED")

    def test_transient_admission_denial_can_retry_same_request_with_fresh_frame(self):
        result = self.record(admission_check=lambda: False)
        self.assertEqual(result, {"status": "REJECTED", "reason": "ADMISSION_DENIED"})
        self.assertEqual(self.count("attendance_requests"), 0)
        self.assertEqual(self.count("kiosk_evidence"), 0)
        self.assertEqual(self.record()["status"], "COMMITTED")

    def test_stale_gallery_blocks_before_admission(self):
        self.enrollment.snapshot["version"] = 2
        calls = []
        result = self.record(admission_check=lambda: calls.append(1) or True)
        self.assertEqual(result["status"], "GALLERY_REVOKED")
        self.assertEqual(calls, [])
        self.assertEqual(self.count("attendance_events"), 0)

    def test_deleted_account_blocks_even_if_cached_gallery_still_contains_it(self):
        self.store.delete_account(self.employee["id"], "admin-fixture", "fixture deletion")
        result = self.record()
        self.assertEqual(result["status"], "EMPLOYEE_DISABLED")
        self.assertEqual(self.enrollment.checks, 0)
        self.assertEqual(self.count("attendance_events"), 0)

    def test_business_rejection_is_not_success_or_storage_fault(self):
        self.assertEqual(self.record()["status"], "COMMITTED")
        second = self.record(session_id="session-2")
        self.assertEqual(second["status"], "ALREADY_OPEN")
        self.assertEqual(self.count("attendance_events"), 1)
        self.assertEqual(self.count("kiosk_evidence"), 1)
        self.assertEqual(self.record(session_id="session-2"), second)

    def test_invalid_evidence_never_commits(self):
        result = self.record(evidence_jpeg=b"invalid")
        self.assertEqual(result["status"], "ERROR")
        self.assertEqual(self.count("attendance_events"), 0)

    def test_settings_are_audited_and_not_applied_to_loaded_pipeline_immediately(self):
        self.service.activate_idle()
        self.service.update_settings(0.99, "admin-fixture")
        settings = self.service.get_settings()
        self.assertEqual(settings["pad_threshold"], 0.99)
        self.assertEqual(settings["active_pad_threshold"], DEFAULT_PAD)
        self.assertTrue(any(a["action"] == "pad_threshold_changed" for a in self.store.audit()))
        for bad in (float("nan"), float("inf"), True, 0.5, 1.1):
            with self.assertRaises(ValueError):
                self.service.update_settings(bad, "admin-fixture")

    def test_camera_factory_failure_releases_owner(self):
        def broken_factory(index):
            raise RuntimeError("fixture allocation failure")
        self.service._camera_factory = broken_factory
        with self.assertRaises(RuntimeError):
            self.service.start_camera()
        self.assertFalse(self.owner.held)
        self.assertEqual(self.owner.acquisitions, self.owner.releases)
        self.assertIsNone(self.service._camera)

    def test_camera_open_failure_stops_and_releases_owner(self):
        class BrokenCamera:
            def __init__(self):
                self.stopped = False
            def start(self):
                raise RuntimeError("fixture open failure")
            def stop(self):
                self.stopped = True
        camera = BrokenCamera()
        self.service._camera_factory = lambda index: camera
        with self.assertRaises(RuntimeError):
            self.service.start_camera()
        self.assertTrue(camera.stopped)
        self.assertFalse(self.owner.held)
        self.assertIsNone(self.service._camera)

    def test_full_frame_wrapper_does_not_create_evidence_for_failed_quality(self):
        class Pipeline:
            def analyze(self, frame, row):
                return {"crop_jpeg": row, "quality_ok": bool(row)}
        wrapper = FullFrameVision(Pipeline())
        wrapper.jpeg = self.image
        self.assertEqual(wrapper.analyze(None, b"face crop")["crop_jpeg"], self.image)
        self.assertIsNone(wrapper.analyze(None, None)["crop_jpeg"])


class ApprovedTrackingCases(unittest.TestCase):
    """Direct internal observations test policy logic, not PAD accuracy."""
    def setUp(self):
        self.tick = 0.0
        self.anchor = datetime(2026, 10, 21, tzinfo=timezone.utc)
        self.calls = []
        outer = self
        class Recorder:
            def record(self, **args):
                if not args["admission_check"]():
                    return {"status": "REJECTED", "reason": "ADMISSION_DENIED"}
                outer.calls.append(args["employee_id"])
                return {"status": "COMMITTED", "event_id": "synthetic"}
        self.session = WindowsSessionController(Recorder(), "synthetic", ["employee-a", "employee-b"],
            monotonic=lambda: self.tick, utc_now=lambda: self.anchor + timedelta(seconds=self.tick),
            boot_id="test-boot", evidence_policy=EvidencePolicy.windows_relaxed(),
            policy=SessionPolicy(same_identity_mode="one_live_one_rejected_v1", max_frame_age_seconds=1.5))
        self.session.start("IN")

    def frame(self, seq, tick, faces):
        self.tick = tick
        observations = tuple(Observation(track_id=tid, frame_id=seq, captured_at=tick,
            completed_at=tick, identity=identity, recognition_score=0.9, pad_score=score,
            recognition_ok=True, pad_ok=score >= DEFAULT_PAD, quality_ok=True, association_ok=True)
            for tid, identity, score in faces)
        batch = FrameBatch(**self.session.token(), frame_id=seq, captured_at=tick, completed_at=tick,
            captured_utc=self.anchor + timedelta(seconds=tick), pixel_digest=f"synthetic-{seq}",
            detected_count=len(faces), observations=observations, crops={tid: b"test-only" for tid, _, _ in faces})
        self.assertTrue(self.session.ingest(batch))
        return self.session.finalize_ready()

    def test_one_live_one_stable_spoof_same_id_only_live_commits(self):
        for seq, tick in enumerate((9.0, 9.6, 10.2), 1):
            self.frame(seq, tick, [(1, "employee-a", 1.0), (2, "employee-a", 0.01)])
        self.assertEqual(self.calls, ["employee-a"])
        rows = {r["track_id"]: r for r in self.session.status()["session_report"]}
        self.assertEqual(rows[1]["status"], "COMMITTED")
        self.assertEqual(rows[1]["notice"], "SAME_ID_LIVE_ALLOWED")
        self.assertEqual(rows[2]["reason"], "SAME_ID_SPOOF_BLOCKED")

    def test_two_live_same_id_are_both_blocked(self):
        for seq, tick in enumerate((9.0, 9.6, 10.2), 1):
            self.frame(seq, tick, [(1, "employee-a", 1.0), (2, "employee-a", 1.0)])
        self.assertEqual(self.calls, [])
        self.assertEqual(self.session.status()["conflicting_track_ids"], [1, 2])

    def test_different_ids_do_not_borrow_votes_or_block_valid_employee(self):
        for seq, tick in enumerate((9.6, 10.0), 1):
            self.frame(seq, tick, [(1, "employee-a", 1.0), (2, "employee-b", 0.01)])
        self.assertEqual(self.calls, ["employee-a"])
        self.assertNotIn("employee-b", self.session.status()["results"])

    def test_cancel_preserves_committed_result(self):
        self.frame(1, 9.6, [(1, "employee-a", 1.0)])
        self.frame(2, 10.0, [(1, "employee-a", 1.0)])
        self.session.cancel()
        self.assertEqual(self.session.status()["session_report"][0]["status"], "COMMITTED")
        self.assertEqual(self.calls, ["employee-a"])

    def test_soft_pad_dip_retains_votes_but_current_frame_cannot_commit(self):
        self.frame(1, 9.2, [(1, "employee-a", 1.0)])
        self.frame(2, 9.6, [(1, "employee-a", 1.0)])
        self.frame(3, 10.0, [(1, "employee-a", 0.9)])
        self.assertEqual(self.calls, [])
        candidate = self.session.evidence.candidate(1, self.tick)
        self.assertIsNotNone(candidate)
        self.assertTrue(candidate["soft_pad_grace_used"])
        self.assertEqual(candidate["sample_count"], 2)
        # A later current observation which really passes may use those votes.
        self.frame(4, 10.2, [(1, "employee-a", 1.0)])
        self.assertEqual(self.calls, ["employee-a"])

    def test_hard_pad_failure_clears_votes_and_cannot_commit(self):
        self.frame(1, 9.2, [(1, "employee-a", 1.0)])
        self.frame(2, 9.6, [(1, "employee-a", 1.0)])
        self.frame(3, 10.0, [(1, "employee-a", 0.1)])
        self.assertEqual(self.calls, [])
        self.assertIsNone(self.session.evidence.candidate(1, self.tick))
        self.frame(4, 10.2, [(1, "employee-a", 1.0)])
        self.assertEqual(self.calls, [])
        self.frame(5, 10.6, [(1, "employee-a", 1.0)])
        self.assertEqual(self.calls, ["employee-a"])


if __name__ == "__main__":
    unittest.main()
