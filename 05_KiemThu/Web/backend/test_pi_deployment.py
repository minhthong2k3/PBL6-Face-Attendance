"""Direct TLS/LAN admission, configuration and launcher regressions; no camera."""
from contextlib import redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from attendance_app.api import create_app, COOKIE
from attendance_app.cli import bootstrap, main
from attendance_app.deployment import Deployment, load_deployment, PI_STAGE
from attendance_app.device import DEVICE_COOKIE


class FakeModels:
    def extract(self, data):
        raise AssertionError("Not a biometric test")

    def pipeline(self, snapshot, threshold):
        return object()


class ConfigTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="pi_config_test_")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        for name in ("server.crt", "server.key", "ca.crt"):
            (self.root / name).write_text("synthetic-invalid-certificate", encoding="utf-8")
        self.path = self.root / "pi.json"
        self.data = dict(bind_host="0.0.0.0", port=8443, allowed_hosts=["pbl6", "pbl6.local", "192.168.1.25"],
                         tls_certfile="server.crt", tls_keyfile="server.key", tls_ca_file="ca.crt", platform="raspberry_pi")

    def load(self, **changes):
        self.path.write_text(json.dumps({**self.data, **changes}), encoding="utf-8")
        return load_deployment(self.path)

    def test_defaults_remain_loopback_only(self):
        item = load_deployment()
        self.assertEqual(item.bind_host, "127.0.0.1")
        self.assertEqual(item.local_url, "http://127.0.0.1:8010")
        for port in (0, 80, 65536):
            with self.assertRaises(ValueError):
                load_deployment(port=port)

    def test_pi_requires_explicit_tls_and_exact_hosts(self):
        item = self.load()
        self.assertEqual(item.stage, PI_STAGE)
        self.assertEqual(item.local_url, "https://127.0.0.1:8443")
        self.assertEqual(Path(item.tls_certfile), self.root / "server.crt")
        for change in ({"allowed_hosts": ["*"]}, {"allowed_hosts": ["https://pbl6"]},
                       {"allowed_hosts": ["8.8.8.8"]}, {"allowed_hosts": []},
                       {"tls_keyfile": ""}, {"tls_ca_file": "missing.crt"},
                       {"bind_host": "192.168.1.25"}, {"port": True}, {"port": 443},
                       {"platform": "windows"}, {"unknown": "field"}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                self.load(**change)

    def test_tls_material_is_validated_before_server_starts(self):
        with self.assertRaises((ValueError, OSError)):
            self.load().verify_tls()
        self.load()
        with self.assertRaises(ValueError):
            load_deployment(self.path, port=8010)

    def test_cli_has_single_worker_and_never_accepts_proxy_headers(self):
        previous_umask = os.umask(0o077)
        self.addCleanup(os.umask, previous_umask)
        runtime = self.root / "runtime"
        runtime.mkdir(mode=0o700)
        with redirect_stdout(StringIO()):
            bootstrap(runtime)
        deployment = self.load()
        with patch("sys.argv", ["cli", "serve", "--data-dir", str(runtime), "--config", str(self.path)]), \
             patch.object(Deployment, "verify_tls"), patch("attendance_app.api.create_app", return_value=object()), \
             patch("uvicorn.run") as run, redirect_stdout(StringIO()):
            main()
        self.assertFalse(run.call_args.kwargs["proxy_headers"])
        self.assertEqual(run.call_args.kwargs["workers"], 1)
        self.assertEqual(run.call_args.kwargs["ssl_keyfile"], deployment.tls_keyfile)
        self.assertEqual(run.call_args.kwargs["host"], "0.0.0.0")
        self.assertNotIn("forwarded_allow_ips", run.call_args.kwargs)


class LANTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="pi_lan_test_")
        self.addCleanup(self.tmp.cleanup)
        config = Deployment(bind_host="0.0.0.0", port=8443, allowed_hosts=("pbl6", "192.168.1.25"),
                            platform="raspberry_pi")
        self.app = create_app(Path(self.tmp.name), model_bundle=FakeModels(), deployment=config)
        self.local = TestClient(self.app, base_url="https://127.0.0.1:8443", client=("127.0.0.1", 1234))
        self.local.__enter__()
        self.addCleanup(self.local.__exit__, None, None, None)
        self.remote = TestClient(self.app, base_url="https://pbl6:8443", client=("192.168.1.20", 4567))
        self.addCleanup(self.remote.close)
        self.local_csrf = self.local.get("/api/session").json()["csrf_token"]
        self.remote_csrf = self.remote.get("/api/session").json()["csrf_token"]

    def test_remote_can_use_portal_but_not_spoof_local_pairing(self):
        token = self.app.state.device.issue_pairing()
        headers = {"x-csrf-token": self.remote_csrf, "origin": "https://pbl6:8443",
                   "x-forwarded-for": "127.0.0.1", "x-real-ip": "127.0.0.1",
                   "forwarded": "for=127.0.0.1;proto=https;host=localhost"}
        response = self.remote.post("/api/kiosk/pair", json={"token": token}, headers=headers)
        self.assertEqual(response.status_code, 403)
        response = self.local.post("/api/kiosk/pair", json={"token": token},
                                   headers={"x-csrf-token": self.local_csrf})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertIn("Secure", response.headers["set-cookie"])
        self.assertFalse(self.local.get("/api/kiosk/status").json()["camera_enabled"])
        self.assertEqual(self.remote.get("/api/health").json()["stage"], PI_STAGE)

    def test_remote_device_cookie_cannot_control_camera_or_start_session(self):
        token = self.app.state.device.pair(self.app.state.device.issue_pairing())
        self.remote.cookies.set(DEVICE_COOKIE, token, path="/api/kiosk")
        self.assertEqual(self.remote.get("/api/kiosk/status").status_code, 403)
        self.assertEqual(self.remote.get("/api/kiosk/preview.jpg").status_code, 403)
        for path, data in (("camera", {"enabled": True}), ("start", {"direction": "IN"}), ("cancel", {})):
            response = self.remote.post("/api/kiosk/" + path, json=data,
                                        headers={"x-csrf-token": self.remote_csrf, "x-forwarded-for": "127.0.0.1"})
            self.assertEqual(response.status_code, 403, response.text)

    def test_secure_sessions_host_allowlist_and_csrf_origin(self):
        self.assertTrue(any(cookie.secure for cookie in self.remote.cookies.jar if cookie.name == COOKIE))
        self.assertEqual(self.remote.get("/api/health", headers={"host": "evil.example"}).status_code, 400)
        for origin in ("https://evil.example", "http://pbl6:8443"):
            response = self.remote.post("/api/logout", json={},
                                        headers={"x-csrf-token": self.remote_csrf, "origin": origin})
            self.assertEqual(response.status_code, 403)
        self.assertEqual(self.remote.get("/private/legacy_gallery.json").status_code, 404)
        self.assertEqual(self.remote.get("/tls/server.key").status_code, 404)
        self.assertEqual(self.remote.get("/api/admin/employees").status_code, 401)


if __name__ == "__main__":
    unittest.main()
