"""Preview concurrency/lifecycle regressions with an in-memory camera slot."""
from copy import deepcopy
from pathlib import Path
import os
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import cv2
import numpy as np

from attendance_app.attendance import AttendanceEngine
from attendance_app.kiosk import KioskService
from attendance_app.store import Store
from attendance_app.vendor.attendance_tracking.capture import make_packet


def wait_until(predicate, timeout=2):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(.005)
    return bool(predicate())


def preview_has_value(service, value):
    jpeg = service.preview()
    if not jpeg:
        return False
    decoded = cv2.imdecode(np.frombuffer(jpeg, np.uint8), 1)
    return abs(decoded.mean() - value) < 2


class LatestSlot:
    """read_latest is a broadcast, not a consuming queue (like real capture)."""
    def __init__(self):
        self.boot_id = "synthetic-preview-test"
        self.condition = threading.Condition()
        self.packet = None
        self.started = self.stopped = 0
        self.readers = set()
        self.error = False

    def start(self):
        self.started += 1

    def push(self, seq, value=50):
        with self.condition:
            self.packet = make_packet(self.boot_id, seq, time.monotonic(),
                                      np.full((48, 64, 3), value, dtype=np.uint8))
            self.condition.notify_all()

    def read_latest(self, last, timeout):
        with self.condition:
            self.readers.add(threading.current_thread().name)
            self.condition.wait_for(lambda: self.error or self.stopped or
                                    self.packet is not None and self.packet.frame_id > last, timeout)
            if self.error:
                raise RuntimeError("Synthetic disconnection")
            if self.stopped or self.packet is None or self.packet.frame_id <= last:
                return None
            return self.packet

    def stop(self):
        with self.condition:
            self.stopped += 1
            self.condition.notify_all()


class Owner:
    def __init__(self):
        self.acquired = self.released = 0

    def acquire(self):
        self.acquired += 1

    def release(self):
        self.released += 1


class PreviewWorkerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="preview_worker_")
        self.runtime = Path(self.temp.name)
        self.store = Store(self.runtime / "fixture.sqlite3")
        self.attendance = AttendanceEngine(self.store.path)
        self.camera, self.owner = LatestSlot(), Owner()
        self.factories = []
        self.service = None
        self.release_ai = threading.Event()

    def tearDown(self):
        self.release_ai.set()
        if self.service is not None:
            self.service.close()
        self.attendance.close()
        self.temp.cleanup()

    def make_service(self, smooth=True):
        snapshot = {"version": 1, "generation": 1, "identities": {}}
        enrollment = SimpleNamespace(activate_pending=lambda loader: {"status": "none"},
                                     active_snapshot=lambda: deepcopy(snapshot))
        models = SimpleNamespace(pipeline=lambda snapshot, threshold: object())

        def camera_factory(index):
            self.factories.append(index)
            return self.camera

        with patch.dict(os.environ, {"PBL6_SMOOTH_PREVIEW": "1" if smooth else "0"}):
            self.service = KioskService(self.store, self.attendance, enrollment, models,
                self.runtime, camera_factory=camera_factory, owner_factory=lambda: self.owner)
        return self.service

    def test_baseline_retains_default_polling_and_one_worker(self):
        service = self.make_service(False)
        status = service.start_camera()
        self.assertEqual(status["preview_mode"], "baseline_coupled")
        self.assertEqual(status["preview_poll_ms"], 500)
        self.assertIsNone(service._preview_thread)
        self.camera.push(1)
        self.assertTrue(wait_until(lambda: preview_has_value(service, 50)))
        self.assertTrue(service.preview().startswith(b"\xff\xd8"))
        self.assertEqual(self.camera.readers, {"web-tracking-ai"})

    def test_smooth_preview_survives_ai_lock_and_uses_one_camera(self):
        service = self.make_service()
        status = service.start_camera()
        ai_thread, preview_thread = service._thread, service._preview_thread
        self.assertEqual(status["preview_poll_ms"], 67)
        self.camera.push(1)
        self.assertTrue(wait_until(lambda: preview_has_value(service, 50)))
        response = []
        with service.lock:
            # AI is blocked by this lock; preview must advance independently.
            self.camera.push(2, 100)
            self.camera.push(20, 200)
            self.assertTrue(wait_until(lambda: preview_has_value(service, 200)))
            request = threading.Thread(target=lambda: response.append(service.preview()))
            request.start()
            request.join(.5)
            self.assertFalse(request.is_alive(), "preview HTTP path must not wait on AI lock")
        self.assertAlmostEqual(cv2.imdecode(np.frombuffer(response[0], np.uint8), 1).mean(), 200, delta=2)
        self.assertEqual(self.factories, [0])
        self.assertEqual(self.camera.started, 1)
        self.assertEqual(self.owner.acquired, 1)
        self.assertTrue(wait_until(lambda: self.camera.readers == {"web-tracking-ai", "web-tracking-preview"}))
        service.stop_camera()
        self.assertFalse(ai_thread.is_alive())
        self.assertFalse(preview_thread.is_alive())
        self.assertEqual(self.owner.released, 1)
        self.assertEqual(self.camera.stopped, 1)
        self.assertIsNone(service.preview())

    def test_ai_evidence_is_its_own_packet_while_preview_advances(self):
        service = self.make_service()
        service.start_camera()
        service.start_session("IN")
        entered = threading.Event()
        evidence = []

        def process(packet):
            entered.set()
            self.release_ai.wait(2)
            evidence.append((packet.frame_id, packet.image.mean(),
                cv2.imdecode(np.frombuffer(service._vision.jpeg, np.uint8), 1).mean()))

        with service.lock:
            service._tracker_engine = SimpleNamespace(process=process, last_view=[])
        self.camera.push(1, 25)
        try:
            self.assertTrue(entered.wait(2))
            self.camera.push(9, 210)
            self.assertTrue(wait_until(lambda: preview_has_value(service, 210)))
            self.assertAlmostEqual(cv2.imdecode(np.frombuffer(service.preview(), np.uint8), 1).mean(), 210, delta=2)
        finally:
            self.release_ai.set()
        self.assertTrue(wait_until(lambda: bool(evidence)))
        self.assertEqual(evidence[0][0], 1)
        self.assertAlmostEqual(evidence[0][1], 25, delta=2)
        self.assertAlmostEqual(evidence[0][2], 25, delta=2)

    def test_preview_is_rate_limited_and_reads_reuse_the_latest_jpeg(self):
        service = self.make_service()
        published = []
        publish = service._publish_preview

        def record(*args, **kwargs):
            published.append(time.monotonic())
            return publish(*args, **kwargs)

        with patch.object(service, "_publish_preview", side_effect=record):
            service.start_camera()
            for seq in range(1, 51):
                self.camera.push(seq, seq * 4)
                time.sleep(.005)
            self.assertTrue(wait_until(lambda: preview_has_value(service, 200)))
            self.assertEqual(service.preview(), service.preview())
            service.stop_camera()
        self.assertGreaterEqual(len(published), 2)
        self.assertLess(len(published), 20)
        for before, after in zip(published, published[1:]):
            self.assertGreaterEqual(after - before, .05)

    def test_camera_failure_joins_preview_and_releases_owner(self):
        service = self.make_service()
        service.start_camera()
        ai_thread, preview_thread = service._thread, service._preview_thread
        with self.camera.condition:
            self.camera.error = True
            self.camera.condition.notify_all()
        self.assertTrue(wait_until(lambda: not ai_thread.is_alive()))
        self.assertFalse(preview_thread.is_alive())
        self.assertEqual(service._camera_error, "CAMERA_OR_INFERENCE_FAILED")
        self.assertIsNone(service.preview())
        self.assertEqual(self.owner.released, 1)

    def test_preview_encode_failure_does_not_fail_ai_or_session(self):
        service = self.make_service()
        real_encode = cv2.imencode

        def encode(*args, **kwargs):
            if threading.current_thread().name == "web-tracking-preview":
                raise RuntimeError("Synthetic preview encoder failure")
            return real_encode(*args, **kwargs)

        with patch.object(cv2, "imencode", side_effect=encode):
            service.start_camera()
            self.camera.push(1)
            self.assertTrue(wait_until(lambda: service._preview_error is not None))
            self.assertTrue(service._thread.is_alive())
            self.assertIsNone(service._camera_error)
            self.assertTrue(service.status()["camera_enabled"])
        service.stop_camera()

    def test_thread_start_failure_stops_worker_and_returns_owner(self):
        service = self.make_service()
        real_start = threading.Thread.start
        preview_threads = []

        def start(thread):
            if thread.name == "web-tracking-ai":
                raise RuntimeError("Synthetic thread startup failure")
            if thread.name == "web-tracking-preview":
                preview_threads.append(thread)
            return real_start(thread)

        with patch.object(threading.Thread, "start", start):
            with self.assertRaises(RuntimeError):
                service.start_camera()
        self.assertEqual(self.owner.released, 1)
        self.assertEqual(self.camera.stopped, 1)
        self.assertTrue(all(not t.is_alive() for t in preview_threads))
        self.assertIsNone(service._camera)
        self.assertIsNone(service._thread)
        self.assertIsNone(service._preview_thread)


if __name__ == "__main__":
    unittest.main()
