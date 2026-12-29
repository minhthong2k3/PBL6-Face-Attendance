"""Enrollment/gallery lifecycle tests using synthetic vectors, never a camera.

These tests check software invariants, not face-recognition/PAD accuracy.
"""
import copy
import hashlib
import json
from pathlib import Path
import tempfile
import threading
import time
import unittest

from attendance_app.enrollment import (
    EnrollmentImageError, EnrollmentService, MAX_IMAGE_BYTES, MODEL_SHA256,
    PREPROCESSING_ID,
)
from attendance_app.store import Store


def vector(axis=0):
    result = [0.0] * 512
    result[axis] = 1.0
    return result


def images(axis=0, count=20, batch="a"):
    return [f"{axis}:{index}:{batch}".encode() for index in range(count)]


def extract(image):
    return vector(int(image.split(b":")[0]))


class EnrollmentTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="web_tracking_enrollment_test_")
        self.path = Path(self.temp.name)
        self.store = Store(self.path / "attendance.sqlite3")
        self.dept = self.store.add_department("IT", "test")
        self.person = self.account("person")
        self.other = self.account("other")
        self.service = EnrollmentService(self.store, self.path, extractor=extract)
        self.service.start()
        self.release_events = []

    def account(self, username, legacy=None):
        return self.store.create_account(username, "Nhân viên thử", "test-password-123",
                                         department_id=self.dept["id"], legacy_gallery=legacy)

    def tearDown(self):
        for event in self.release_events:
            event.set()
        self.assertTrue(self.service.close(), "Background worker failed to stop")
        self.temp.cleanup()

    def wait_job(self, person=None):
        person = person or self.person
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            result = self.service.status(person["id"])
            if result["job"] and result["job"]["status"] not in {"queued", "processing"}:
                return result
            time.sleep(0.01)
        self.fail("Enrollment job did not complete in five seconds")

    def prepare(self, person=None, axis=0, batch="a"):
        person = person or self.person
        job = self.service.submit(person["id"], images(axis, batch=batch))
        result = self.wait_job(person)
        self.assertEqual(result["job"]["id"], job["id"])
        self.assertEqual(result["job"]["status"], "pending", result)
        return result

    def activate(self):
        result = self.service.activate_pending(lambda snapshot: {"loaded": snapshot["version"]})
        self.assertEqual(result["status"], "activated", result)
        return result

    def blocked_extractor(self):
        entered, release = threading.Event(), threading.Event()
        self.release_events.append(release)

        def blocked(image):
            entered.set()
            if not release.wait(5):
                raise RuntimeError("Test gate timed out")
            return extract(image)

        self.service.extractor = blocked
        return entered, release

    def test_exact_twenty_distinct_images_and_size_limits(self):
        for count in (0, 19, 21):
            with self.subTest(count=count), self.assertRaises(ValueError):
                self.service.submit(self.person["id"], images(count=count))
        with self.assertRaises(ValueError):
            self.service.submit(self.person["id"], [b"same"] * 20)
        for invalid in (b"", b"a" * (MAX_IMAGE_BYTES + 1), "not bytes"):
            values = images()
            values[0] = invalid
            with self.subTest(kind=type(invalid).__name__), self.assertRaises(ValueError):
                self.service.submit(self.person["id"], values)
        values = [b"x" * (1024 * 1024) + str(i).encode() for i in range(20)]
        with self.assertRaises(ValueError):
            self.service.submit(self.person["id"], values)
        with self.assertRaises(ValueError):
            self.service.submit(self.person["id"], images(), source="http-path")
        self.assertIsNone(self.service.status(self.person["id"])["job"])

    def test_twenty_images_only_ready_after_internal_ack(self):
        pending = self.prepare()
        self.assertEqual(pending["job"]["processed"], 20)
        self.assertEqual(pending["job"]["total"], 20)
        self.assertEqual(pending["enrollment_status"], "pending")
        self.assertFalse(pending["ready"])
        self.assertIsNone(self.service.active_snapshot())
        activated = self.activate()
        active = self.service.active_snapshot()
        self.assertEqual(active["schema_version"], 1)
        self.assertEqual(active["model_sha256"], MODEL_SHA256)
        self.assertEqual(active["preprocessing_id"], PREPROCESSING_ID)
        self.assertEqual(active["dimensions"], 512)
        self.assertEqual(set(active["identities"]), {self.person["id"]})
        self.assertEqual(active["identities"][self.person["id"]], vector())
        self.assertEqual(activated["loaded"], {"loaded": active["version"]})
        status = self.service.status(self.person["id"])
        self.assertTrue(status["ready"])
        self.assertEqual(status["active_version"], active["version"])
        self.assertEqual(status["job"]["status"], "active")
        self.assertEqual(self.service.activate_pending(lambda _: self.fail("Unexpected reload")),
                         {"status": "unchanged"})

    def test_public_status_never_contains_vectors_raw_images_or_other_identity(self):
        self.prepare()
        self.activate()
        public = json.dumps(self.service.status(self.person["id"]), ensure_ascii=False)
        for private in ("identities", "vector_json", "model_sha256", "preprocessing_id",
                        self.other["id"], images()[0].decode()):
            self.assertNotIn(private, public)
        self.assertEqual(list(self.path.glob("*.jpg")), [])
        self.assertEqual(list(self.path.glob("*.png")), [])
        with self.store.connect() as db:
            columns = [r["name"] for r in db.execute("PRAGMA table_info(enrollment_jobs)")]
        self.assertNotIn("images", columns)

    def test_safe_per_image_error_is_one_based_and_no_exception_details(self):
        def failing(image):
            index = int(image.split(b":")[1])
            if index == 2:
                raise EnrollmentImageError("MULTIPLE_FACES")
            if index == 9:
                raise RuntimeError("private/path/biometric-secret")
            return extract(image)
        self.service.extractor = failing
        self.service.submit(self.person["id"], images(), source="webcam")
        status = self.wait_job()
        self.assertEqual(status["job"]["status"], "failed")
        self.assertEqual(status["job"]["source"], "webcam")
        self.assertEqual([(i["index"], i["code"]) for i in status["job"]["issues"]],
                         [(3, "MULTIPLE_FACES"), (10, "EXTRACTION_FAILED")])
        self.assertNotIn("biometric-secret", json.dumps(status))
        self.assertFalse(status["ready"])
        self.assertIsNone(status["pending_version"])

    def test_nonfinite_wrong_dimension_and_zero_vectors_fail(self):
        bad_vectors = ([1.0] * 511, [float("nan")] * 512, [float("inf")] * 512, [0.0] * 512)
        for bad in bad_vectors:
            with self.subTest(first=bad[0], length=len(bad)):
                self.service.extractor = lambda image, value=bad: value
                self.service.submit(self.person["id"], images())
                result = self.wait_job()
                self.assertEqual(result["job"]["status"], "failed")
                self.assertEqual(result["job"]["issues"][0]["code"], "IMAGE_INVALID")
        self.assertIsNone(self.service.active_snapshot())

    def test_mixed_identity_batch_rejected_even_when_centroid_close_to_both(self):
        values = images()[:10] + images(axis=1)[10:]
        self.service.submit(self.person["id"], values)
        result = self.wait_job()
        self.assertEqual(result["job"]["status"], "failed")
        self.assertEqual(result["job"]["issues"][0]["code"], "INCONSISTENT_IDENTITY")
        self.assertIsNone(result["pending_version"])

    def test_duplicate_person_detected_against_pending_templates_without_identity_leak(self):
        self.prepare()
        self.service.submit(self.other["id"], images(batch="different-files"))
        result = self.wait_job(self.other)
        self.assertEqual(result["job"]["status"], "failed")
        self.assertEqual(result["job"]["issues"][0]["code"], "DUPLICATE_SUSPECT")
        self.assertNotIn(self.person["id"], json.dumps(result))

    def test_distinct_people_added_to_same_version_and_self_reenrollment_allowed(self):
        self.prepare()
        self.prepare(self.other, axis=1)
        self.activate()
        self.assertEqual(set(self.service.active_snapshot()["identities"]),
                         {self.person["id"], self.other["id"]})
        old_version = self.service.active_snapshot()["version"]
        status = self.prepare(batch="replacement")
        self.assertTrue(status["ready"])
        self.assertEqual(status["active_version"], old_version)
        self.activate()
        self.assertGreater(self.service.active_snapshot()["version"], old_version)

    def test_failed_candidate_load_keeps_valid_old_active_and_pending_retry(self):
        self.prepare()
        old = self.activate()["snapshot"]
        self.prepare(self.other, axis=1)
        def fail(snapshot):
            raise RuntimeError("loader path secret")
        result = self.service.activate_pending(fail)
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["reason"], "GALLERY_LOAD_FAILED")
        self.assertEqual(self.service.active_snapshot(), old)
        self.assertTrue(self.service.status(self.person["id"])["ready"])
        self.assertFalse(self.service.status(self.other["id"])["ready"])
        self.activate()
        self.assertTrue(self.service.status(self.other["id"])["ready"])

    def test_delete_pending_identity_cannot_reactivate_or_attach_to_recreated_username(self):
        self.prepare()
        self.store.delete_account(self.person["id"], "admin", "test revoke")
        self.assertIsNone(self.service.active_snapshot())
        self.assertEqual(self.service.status(self.person["id"])["enrollment_status"], "revoked")
        self.service.revoke(self.person["id"])
        replacement = self.account("person")
        activated = self.activate()
        self.assertEqual(activated["snapshot"]["identities"], {})
        self.assertNotEqual(replacement["id"], self.person["id"])
        self.assertFalse(self.service.status(replacement["id"])["ready"])
        with self.assertRaises(ValueError):
            self.service.submit(self.person["id"], images())

    def test_delete_active_identity_invalidates_entire_version_before_rebuild(self):
        self.prepare()
        self.prepare(self.other, axis=1)
        old = self.activate()["snapshot"]
        self.store.delete_account(self.person["id"], "admin", "test revoke")
        self.assertIsNone(self.service.active_snapshot())
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            self.assertFalse(self.service.validate_snapshot_in_transaction(db, old, self.other["id"]))
        self.service.revoke(self.person["id"])
        new = self.activate()["snapshot"]
        self.assertEqual(set(new["identities"]), {self.other["id"]})
        self.assertTrue(self.service.status(self.other["id"])["ready"])

    def test_delete_while_image_job_processing_never_resurrects_template(self):
        entered, release = self.blocked_extractor()
        self.service.submit(self.person["id"], images())
        self.assertTrue(entered.wait(3))
        self.store.delete_account(self.person["id"], "admin", "revoke during inference")
        self.service.revoke(self.person["id"])
        release.set()
        self.service._queue.join()
        with self.store.connect() as db:
            self.assertIsNone(db.execute("SELECT 1 FROM enrollment_templates WHERE account_id=?",
                                         (self.person["id"],)).fetchone())
        self.assertEqual(self.service.status(self.person["id"])["enrollment_status"], "revoked")
        self.assertEqual(self.activate()["snapshot"]["identities"], {})

    def test_deletion_during_detached_load_returns_stale_no_ack(self):
        self.prepare()
        def revoke_during_load(snapshot):
            self.store.delete_account(self.person["id"], "admin", "revoke during activation")
            self.service.revoke(self.person["id"])
            return {"never_publish": True}
        result = self.service.activate_pending(revoke_during_load)
        self.assertEqual(result, {"status": "stale"})
        self.assertNotIn("loaded", result)
        self.assertIsNone(self.service.active_snapshot())

    def test_new_pending_generation_during_load_cannot_ack_stale_snapshot(self):
        self.prepare()
        def submit_during_load(snapshot):
            self.prepare(self.other, axis=1)
            return {"never_publish": True}
        self.assertEqual(self.service.activate_pending(submit_during_load), {"status": "stale"})
        self.assertIsNone(self.service.active_snapshot())
        current = self.activate()["snapshot"]
        self.assertEqual(set(current["identities"]), {self.person["id"], self.other["id"]})

    def test_guard_rejects_changed_or_missing_identity_and_accepts_valid_active(self):
        self.prepare()
        snapshot = self.activate()["snapshot"]
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            self.assertTrue(self.service.validate_snapshot_in_transaction(db, snapshot, self.person["id"]))
            self.assertFalse(self.service.validate_snapshot_in_transaction(db, snapshot, self.other["id"]))
            modified = copy.deepcopy(snapshot)
            modified["generation"] += 1
            self.assertFalse(self.service.validate_snapshot_in_transaction(db, modified))
        self.prepare(self.other, axis=1)
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            self.assertTrue(self.service.validate_snapshot_in_transaction(db, snapshot, self.person["id"]))
        self.activate()
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            self.assertFalse(self.service.validate_snapshot_in_transaction(db, snapshot, self.person["id"]))

    def test_active_tamper_fails_closed_without_fallback(self):
        self.prepare()
        snapshot = self.activate()["snapshot"]
        self.prepare(batch="new")
        current = self.activate()["snapshot"]
        self.assertNotEqual(current["version"], snapshot["version"])
        with self.store.connect() as db:
            db.execute("UPDATE gallery_versions SET payload='{}' WHERE id=?", (current["version"],))
        self.assertIsNone(self.service.active_snapshot())
        self.assertFalse(self.service.status(self.person["id"])["ready"])

    def test_pending_tamper_with_rehashed_wrong_model_never_calls_loader(self):
        self.prepare()
        with self.store.connect() as db:
            row = db.execute("SELECT * FROM gallery_versions WHERE state='pending'").fetchone()
            payload = json.loads(row["payload"])
            payload["model_sha256"] = "0" * 64
            encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
            db.execute("UPDATE gallery_versions SET payload=?,sha256=? WHERE id=?",
                       (encoded, hashlib.sha256(encoded.encode()).hexdigest(), row["id"]))
        result = self.service.activate_pending(lambda _: self.fail("Invalid gallery reached model loader"))
        self.assertEqual(result, {"status": "failed", "reason": "GALLERY_INVALID"})
        self.assertIsNone(self.service.active_snapshot())

    def test_queue_bound_and_one_job_per_account(self):
        entered, release = self.blocked_extractor()
        self.service.submit(self.person["id"], images())
        self.assertTrue(entered.wait(3))
        with self.assertRaises(ValueError):
            self.service.submit(self.person["id"], images(batch="second"))
        people = [self.other, self.account("third"), self.account("fourth")]
        for index, person in enumerate(people, 1):
            self.service.submit(person["id"], images(axis=index))
        fifth = self.account("fifth")
        with self.assertRaises(ValueError):
            self.service.submit(fifth["id"], images(axis=4))
        release.set()
        for person in [self.person] + people:
            self.assertEqual(self.wait_job(person)["job"]["status"], "pending")

    def test_restart_marks_incomplete_jobs_failed_without_saved_images(self):
        self.assertTrue(self.service.close())
        with self.store.connect() as db:
            db.execute("""INSERT INTO enrollment_jobs(id,account_id,source,status,total)
                          VALUES ('interrupted',?,'upload','processing',20)""", (self.person["id"],))
        self.service = EnrollmentService(self.store, self.path, extractor=extract)
        self.service.start()
        result = self.service.status(self.person["id"])
        self.assertEqual(result["job"]["status"], "failed")
        self.assertEqual(result["job"]["issues"][0]["code"], "INTERRUPTED")
        self.assertFalse(result["ready"])

    def test_legacy_import_explicit_once_not_by_display_name(self):
        legacy_people = [self.account(f"legacy{i}", f"NV00{i}") for i in range(1, 5)]
        data = {f"NV00{i}": vector(i) for i in range(1, 5)}
        first = self.service.import_legacy(data)
        self.assertEqual(first["count"], 4)
        self.assertIsNone(self.service.active_snapshot())
        snapshot = self.activate()["snapshot"]
        self.assertEqual(set(snapshot["identities"]), {p["id"] for p in legacy_people})
        self.assertNotIn(self.person["id"], snapshot["identities"])
        self.assertEqual(self.service.import_legacy(data), {"status": "already_imported", "count": 0})
        self.store.delete_account(legacy_people[0]["id"], "admin", "test delete")
        self.service.revoke(legacy_people[0]["id"])
        recreated = self.account("legacy1")
        self.assertEqual(self.service.import_legacy(data)["count"], 0)
        self.assertNotIn(recreated["id"], self.activate()["snapshot"]["identities"])

    def test_legacy_import_does_not_overwrite_new_enrollment(self):
        mapped = self.account("mapped", "NV001")
        self.prepare(mapped, axis=9)
        result = self.service.import_legacy({f"NV00{i}": vector(i) for i in range(1, 5)})
        self.assertEqual(result["count"], 0)
        self.assertEqual(self.activate()["snapshot"]["identities"][mapped["id"]], vector(9))


if __name__ == "__main__":
    unittest.main()
