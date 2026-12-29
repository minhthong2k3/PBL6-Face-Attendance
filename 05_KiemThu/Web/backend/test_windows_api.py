import base64
import hashlib
import json
from pathlib import Path
import tempfile
import time
import unittest

from fastapi.testclient import TestClient

from attendance_app.api import create_app
from attendance_app.device import DEVICE_COOKIE, digest


class FakeModels:
    def extract(self, data):
        return [1.0] + [0.0] * 511

    def pipeline(self, snapshot, threshold):
        return object()  # Tests never open camera or invoke neural inference.


class WindowsAPI(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="windows_api_")
        self.app = create_app(Path(self.temp.name), model_bundle=FakeModels())
        self.store = self.app.state.store
        self.dept = self.store.add_department("IT", "test")
        self.admin = self.store.create_account("admin", "Admin", "test-admin-123", role="admin")
        self.person = self.store.create_account("person", "Person", "test-person-123", self.dept["id"])
        self.other = self.store.create_account("other", "Other", "test-other-123", self.dept["id"])
        self.client = TestClient(self.app, client=("127.0.0.1", 51234))
        self.client.__enter__()
        self.csrf = self.client.get("/api/session").json()["csrf_token"]

    def tearDown(self):
        self.client.__exit__(None, None, None)
        self.temp.cleanup()

    def send(self, method, path, data=None, **kwargs):
        return self.client.request(method, path, json=data,
            headers={"x-csrf-token": self.csrf, **kwargs.pop("headers", {})}, **kwargs)

    def login(self, name="person"):
        response = self.send("POST", "/api/login", {"username": name, "password": f"test-{name}-123"})
        self.assertEqual(response.status_code, 200, response.text)
        self.csrf = response.json()["csrf_token"]

    @staticmethod
    def photos():
        return {"source": "upload", "images": [base64.b64encode(f"fixture-{i}".encode()).decode() for i in range(20)]}

    def test_enrollment_requires_employee_no_identity_override(self):
        self.assertEqual(self.send("POST", "/api/enrollment", self.photos()).status_code, 403)
        self.login("admin")
        self.assertEqual(self.client.get("/api/enrollment").status_code, 403)
        self.assertEqual(self.send("POST", "/api/enrollment", self.photos()).status_code, 403)
        self.login()
        self.assertEqual(self.send("POST", "/api/enrollment", {**self.photos(), "account_id": self.other["id"]}).status_code, 422)

    def test_enrollment_twenty_worker_ack_then_ready_no_biometric_response(self):
        self.login()
        response = self.send("POST", "/api/enrollment", self.photos())
        self.assertEqual(response.status_code, 202, response.text)
        for _ in range(100):
            status = self.client.get("/api/enrollment").json()
            if status["job"]["status"] not in {"queued", "processing"}:
                break
            time.sleep(.02)
        self.assertEqual(status["job"]["status"], "pending", status)
        self.assertFalse(status["ready"])
        self.app.state.kiosk.activate_idle()
        status = self.client.get("/api/enrollment").json()
        self.assertTrue(status["ready"], status)
        self.assertEqual(status["job"]["processed"], 20)
        encoded = json.dumps(status)
        for private_key in ("vector", "identities", "password_hash", self.other["id"]):
            self.assertNotIn(private_key, encoded)

    def test_invalid_image_payloads_and_limits(self):
        self.login()
        body = self.photos()
        self.assertEqual(self.send("POST", "/api/enrollment", {**body, "images": body["images"][:19]}).status_code, 422)
        self.assertEqual(self.send("POST", "/api/enrollment", {**body, "images": ["not base64!"] * 20}).status_code, 400)
        self.assertEqual(self.send("POST", "/api/enrollment", body, headers={"content-length": str(29*1024*1024)}).status_code, 413)
        self.assertEqual(self.send("POST", "/api/enrollment", {**body, "images": [body["images"][0]] * 20}).status_code, 400)

    def test_actual_stream_limit_without_content_length(self):
        response = self.client.post("/api/kiosk/pair", content=iter([b"x" * 9000, b"y" * 9000]),
            headers={"x-csrf-token": self.csrf, "content-type": "application/json"})
        self.assertEqual(response.status_code, 413)

    def test_admin_or_employee_login_alone_is_not_device_authority(self):
        for name in ("admin", "person"):
            self.login(name)
            self.assertEqual(self.client.get("/api/kiosk/status").status_code, 403)
            self.assertEqual(self.send("POST", "/api/kiosk/camera", {"enabled": True}).status_code, 403)
        self.assertEqual(self.send("POST", "/api/kiosk/events", {}).status_code, 404)
        self.assertEqual(self.send("POST", "/api/kiosk/ack", {}).status_code, 404)

    def test_pairing_once_hashed_cookie_only_and_no_automatic_camera(self):
        token = self.app.state.device.issue_pairing()
        with self.store.connect() as db:
            self.assertEqual(db.execute("SELECT token_hash FROM kiosk_pairing").fetchone()[0], digest(token))
        response = self.send("POST", "/api/kiosk/pair", {"token": token})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertIn("HttpOnly", response.headers["set-cookie"])
        self.assertIn("Path=/api/kiosk", response.headers["set-cookie"])
        self.assertNotIn(token, response.text)
        self.assertEqual(self.send("POST", "/api/kiosk/pair", {"token": token}).status_code, 400)
        status = self.client.get("/api/kiosk/status").json()
        self.assertFalse(status["camera_enabled"])
        self.assertEqual(self.client.get("/api/kiosk/preview.jpg").status_code, 204)
        self.assertEqual(self.send("POST", "/api/kiosk/start", {"direction": "IN"}).status_code, 400)

    def test_pairing_expired_and_remote_are_denied(self):
        token = self.app.state.device.issue_pairing()
        with self.store.connect() as db:
            db.execute("UPDATE kiosk_pairing SET expires=0")
        self.assertEqual(self.send("POST", "/api/kiosk/pair", {"token": token}).status_code, 400)
        remote = TestClient(self.app, client=("192.168.1.5", 1234))
        csrf = remote.get("/api/session").json()["csrf_token"]
        token = self.app.state.device.issue_pairing()
        response = remote.post("/api/kiosk/pair", json={"token": token}, headers={"x-csrf-token": csrf})
        self.assertEqual(response.status_code, 403)
        remote.close()

    def test_new_pairing_invalidates_old_device(self):
        auth = self.app.state.device
        old = auth.pair(auth.issue_pairing())
        new = auth.pair(auth.issue_pairing())
        self.assertFalse(auth.valid(old))
        self.assertTrue(auth.valid(new))
        with self.store.connect() as db:
            db.execute("UPDATE kiosk_devices SET expires=0")
        self.assertFalse(auth.valid(new))

    def test_pad_admin_only_strict_range_audit(self):
        self.login()
        self.assertEqual(self.send("PUT", "/api/admin/kiosk-settings", {"pad_threshold": .99}).status_code, 403)
        self.login("admin")
        for value in (True, 0, .5, 1.1, "0.99"):
            self.assertEqual(self.send("PUT", "/api/admin/kiosk-settings", {"pad_threshold": value}).status_code, 422)
        response = self.send("PUT", "/api/admin/kiosk-settings", {"pad_threshold": .99})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["pad_threshold"], .99)
        self.assertIsNone(response.json()["active_pad_threshold"])
        self.assertTrue(any(row["action"] == "pad_threshold_changed" for row in self.store.audit()))

    def test_evidence_own_admin_only_and_no_static_private_files(self):
        # Authorization test uses a private image fixture, not a camera result.
        original = self.app.state.kiosk.read_evidence
        self.app.state.kiosk.read_evidence = lambda key: {"employee_id": self.person["id"], "jpeg": b"fixture"}
        self.assertEqual(self.client.get("/api/evidence/example").status_code, 401)
        self.login("other")
        self.assertEqual(self.client.get("/api/evidence/example").status_code, 404)
        self.login()
        self.assertEqual(self.client.get("/api/evidence/example").status_code, 200)
        self.login("admin")
        response = self.client.get("/api/evidence/example")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["cache-control"], "no-store")
        self.app.state.kiosk.read_evidence = original
        for path in ("/private/legacy_gallery.json", "/runtime/attendance.sqlite3", "/models/minifasnetv2_baseline.onnx"):
            self.assertEqual(self.client.get(path).status_code, 404)


if __name__ == "__main__":
    unittest.main()
