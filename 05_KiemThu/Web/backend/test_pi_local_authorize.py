"""Pi-local device authorization contracts; no network, camera, or real data.

TestClient supplies the real ASGI peer and scheme separately from untrusted
headers. These tests check that boundary, not a TLS handshake or Pi hardware.
"""
from dataclasses import replace
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from attendance_app.api import COOKIE, create_app
from attendance_app.deployment import Deployment
from attendance_app.device import DEVICE_COOKIE, DeviceAuth, digest
from attendance_app.store import Store


LOCAL_URL = "https://127.0.0.1:8443"
AUTHORIZE = "/api/kiosk/local-authorize"
LIFETIME = 8 * 3600
PI_TLS = Deployment(
    bind_host="0.0.0.0", port=8443, allowed_hosts=("pbl6", "192.168.1.25"),
    tls_certfile="synthetic-server.crt", tls_keyfile="synthetic-server.key",
    tls_ca_file="synthetic-ca.crt", platform="raspberry_pi",
)


class NoInferenceModels:
    def extract(self, data):
        raise AssertionError("Device authorization must not extract face data")

    def pipeline(self, snapshot, threshold):
        raise AssertionError("Device authorization must not load inference models")


class LocalDeviceCredentialTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="pi_local_device_")
        self.addCleanup(self.temp.cleanup)
        self.store = Store(Path(self.temp.name) / "attendance.sqlite3")
        self.auth = DeviceAuth(self.store)

    def rows(self):
        with self.store.connect() as db:
            return dict(db.execute("SELECT token_hash, expires FROM kiosk_devices"))

    def test_new_credential_is_hashed_with_eight_hour_expiry(self):
        with patch("attendance_app.device.time.time", return_value=1000):
            token = self.auth.authorize_local()
            self.assertTrue(self.auth.valid(token))
        self.assertEqual(self.rows(), {digest(token): 1000 + LIFETIME})
        self.assertNotIn(token, self.rows())

    def test_valid_cookie_is_reused_extended_and_other_credentials_survive(self):
        with patch("attendance_app.device.time.time", return_value=1000):
            token = self.auth.authorize_local()
            other = self.auth.authorize_local()
        with patch("attendance_app.device.time.time", return_value=2000), \
                patch("attendance_app.device.secrets.token_urlsafe") as mint:
            self.assertEqual(self.auth.authorize_local(token), token)
            self.assertTrue(self.auth.valid(token))
            self.assertTrue(self.auth.valid(other))
            mint.assert_not_called()
        self.assertEqual(self.rows(), {
            digest(token): 2000 + LIFETIME, digest(other): 1000 + LIFETIME,
        })

    def test_expiry_boundary_mints_new_cookie_and_only_prunes_expired_rows(self):
        with patch("attendance_app.device.time.time", return_value=1000):
            expired = self.auth.authorize_local()
        with patch("attendance_app.device.time.time", return_value=2000):
            other = self.auth.authorize_local()
        now = 1000 + LIFETIME
        with patch("attendance_app.device.time.time", return_value=now):
            self.assertFalse(self.auth.valid(expired))
            fresh = self.auth.authorize_local(expired)
            self.assertNotEqual(fresh, expired)
            self.assertTrue(self.auth.valid(fresh))
            self.assertTrue(self.auth.valid(other))
        self.assertEqual(self.rows(), {
            digest(fresh): now + LIFETIME, digest(other): 2000 + LIFETIME,
        })

    def test_cleared_invalid_or_unknown_cookie_mints_without_revoking_existing(self):
        with patch("attendance_app.device.time.time", return_value=1000):
            existing = self.auth.authorize_local()
            for supplied in (None, "", "too-short", "x" * 101, 42, "unknown" * 5):
                with self.subTest(cookie=supplied):
                    fresh = self.auth.authorize_local(supplied)
                    self.assertNotEqual(fresh, supplied)
                    self.assertTrue(self.auth.valid(fresh))
                    self.assertTrue(self.auth.valid(existing))
        self.assertEqual(len(self.rows()), 7)

    def test_local_authorization_does_not_consume_pending_pairing_code(self):
        with patch("attendance_app.device.time.time", return_value=1000):
            pairing = self.auth.issue_pairing()
            self.auth.authorize_local()
        with self.store.connect() as db:
            rows = [tuple(row) for row in db.execute("SELECT token_hash, expires FROM kiosk_pairing")]
        self.assertEqual(rows, [(digest(pairing), 1300)])


