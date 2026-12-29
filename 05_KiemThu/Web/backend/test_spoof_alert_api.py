"""HTTP regressions for admin warnings; synthetic frames and a temporary DB."""
from datetime import datetime, timedelta, timezone
import io
import json
import math
from pathlib import Path
import sqlite3
import tempfile
import unittest

from fastapi.testclient import TestClient
from PIL import Image

from attendance_app.api import create_app
from attendance_app.kiosk import KioskRecorder


class ValidEnrollment:
    def validate_snapshot_in_transaction(self, db, snapshot, account_id=None):
        return account_id in snapshot["identities"]


class SpoofAlertAPITests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="spoof_alert_api_")
        self.now = datetime.fromisoformat("2026-10-26T09:00:00+07:00")
        self.app = create_app(Path(self.temp.name), clock=lambda: self.now)
        self.store = self.app.state.store
        self.engine = self.app.state.engine
        self.alerts = self.app.state.kiosk.alerts
        self.alerts.now = lambda: self.now
        dept = self.store.add_department("IT", "fixture")
        self.person = self.store.create_account("person", "Người đã chấm", "fixture-person-123", dept["id"])
        self.other = self.store.create_account("other", "Mặt cần xem lại", "fixture-other-123", dept["id"])
        self.admin = self.store.create_account("admin", "Quản trị", "fixture-admin-123", role="admin")
        self.engine.set_schedule("2026-10-26", [dict(name="Sáng", in_open="08:00:00",
            in_close="09:15:00", work_start="09:00:00", work_end="10:00:00",
            out_open="09:00:00", out_close="10:15:00")])
        snapshot = {"version": 1, "generation": 1, "identities": {self.person["id"]: [1.0]}}
        self.recorder = KioskRecorder(self.store, self.engine, ValidEnrollment(), snapshot)
        output = io.BytesIO()
        Image.new("RGB", (64, 64), "gray").save(output, format="JPEG")
        self.image = output.getvalue()
        self.client = TestClient(self.app)
        self.client.__enter__()
        self.csrf = self.client.get("/api/session").json()["csrf_token"]

    def tearDown(self):
        self.client.__exit__(None, None, None)
        self.temp.cleanup()

    def login(self, admin=True):
        result = self.send("POST", "/api/login", dict(username="admin" if admin else "person",
                          password="fixture-admin-123" if admin else "fixture-person-123"))
        self.assertEqual(result.status_code, 200, result.text)
        self.csrf = result.json()["csrf_token"]

    def send(self, method, path, body):
        return self.client.request(method, path, json=body, headers={"X-CSRF-Token": self.csrf})

    def low(self, session="session-1", **changes):
        args = dict(session_id=session, track_id=2, identity=self.other["id"], frame_id=1,
                    captured_at=self.now.isoformat(), pad_score=0.001, repeated=False, jpeg=self.image)
        args.update(changes)
        self.alerts.record(**args)

    def commit(self, session="session-1", direction="IN"):
        result = self.recorder.record(session_id=session, employee_id=self.person["id"], direction=direction,
            observed_at_utc=self.now.astimezone(timezone.utc), profile_id="test-profile",
            evidence_jpeg=self.image, admission_check=lambda: True,
            evidence_summary={"track_id": 1, "frame_ids": [10, 11], "sample_count": 2})
        self.assertEqual(result["status"], "COMMITTED", result)
        return result

    def image_path(self, session="session-1"):
        with self.store.connect() as db:
            image_id = db.execute("SELECT image_id FROM spoof_alert_images WHERE session_id=?",
                                  (session,)).fetchone()[0]
        return f"/api/admin/spoof-alerts/{session}/images/{image_id}"

    @staticmethod
    def review_body(**changes):
        return dict(reviewed=True, note="Đã xem ảnh", revision=1, **changes)

    def test_standalone_policy2_permission_day_review_and_expiry(self):
        self.low(session="legacy")
        start = datetime.fromisoformat("2026-10-27T00:00:00+07:00")
        self.alerts.record_batch([dict(session_id="without-event", track_id=2,
            identity=self.person["id"], frame_id=i, captured_at=start+timedelta(seconds=i*.6),
            pad_score=.0001, repeated=i == 4, jpeg=self.image if i == 4 else None)
            for i in range(5)])
        path = "/api/admin/spoof-alerts"
        image = self.image_path("without-event")
        for actor, code in ((None,401), (False,403)):
            if actor is not None:
                self.login(actor)
            for url in (path, image):
                self.assertEqual(self.client.get(url).status_code, code)
            self.assertEqual(self.send("PATCH", path+"/without-event", self.review_body()).status_code, code)
        self.login()
        self.assertEqual(self.client.get(path+"?day=2026-10-26").json()["total"],0)
        page = self.client.get(path+"?day=2026-10-27").json()
        self.assertEqual(page["total"],1)
        alert, = page["alerts"]
        self.assertEqual(alert["committed_events"],[])
        self.assertEqual(alert["level"],"repeated")
        self.assertEqual(self.client.get(image).content,self.image)
        self.assertEqual(self.client.get(self.image_path("legacy")).status_code,404)
        body = {**self.review_body(), "revision": alert["revision"]}
        self.assertEqual(self.send("PATCH", path+"/without-event", body).status_code,200)
        self.assertTrue(self.alerts.get("without-event")["reviewed"])
        self.assertEqual(self.send("PATCH", path+"/without-event", body).status_code,409)
        self.now = start + timedelta(days=31)
        self.assertEqual(self.client.get(image).status_code,404)

    def test_anonymous_and_employee_cannot_read_or_review_even_own_session(self):
        self.low(identity=self.person["id"])
        self.commit()
        for authorized, expected in ((False, 401), (True, 403)):
            if authorized:
                self.login(admin=False)
            for path in ("/api/admin/spoof-alerts", self.image_path()):
                response = self.client.get(path)
                self.assertEqual(response.status_code, expected, response.text)
                self.assertEqual(response.headers["cache-control"], "no-store")
            result = self.send("PATCH", "/api/admin/spoof-alerts/session-1", self.review_body())
            self.assertEqual(result.status_code, expected)
        self.assertFalse(self.alerts.get("session-1")["reviewed"])

    def test_real_recorder_commit_exposes_pending_warning_and_image(self):
        self.login()
        self.low()
        self.assertEqual(self.client.get("/api/admin/spoof-alerts").json()["total"], 0)
        self.assertEqual(self.client.get(self.image_path()).status_code, 404)
        self.assertEqual(self.send("PATCH", "/api/admin/spoof-alerts/session-1",
                                  self.review_body()).status_code, 404)
        saved = self.commit()
        response = self.client.get("/api/admin/spoof-alerts")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["cache-control"], "no-store")
        alert = response.json()["alerts"][0]
        self.assertEqual(alert["committed_events"][0]["event_id"], saved["event_id"])
        self.assertEqual(alert["committed_events"][0]["display_name"], "Người đã chấm")
        self.assertEqual(alert["tracks"][0]["display_name"], "Mặt cần xem lại")
        image = self.client.get(alert["images"][0]["url"])
        self.assertEqual(image.status_code, 200)
        self.assertEqual(image.content, self.image)
        self.assertEqual(image.headers["content-type"], "image/jpeg")
        self.assertEqual(image.headers["cache-control"], "no-store")

    def test_removing_one_shift_purges_only_its_pay_and_private_images(self):
        self.login()
        # The evidence reader checks the wall clock for image expiry.
        self.now = datetime.now(self.now.tzinfo).replace(hour=9, minute=0, second=0, microsecond=0)
        day = self.now.date().isoformat()
        morning = dict(name="Sáng", in_open="09:00:00", in_close="09:01:00",
                       work_start="09:00:00", work_end="09:05:00",
                       out_open="09:04:00", out_close="09:05:00")
        afternoon = dict(name="Chiều", in_open="13:00:00", in_close="13:01:00",
                         work_start="13:00:00", work_end="13:05:00",
                         out_open="13:04:00", out_close="13:05:00")
        schedule = self.engine.set_schedule(day, [morning, afternoon])
        self.low("drop-in")
        drop_in = self.commit("drop-in")["event_id"]
        drop_warning = self.image_path("drop-in")
        self.assertEqual(self.send("PATCH", "/api/admin/spoof-alerts/drop-in",
                                   self.review_body()).status_code, 200)
        self.now += timedelta(minutes=5)
        drop_out = self.commit("drop-out", "OUT")["event_id"]

        self.now = self.now.replace(hour=13, minute=0)
        self.low("keep-in")
        keep_in = self.commit("keep-in")["event_id"]
        keep_warning = self.image_path("keep-in")
        self.now += timedelta(minutes=5)
        keep_out = self.commit("keep-out", "OUT")["event_id"]

        self.now = (self.now + timedelta(days=1)).replace(hour=9, minute=0)
        tomorrow = self.now.date().isoformat()
        self.engine.set_schedule(tomorrow, [morning])
        self.low("keep-other-day")
        other_day = self.commit("keep-other-day")["event_id"]
        self.assertEqual(self.engine.summary(self.person["id"], day)["credit"], 2)
        for event_id in (drop_in, drop_out, keep_in, keep_out, other_day):
            self.assertEqual(self.client.get(f"/api/evidence/{event_id}").content, self.image)
        self.assertEqual(self.client.get(drop_warning).content, self.image)

        payload = dict(day=day, shifts=[afternoon], shift_origins=[afternoon["name"]],
                       expected_version=schedule["version"])
        stale = self.send("PUT", "/api/admin/schedule", dict(payload, expected_version=0))
        self.assertEqual(stale.status_code, 409)
        self.assertEqual(self.client.get(drop_warning).content, self.image)
        saved = self.send("PUT", "/api/admin/schedule", payload)
        self.assertEqual(saved.status_code, 200, saved.text)

        alerts = self.client.get(f"/api/admin/spoof-alerts?day={day}").json()
        self.assertEqual([a["session_id"] for a in alerts["alerts"]], ["keep-in"])
        self.assertEqual(self.client.get(drop_warning).status_code, 404)
        self.assertEqual(self.client.get(keep_warning).content, self.image)
        self.assertEqual(self.client.get(f"/api/admin/spoof-alerts?day={tomorrow}").json()["total"], 1)
        with self.store.connect() as db:
            for table in ("spoof_alerts", "spoof_alert_observations", "spoof_alert_images"):
                self.assertIsNone(db.execute(f"SELECT 1 FROM {table} WHERE session_id='drop-in'").fetchone())
            self.assertEqual(db.execute("SELECT count(*) FROM kiosk_evidence WHERE event_id IN (?,?)",
                                        (drop_in, drop_out)).fetchone()[0], 0)
        details = self.client.get(f"/api/admin/dashboard-details?day={day}").json()
        self.assertEqual([p["evidence_event_id"] for p in details["checked_out"]], [keep_out])
        for admin in (True, False):
            if not admin:
                self.login(admin=False)
            report = self.client.get(f"/api/attendance?day={day}&employee_id={self.person['id']}").json()
            self.assertEqual([p["shift_name"] for p in report["periods"]], ["Chiều"])
            self.assertEqual([e["event_id"] for e in report["events"]], [keep_in, keep_out])
            self.assertEqual(report["summary"]["credit"], 1)
            self.assertTrue(report["summary"]["finalized"])
            person = next(p for p in self.client.get(f"/api/dashboard?day={day}").json()["employees"]
                          if p["id"] == self.person["id"])
            self.assertEqual(person["credit"], 1)
            for event_id in (drop_in, drop_out):
                self.assertEqual(self.client.get(f"/api/evidence/{event_id}").status_code, 404)
            for event_id in (keep_in, keep_out, other_day):
                self.assertEqual(self.client.get(f"/api/evidence/{event_id}").content, self.image)

    def test_admin_day_pagination_validation_and_storage_status(self):
        self.login()
        self.low()
        self.commit()
        self.now += timedelta(minutes=1)
        self.low("session-2", repeated=True)
        self.commit("session-2", "OUT")
        result = self.client.get("/api/admin/spoof-alerts?day=2026-10-26&limit=1").json()
        self.assertEqual(result["total"], 2)
        self.assertEqual(result["alerts"][0]["session_id"], "session-2")
        self.assertEqual(result["alerts"][0]["level"], "repeated")
        self.assertFalse(result["storage_pending"])
        self.assertEqual(self.client.get("/api/admin/spoof-alerts?offset=1&limit=1").json()["alerts"][0]
                         ["session_id"], "session-1")
        self.assertEqual(self.client.get("/api/admin/spoof-alerts?day=2026-10-25").json()["total"], 0)
        for query, code in (("day=bad", 400), ("offset=-1", 400), ("limit=0", 400),
                            ("limit=101", 400), ("limit=abc", 422)):
            self.assertEqual(self.client.get("/api/admin/spoof-alerts?" + query).status_code, code, query)

    def test_shared_kiosk_session_keeps_alert_for_remaining_shift(self):
        self.login()
        day = self.now.date().isoformat()
        morning = self.engine.get_schedule(day)["shifts"][0]
        afternoon = dict(name="Chiều", in_open="13:00:00", in_close="13:01:00",
                         work_start="13:00:00", work_end="13:05:00",
                         out_open="13:04:00", out_close="13:05:00")
        schedule = self.engine.set_schedule(day, [morning, afternoon])
        drop = self.commit("mixed")["event_id"]
        self.now = self.now.replace(hour=10)
        self.commit("morning-end", "OUT")
        self.now = self.now.replace(hour=13)
        self.commit("afternoon-start")
        self.now += timedelta(minutes=5)
        self.low("mixed")
        keep = self.commit("mixed", "OUT")["event_id"]
        kept_image = self.image_path("mixed")
        saved = self.send("PUT", "/api/admin/schedule", dict(
            day=day, shifts=[afternoon], shift_origins=["Chiều"], expected_version=schedule["version"]))
        self.assertEqual(saved.status_code, 200, saved.text)
        alerts = self.client.get(f"/api/admin/spoof-alerts?day={day}").json()["alerts"]
        self.assertEqual([a["session_id"] for a in alerts], ["mixed"])
        self.assertEqual([e["event_id"] for e in alerts[0]["committed_events"]], [keep])
        self.assertEqual(self.client.get(kept_image).content, self.image)
        self.assertEqual(self.client.get(f"/api/evidence/{drop}").status_code, 404)

    def test_failure_during_shift_purge_rolls_back_schedule_evidence_and_warnings(self):
        self.login()
        self.low("all-or-nothing")
        event_id = self.commit("all-or-nothing")["event_id"]
        warning_image = self.image_path("all-or-nothing")
        day = self.now.date().isoformat()
        before = self.engine.get_schedule(day)
        with self.store.connect() as db:
            db.execute("""CREATE TRIGGER abort_shift_delete BEFORE DELETE ON attendance_periods
                          BEGIN SELECT RAISE(ABORT, 'test rollback'); END""")
        with self.assertRaisesRegex(sqlite3.IntegrityError, "test rollback"):
            self.engine.set_schedule(day, [], expected_version=before["version"])
        self.assertEqual(self.engine.get_schedule(day), before)
        self.assertEqual([e["event_id"] for e in self.engine.list_events()], [event_id])
        self.assertEqual(self.client.get(warning_image).content, self.image)
        with self.store.connect() as db:
            evidence = db.execute("SELECT jpeg FROM kiosk_evidence WHERE event_id=?", (event_id,)).fetchone()
        self.assertEqual(evidence["jpeg"], self.image)

    def test_strict_warning_boundary_visible_to_admin_does_not_change_committed_event(self):
        self.login()
        saved=self.commit()
        with self.store.connect() as db:
            before=[dict(r) for r in db.execute("SELECT * FROM attendance_events")]
        for score in (.002,.1):
            with self.assertRaises(ValueError):
                self.low(pad_score=score)
        self.assertEqual(self.client.get("/api/admin/spoof-alerts").json()["total"],0)
        score=math.nextafter(.002,0)
        self.low(pad_score=score)
        result=self.client.get("/api/admin/spoof-alerts").json()
        self.assertEqual(result["total"],1)
        self.assertEqual(result["alerts"][0]["tracks"][0]["min_pad"],score)
        self.assertEqual(result["alerts"][0]["committed_events"][0]["event_id"],saved["event_id"])
        with self.store.connect() as db:
            self.assertEqual([dict(r) for r in db.execute("SELECT * FROM attendance_events")],before)

    def test_review_csrf_origin_strict_types_and_unknown_fields(self):
        self.login()
        self.low()
        self.commit()
        path = "/api/admin/spoof-alerts/session-1"
        self.assertEqual(self.client.patch(path, json=self.review_body()).status_code, 403)
        self.assertEqual(self.client.patch(path, json=self.review_body(), headers={
            "X-CSRF-Token": self.csrf, "Origin": "https://evil.invalid"}).status_code, 403)
        for change in ({"reviewed": "true"}, {"reviewed": 1}, {"revision": "1"},
                       {"revision": True}, {"note": "x" * 2001}, {"role": "admin"}):
            body = self.review_body()
            body.update(change)
            self.assertEqual(self.send("PATCH", path, body).status_code, 422, change.keys())
        self.assertFalse(self.alerts.get("session-1")["reviewed"])

    def test_review_audit_conflict_and_new_low_preserve_attendance(self):
        self.login()
        self.low()
        self.commit()
        with self.store.connect() as db:
            before = [dict(r) for r in db.execute("SELECT * FROM attendance_events")]
            periods = [dict(r) for r in db.execute("SELECT * FROM attendance_periods")]
        path = "/api/admin/spoof-alerts/session-1"
        result = self.send("PATCH", path, self.review_body())
        self.assertEqual(result.status_code, 200, result.text)
        alert = result.json()["alert"]
        self.assertTrue(alert["reviewed"])
        self.assertEqual(alert["note"], "Đã xem ảnh")
        self.assertEqual(alert["reviewed_by_name"], "Quản trị")
        self.assertEqual(self.send("PATCH", path, self.review_body()).status_code, 409)
        self.low(frame_id=2)
        changed = self.client.get("/api/admin/spoof-alerts").json()["alerts"][0]
        self.assertFalse(changed["reviewed"])
        self.assertEqual(changed["note"], "Đã xem ảnh")
        with self.store.connect() as db:
            self.assertEqual([dict(r) for r in db.execute("SELECT * FROM attendance_events")], before)
            self.assertEqual([dict(r) for r in db.execute("SELECT * FROM attendance_periods")], periods)
            audit = db.execute("SELECT * FROM account_audit WHERE action='spoof_alert_reviewed'").fetchall()
        self.assertEqual(len(audit), 1)
        self.assertEqual(audit[0]["actor"], self.admin["id"])
        self.assertEqual(json.loads(audit[0]["detail"])["after"]["note"], "Đã xem ảnh")

    def test_expired_images_404_without_losing_warning_and_cross_session_image_404(self):
        self.login()
        self.low()
        self.commit()
        image_path = self.image_path()
        self.assertEqual(self.client.get(image_path.replace("session-1", "wrong-session")).status_code, 404)
        self.now += timedelta(days=30)
        result = self.client.get(image_path)
        self.assertEqual(result.status_code, 404)
        self.assertEqual(result.headers["cache-control"], "no-store")
        alert = self.client.get("/api/admin/spoof-alerts").json()["alerts"][0]
        self.assertFalse(alert["images"][0]["available"])
        self.assertEqual(alert["low_frame_count"], 1)
        self.assertEqual(len(alert["committed_events"]), 1)


if __name__ == "__main__":
    unittest.main()