class PiLocalAuthorizeAPITests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="pi_local_authorize_api_")
        self.addCleanup(self.temp.cleanup)
        self.app_count = 0
        self.app, self.local = self.new_app(PI_TLS)
        self.csrf = self.local.get("/api/session").json()["csrf_token"]

    def new_app(self, deployment):
        self.app_count += 1
        app = create_app(
            Path(self.temp.name) / str(self.app_count),
            model_bundle=NoInferenceModels(), deployment=deployment,
        )
        client = TestClient(app, base_url=LOCAL_URL, client=("127.0.0.1", 1234))
        client.__enter__()
        self.addCleanup(client.__exit__, None, None, None)
        return app, client

    def client(self, base_url=LOCAL_URL, peer=("127.0.0.1", 1234)):
        client = TestClient(self.app, base_url=base_url, client=peer)
        self.addCleanup(client.close)
        return client

    def authorize(self, client=None, csrf=None, **headers):
        return (client or self.local).post(AUTHORIZE, headers={
            "origin": LOCAL_URL, "x-csrf-token": self.csrf if csrf is None else csrf,
            **headers,
        })

    def assert_denied(self, client, headers, app=None):
        app = app or self.app
        with patch.object(app.state.device, "authorize_local", wraps=app.state.device.authorize_local) as authorize:
            response = client.post(AUTHORIZE, headers=headers)
        self.assertEqual(response.status_code, 403, response.text)
        authorize.assert_not_called()
        self.assertNotIn(DEVICE_COOKIE + "=", response.headers.get("set-cookie", ""))

    def test_anonymous_pi_https_loopback_receives_secure_scoped_device_cookie(self):
        self.assertIsNone(self.local.get("/api/session").json()["user"])
        self.assertEqual(self.local.get("/api/kiosk/status").status_code, 403)
        response = self.authorize()
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json(), {"ok": True})
        token = self.local.cookies.get(DEVICE_COOKIE)
        self.assertTrue(self.app.state.device.valid(token))
        self.assertNotIn(token, response.text)
        cookie = response.headers["set-cookie"]
        for attribute in ("HttpOnly", "Secure", "SameSite=strict", "Path=/api/kiosk", "Max-Age=28800"):
            self.assertIn(attribute, cookie)
        status = self.local.get("/api/kiosk/status")
        self.assertEqual(status.status_code, 200, status.text)
        self.assertFalse(status.json()["camera_enabled"])

    def test_ipv6_loopback_peer_can_use_exact_configured_ipv4_host(self):
        client = self.client(peer=("::1", 4321))
        csrf = client.get("/api/session").json()["csrf_token"]
        self.assertTrue(client.get("/api/health").json()["local_kiosk_auto_authorize"])
        response = self.authorize(client, csrf)
        self.assertEqual(response.status_code, 200, response.text)

    def test_reauthorization_reuses_cookie_extends_expiry_and_keeps_other_browser(self):
        self.assertEqual(self.authorize().status_code, 200)
        original = self.local.cookies.get(DEVICE_COOKIE)
        other_client = self.client()
        csrf = other_client.get("/api/session").json()["csrf_token"]
        self.assertEqual(self.authorize(other_client, csrf).status_code, 200)
        other = other_client.cookies.get(DEVICE_COOKIE)
        self.assertNotEqual(original, other)
        previous_expiry = time.time() + 60
        with self.app.state.store.connect() as db:
            db.execute("UPDATE kiosk_devices SET expires=? WHERE token_hash=?", (previous_expiry, digest(original)))
        self.assertEqual(self.authorize().status_code, 200)
        self.assertEqual(self.local.cookies.get(DEVICE_COOKIE), original)
        with self.app.state.store.connect() as db:
            refreshed = db.execute("SELECT expires FROM kiosk_devices WHERE token_hash=?", (digest(original),)).fetchone()[0]
        self.assertGreater(refreshed, previous_expiry)
        self.assertEqual(other_client.get("/api/kiosk/status").status_code, 200)

    def test_expired_device_cookie_is_replaced_and_camera_stays_off(self):
        self.assertEqual(self.authorize().status_code, 200)
        expired = self.local.cookies.get(DEVICE_COOKIE)
        with self.app.state.store.connect() as db:
            db.execute("UPDATE kiosk_devices SET expires=0 WHERE token_hash=?", (digest(expired),))
        self.assertEqual(self.local.get("/api/kiosk/status").status_code, 403)
        self.assertEqual(self.authorize().status_code, 200)
        self.assertNotEqual(self.local.cookies.get(DEVICE_COOKIE), expired)
        self.assertFalse(self.app.state.device.valid(expired))
        self.assertFalse(self.local.get("/api/kiosk/status").json()["camera_enabled"])

    def test_lan_peer_cannot_spoof_loopback_using_any_forwarded_header(self):
        spoofed = {
            "origin": LOCAL_URL, "host": "127.0.0.1:8443",
            "x-forwarded-for": "127.0.0.1", "x-real-ip": "127.0.0.1",
            "x-forwarded-proto": "https", "x-forwarded-host": "127.0.0.1:8443",
            "forwarded": "for=127.0.0.1;proto=https;host=127.0.0.1:8443",
        }
        for peer in ("192.168.1.20", "10.0.0.2", "::ffff:127.0.0.1", "localhost"):
            with self.subTest(peer=peer):
                client = self.client(peer=(peer, 5678))
                csrf = client.get("/api/session").json()["csrf_token"]
                self.assertFalse(client.get("/api/health", headers=spoofed).json()["local_kiosk_auto_authorize"])
                self.assert_denied(client, {**spoofed, "x-csrf-token": csrf})

    def test_http_cannot_be_upgraded_by_forwarded_tls_headers(self):
        client = self.client(base_url="http://127.0.0.1:8443")
        csrf = client.get("/api/session").json()["csrf_token"]
        spoofed = {"x-forwarded-proto": "https", "forwarded": "for=127.0.0.1;proto=https"}
        self.assertFalse(client.get("/api/health", headers=spoofed).json()["local_kiosk_auto_authorize"])
        # Matching HTTP Origin passes the generic same-origin check, but cannot
        # satisfy the endpoint's actual HTTPS requirement.
        for origin in ("http://127.0.0.1:8443", LOCAL_URL):
            with self.subTest(origin=origin):
                self.assert_denied(client, {**spoofed, "origin": origin, "x-csrf-token": csrf})

    def test_origin_is_required_and_must_exactly_equal_configured_local_url(self):
        for origin in (None, "", "null", LOCAL_URL + "/", LOCAL_URL + "/kiosk",
                       "https://localhost:8443", "https://127.0.0.1:8444", "http://127.0.0.1:8443"):
            with self.subTest(origin=origin):
                headers = {"x-csrf-token": self.csrf}
                if origin is not None:
                    headers["origin"] = origin
                self.assert_denied(self.local, headers)

    def test_host_and_port_must_exactly_match_configured_local_url(self):
        for host in ("localhost:8443", "pbl6:8443", "192.168.1.25:8443", "127.0.0.1", "127.0.0.1:8444"):
            with self.subTest(host=host):
                self.assertFalse(self.local.get("/api/health", headers={"host": host}).json()["local_kiosk_auto_authorize"])
                self.assert_denied(self.local, {
                    "host": host, "origin": "https://" + host, "x-csrf-token": self.csrf,
                })

    def test_csrf_requires_correct_token_and_its_session_cookie(self):
        for csrf in (None, "", "incorrect-csrf-token"):
            with self.subTest(csrf=csrf):
                headers = {"origin": LOCAL_URL}
                if csrf is not None:
                    headers["x-csrf-token"] = csrf
                self.assert_denied(self.local, headers)
        stranger = self.client()
        self.assert_denied(stranger, {"origin": LOCAL_URL, "x-csrf-token": self.csrf})
        stranger.get("/api/session")
        self.assertNotEqual(stranger.cookies.get(COOKIE), self.local.cookies.get(COOKIE))
        self.assert_denied(stranger, {"origin": LOCAL_URL, "x-csrf-token": self.csrf})

    def test_https_alone_does_not_enable_windows_or_pi_without_tls_config(self):
        for config in (replace(PI_TLS, platform="windows"),
                       replace(PI_TLS, tls_certfile=None, tls_keyfile=None, tls_ca_file=None)):
            with self.subTest(platform=config.platform, tls=bool(config.tls_certfile)):
                app, client = self.new_app(config)
                csrf = client.get("/api/session").json()["csrf_token"]
                self.assertFalse(client.get("/api/health").json()["local_kiosk_auto_authorize"])
                self.assert_denied(client, {"origin": LOCAL_URL, "x-csrf-token": csrf}, app)

    def test_health_reports_eligibility_without_issuing_a_device_credential(self):
        response = self.local.get("/api/health")
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["local_kiosk_auto_authorize"])
        self.assertFalse(response.json()["camera_enabled"])
        self.assertIsNone(self.local.cookies.get(DEVICE_COOKIE))
        with self.app.state.store.connect() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM kiosk_devices").fetchone()[0], 0)


if __name__ == "__main__":
    unittest.main()
