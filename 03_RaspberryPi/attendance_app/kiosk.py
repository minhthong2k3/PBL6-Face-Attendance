"""Explicit Windows/Pi kiosk: pinned AI, per-track decisions and atomic C2 writes.

No camera is opened by import, app startup, gallery activation, or page viewing.
The legacy session remains available alongside the opt-in early-track mode. This adapter stores
full-frame evidence with the new attendance event, not legacy face crops.
"""
from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timedelta, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import stat
import sys
import threading
import time

from .instance import _lock, _open_lock_file, _reject_link_path, _release_handle

from .vendor.attendance_tracking.engine import AttendanceEngine as TrackingEngine
from .vendor.attendance_tracking.evidence import EvidencePolicy
from .vendor.attendance_tracking.session import SessionController, SessionPolicy
from .vendor.attendance_tracking.tracker import LightweightTracker
from .spoof_alerts import SpoofAlertStore
from .spoof_observer import SpoofObserver


DEFAULT_PAD = 0.9978368878364564
ACTIVE_PHASES = {"COLLECTING", "FINALIZING", "DRAINING"}
_CAMERA_PLATFORM = sys.platform
_CAMERA_FRAME_TIMEOUT = 5.0


class WindowsSessionController(SessionController):
    """A soft PAD dip may retain votes, never authorize a new attendance write.

    The vendored evidence bank deliberately keeps recent positive observations
    through a short soft dip. For this adapter, the latest same-frame PAD must
    also pass at both candidate selection and the transactional admission check.
    """
    def __init__(self, *args, alert_observer=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.alert_observer = alert_observer

    def ingest(self, batch):
        accepted = super().ingest(batch)
        if accepted and self.alert_observer is not None:
            self.alert_observer.observe(batch, self._report)
        return accepted

    def _reset_evidence(self, reason):
        super()._reset_evidence(reason)
        if self.alert_observer is not None:
            # Invalid/stale batches break continuity just like a lost face.
            # A warning already qualified remains available for the session.
            self.alert_observer.reset_chains()

    def _finish_report(self):
        super()._finish_report()
        if self.alert_observer is not None:
            self.alert_observer.finish(self.session_id, self._report,
                completed=self.phase == "SUMMARY" and not self._cancelled)

    def _eligible_locked(self, track_id, identity, frame_id):
        candidate = super()._eligible_locked(track_id, identity, frame_id)
        if candidate is None or not candidate["latest"].pad_ok:
            return None
        return candidate


class CameraOwner:
    """Cooperating apps share a per-user OS lock; never infer ownership from PID.

    This does not force other camera apps to cooperate, and is not a substitute
    for closing them. A blocked driver retains the lock until it actually stops.
    """
    def __init__(self, directory=None):
        self.directory = Path(directory) if directory else None
        self.handle = None

    def acquire(self):
        if self.handle is not None:
            raise RuntimeError("Chủ camera này đã giữ khóa; không mở lại.")
        if _CAMERA_PLATFORM == "win32":
            directory = self.directory or Path(os.environ["LOCALAPPDATA"]) / "PBL6"
        elif _CAMERA_PLATFORM.startswith("linux"):
            directory = self.directory or Path.home() / ".local" / "state" / "pbl6"
        else:
            raise RuntimeError("Camera chỉ hỗ trợ Windows hoặc Linux/Pi4.")
        path = directory / "integration_camera_owner.lock"
        _reject_link_path(path)
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        _reject_link_path(path)
        if _CAMERA_PLATFORM.startswith("linux"):
            info = directory.stat()
            if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) & 0o077:
                raise RuntimeError("Thư mục khóa camera phải thuộc tài khoản chạy kiosk và có quyền 0700.")
        handle = _open_lock_file(path)
        try:
            _lock(handle)
        except OSError:
            handle.close()
            raise RuntimeError("Bản tracking khác đang giữ camera. Hãy dừng bản cũ; không xóa file khóa.") from None
        except BaseException:
            handle.close()
            raise
        self.handle = handle

    def release(self):
        handle, self.handle = self.handle, None
        if handle is not None:
            _release_handle(handle)


class FullFrameVision:
    """Keep all model gates; substitute the same frame only for stored evidence."""
    def __init__(self, pipeline):
        self.pipeline = pipeline
        self.jpeg = None

    def detect(self, frame):
        return self.pipeline.detect(frame)

    def analyze(self, frame, row):
        result = dict(self.pipeline.analyze(frame, row))
        if result.get("crop_jpeg"):
            result["crop_jpeg"] = self.jpeg
        return result

    def completed_geometry_ok(self, frame, row):
        from .vendor.attendance_tracking.vision import geometry_reasons
        return not geometry_reasons(frame, row, self.pipeline.min_face_size)


class KioskRecorder:
    """Trusted adapter. Neither identity nor evidence can be supplied by HTTP."""
    def __init__(self, store, attendance, enrollment, snapshot):
        self.store, self.attendance, self.enrollment = store, attendance, enrollment
        self.snapshot = deepcopy(snapshot)

    def wait_for_window(self, employee_id, direction, remaining):
        if direction == "AUTO":
            wait = self.attendance.window_wait(employee_id, direction, remaining)
            return wait[0] if wait else None
        return self.attendance.seconds_until_window(employee_id, direction, remaining) is not None

    def record(self, *, session_id, employee_id, direction, observed_at_utc,
               profile_id, evidence_jpeg, admission_check, evidence_summary):
        if (not isinstance(evidence_jpeg, bytes) or not evidence_jpeg.startswith(b"\xff\xd8")
                or not evidence_jpeg.endswith(b"\xff\xd9")
                or not 4 <= len(evidence_jpeg) <= 2 * 1024 * 1024):
            return {"status": "ERROR", "reason": "INVALID_EVIDENCE"}
        # A session/employee/direction has a stable key across duplicate calls.
        event_id = hashlib.sha256(f"kiosk-v1:{session_id}:{employee_id}:{direction}".encode()).hexdigest()
        summary = json.dumps(evidence_summary, ensure_ascii=False, allow_nan=False)
        if len(summary.encode()) > 32768:
            return {"status": "ERROR", "reason": "INVALID_SUMMARY"}
        denied = [None]

        def guard(db):
            account = db.execute("SELECT active,role FROM accounts WHERE id=?", (employee_id,)).fetchone()
            if not account or not account["active"] or account["role"] != "employee":
                denied[0] = "EMPLOYEE_DISABLED"
                return False
            if not self.enrollment.validate_snapshot_in_transaction(db, self.snapshot, employee_id):
                denied[0] = "GALLERY_REVOKED"
                return False
            if admission_check() is not True:
                denied[0] = "ADMISSION_DENIED"
                return False
            return True

        def save(db, result):
            admitted = datetime.fromisoformat(result["occurred_at"])
            db.execute("""INSERT INTO kiosk_evidence(event_id,employee_id,session_id,
                profile_id,gallery_version,observed_at,expires_at,jpeg,sha256,summary_json)
                VALUES (?,?,?,?,?,?,?,?,?,?)""",
                (event_id, employee_id, session_id, profile_id, self.snapshot["version"],
                 observed_at_utc.isoformat(), (admitted + timedelta(days=30)).isoformat(),
                 evidence_jpeg, hashlib.sha256(evidence_jpeg).hexdigest(), summary))

        try:
            result = self.attendance.record(event_id, employee_id, direction,
                                           admission_check=guard, on_accept=save)
        except Exception:
            # Never return database paths/SQL/biometric content through kiosk UI.
            return {"status": "ERROR", "reason": "STORAGE_ERROR"}
        if result["status"] == "accepted":
            return {"status": "COMMITTED", "event_id": event_id, "action": result["action"],
                    "reason": result["reason"], "occurred_at": result["occurred_at"], "mode": "DEMO"}
        if denied[0] == "ADMISSION_DENIED":
            return {"status": "REJECTED", "reason": "ADMISSION_DENIED"}
        # Ordinary business refusals are terminal for this face, not a fatal
        # storage rejection affecting other valid employees in the same frame.
        return {"status": denied[0] or result["reason"].upper(), "reason": denied[0] or result["reason"],
                "event_id": event_id, "mode": "DEMO"}


class KioskService:
    def __init__(self, store, attendance_engine, enrollment, model_bundle, runtime,
                 *, camera_factory=None, owner_factory=None, monotonic=time.monotonic):
        self.store, self.attendance = store, attendance_engine
        self.enrollment, self.models, self.runtime = enrollment, model_bundle, Path(runtime)
        self.lock = threading.RLock()
        self._preview_lock = threading.Lock()
        self._operation = threading.RLock()
        self._camera_factory, self._owner_factory = camera_factory, owner_factory or CameraOwner
        self.clock = monotonic
        self._camera = self._owner = self._thread = None
        self.smooth_preview = os.environ.get("PBL6_SMOOTH_PREVIEW", "0") == "1"
        self.early_tracks = os.environ.get("PBL6_EARLY_TRACKS", "0") == "1"
        self._preview_thread = None
        self._preview_error = None
        self._stop = threading.Event()
        self._session = self._tracker_engine = self._vision = None
        self._retired_report = None
        self._snapshot = None
        self._preview = None
        self._camera_error = None
        self._last_view = []
        self._loaded_pad = None
        with self.store.connect() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS kiosk_settings (
                    singleton INTEGER PRIMARY KEY CHECK(singleton=1), pad_threshold REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS kiosk_evidence (
                    event_id TEXT PRIMARY KEY REFERENCES attendance_events(event_id),
                    employee_id TEXT NOT NULL, session_id TEXT NOT NULL, profile_id TEXT NOT NULL,
                    gallery_version INTEGER NOT NULL, observed_at TEXT NOT NULL,
                    expires_at TEXT NOT NULL, jpeg BLOB, sha256 TEXT NOT NULL, summary_json TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS kiosk_evidence_expiry ON kiosk_evidence(expires_at);
            """)
            db.execute("INSERT OR IGNORE INTO kiosk_settings VALUES (1,?)", (DEFAULT_PAD,))
        self.alerts = SpoofAlertStore(store)
        self.alert_observer = SpoofObserver(self.alerts)

    def get_settings(self):
        with self.store.connect() as db:
            threshold = db.execute("SELECT pad_threshold FROM kiosk_settings WHERE singleton=1").fetchone()[0]
        return {"pad_threshold": threshold, "active_pad_threshold": self._loaded_pad,
                "min_face_size": 64, "policy": "rolling_2of5_v3", "required_samples": 2,
                "vote_limit": 5, "experimental": True, "accuracy_revalidated": False}

    def update_settings(self, pad_threshold, actor):
        if (type(pad_threshold) not in (int, float) or not math.isfinite(pad_threshold)
                or not 0.5 < pad_threshold <= 1):
            raise ValueError("Ngưỡng PAD phải lớn hơn 0,5 và không vượt quá 1.")
        with self.lock, self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            old = db.execute("SELECT pad_threshold FROM kiosk_settings WHERE singleton=1").fetchone()[0]
            db.execute("UPDATE kiosk_settings SET pad_threshold=? WHERE singleton=1", (float(pad_threshold),))
            db.execute("INSERT INTO account_audit(actor,action,detail) VALUES (?,?,?)",
                       (actor, "pad_threshold_changed", json.dumps({"old": old, "new": pad_threshold,
                            "effective": "next_session", "experimental": True})))
        return self.get_settings()

    def _busy(self):
        if self._session is None:
            return False
        active = self._session.status()["phase"] in ACTIVE_PHASES
        if not active and not self.alert_observer.storage_error:
            self.alert_observer.flush()
        return active

    def activate_idle(self):
        """Load a candidate while idle, then publish only an acknowledged generation."""
        with self.lock:
            if self._busy():
                return {"status": "busy"}
            threshold = self.get_settings()["pad_threshold"]
            outcome = self.enrollment.activate_pending(lambda snapshot: self.models.pipeline(snapshot, threshold))
            if outcome.get("status") == "activated":
                self._snapshot = outcome["snapshot"]
                self._vision = FullFrameVision(outcome["loaded"])
                self._loaded_pad = threshold
            else:
                current = self.enrollment.active_snapshot()
                if current is None:
                    self._snapshot = self._vision = None
                    return outcome
                if (self._snapshot is None or self._snapshot["version"] != current["version"]
                        or self._loaded_pad != threshold):
                    pipeline = self.models.pipeline(current, threshold)
                    # Revalidate after expensive loading. Do not publish a
                    # gallery which was revoked while OpenCV loaded models.
                    after = self.enrollment.active_snapshot()
                    if after is None or after["version"] != current["version"]:
                        self._snapshot = self._vision = None
                        return {"status": "superseded"}
                    self._snapshot, self._vision = current, FullFrameVision(pipeline)
                    self._loaded_pad = threshold
            return {"status": "ready" if self._vision else "not_ready",
                    "version": self._snapshot["version"] if self._snapshot else None,
                    "candidate_error": outcome.get("reason") if outcome.get("status") == "failed" else None}

    def _new_camera(self, index):
        if self._camera_factory:
            return self._camera_factory(index)
        from .vendor.attendance_tracking.capture import LatestFrameCamera
        if _CAMERA_PLATFORM == "win32":
            backend = "dshow"
        elif _CAMERA_PLATFORM.startswith("linux"):
            backend = "v4l2"
        else:
            raise RuntimeError("Camera chỉ hỗ trợ Windows hoặc Linux/Pi4.")
        return LatestFrameCamera(index=index, backend=backend, width=640, height=480)

    def invalidate_gallery(self, employee_id=None):
        """Release the controller's copied gallery and retain other people's results."""
        with self.lock:
            if self._session and self._busy():
                self._session.fail("GALLERY_REVOKED")
            if self._session:
                state = self._session.status()
                self._retired_report = {key: state.get(key) for key in (
                    "phase", "remaining_seconds", "session_id", "direction", "blocked_reason",
                    "elapsed_seconds", "ended_early", "session_report", "results")}
                self._session = None
            if employee_id is not None:
                if self._retired_report:
                    self._retired_report["session_report"] = [
                        row for row in self._retired_report["session_report"] if row["identity"] != employee_id]
                    self._retired_report["results"].pop(employee_id, None)
                self.alert_observer.discard_employee(employee_id)
            self._last_view = []
            self._clear_preview()
            self._snapshot = self._vision = self._tracker_engine = None

    def start_camera(self, index=0):
        if type(index) is not int or not 0 <= index <= 20:
            raise ValueError("Chỉ số camera phải là số nguyên từ 0 đến 20.")
        with self._operation:
            with self.lock:
                workers = (self._thread, self._preview_thread)
                if (self._camera is not None or self._owner is not None
                        or any(worker is not None and worker.is_alive() for worker in workers)):
                    raise ValueError("Camera đã mở hoặc chưa dừng hẳn. Không mở thêm chủ camera.")
                # A disconnect can end the workers without a separate stop_camera() call.
                self._thread = self._preview_thread = None
                self.activate_idle()
                if self._vision is None:
                    raise ValueError("Chưa có gallery đã nạp; hãy đăng ký ảnh trước.")
                self._owner = self._owner_factory()
                try:
                    self._owner.acquire()
                except Exception:
                    self._owner = None
                    raise
                try:
                    self._camera = self._new_camera(index)
                except Exception:
                    self._owner.release()
                    self._owner = None
                    self._camera_error = "CAMERA_OPEN_FAILED"
                    raise RuntimeError("Không khởi tạo được camera; khóa thiết bị đã được trả lại.") from None
                self._camera_error = None
                self._preview_error = None
                self._stop.clear()
            try:
                self._camera.start()
            except Exception:
                # stop() can time out: do not unlock while driver still owns it.
                try:
                    self._camera.stop()
                except Exception:
                    with self.lock:
                        self._camera_error = "CAMERA_DRIVER_STILL_OWNED"
                    raise RuntimeError("Driver camera chưa dừng. Đóng ứng dụng trước khi thử lại.") from None
                with self.lock:
                    self._camera = None
                    self._owner.release()
                    self._owner = None
                    self._camera_error = "CAMERA_OPEN_FAILED"
                raise RuntimeError("Không mở được camera. Hãy đóng ứng dụng Camera/tracking cũ và kiểm tra chỉ số camera.") from None
            try:
                with self.lock:
                    if self.smooth_preview:
                        self._preview_thread = threading.Thread(target=self._run_preview,
                            args=(self._camera,), name="web-tracking-preview", daemon=True)
                        self._preview_thread.start()
                    self._thread = threading.Thread(target=self._run, name="web-tracking-ai", daemon=True)
                    self._thread.start()
            except Exception:
                self._stop.set()
                # Thread.start can fail before assigning an ident. Only join
                # workers that actually started; leave a blocked owner intact.
                if self._preview_thread is not None and self._preview_thread.ident is None:
                    self._preview_thread = None
                if self._thread is not None and self._thread.ident is None:
                    self._thread = None
                self.stop_camera()
                self._camera_error = "CAMERA_WORKER_START_FAILED"
                raise RuntimeError("Không khởi động được luồng camera. Hãy thử mở lại.") from None
            return self.status()

    @property
    def preview_mode(self):
        return "decoupled_15fps" if self.smooth_preview else "baseline_coupled"

    @property
    def preview_poll_ms(self):
        return 67 if self.smooth_preview else 500

    def _publish_preview(self, jpeg):
        with self._preview_lock:
            self._preview = jpeg

    def _clear_preview(self):
        with self._preview_lock:
            self._preview = None

    def _run_preview(self, camera):
        """A second consumer of the newest slot, never a second camera owner.

        No service/AI lock is acquired here. Immutable FramePacket pixels allow
        preview encoding while AI processes its own packet. Evidence never
        reads this preview slot.
        """
        last, next_encode = 0, 0.0
        try:
            import cv2
            while not self._stop.is_set():
                if self._stop.wait(max(0.0, next_encode - time.monotonic())):
                    break
                packet = camera.read_latest(last, timeout=0.2)
                if packet is None:
                    continue
                last = packet.frame_id
                # No catch-up burst: start at most one JPEG every 1/15 second.
                next_encode = time.monotonic() + 1 / 15
                ok, encoded = cv2.imencode(".jpg", packet.image, [cv2.IMWRITE_JPEG_QUALITY, 85])
                if not ok:
                    raise RuntimeError("Preview JPEG encode failed")
                if self._stop.is_set():
                    break
                self._publish_preview(encoded.tobytes())
        except Exception:
            # Preview is not an admission gate. AI independently detects a
            # disconnected camera; preview-only failures do not revoke a write.
            self._preview_error = "PREVIEW_UNAVAILABLE"
            self._clear_preview()

    def _join_preview(self, timeout=2):
        thread = self._preview_thread
        if thread is not None:
            thread.join(timeout)
            if thread.is_alive():
                return False
            self._preview_thread = None
        return True

    def _run(self):
        last = 0
        waiting_since = None
        fault = "CAMERA_OR_INFERENCE_FAILED"
        try:
            while not self._stop.is_set():
                # Only count consecutive empty reads. AI and JPEG encoding can
                # take time on Pi and must not eat into the camera deadline.
                if waiting_since is None:
                    waiting_since = time.monotonic()
                packet = self._camera.read_latest(last, timeout=0.2)
                if self._stop.is_set():
                    break
                if packet is None:
                    if time.monotonic() - waiting_since >= _CAMERA_FRAME_TIMEOUT:
                        fault = "CAMERA_FRAME_TIMEOUT"
                        raise TimeoutError("No fresh camera frame")
                    continue
                waiting_since = None
                last = packet.frame_id
                if self.smooth_preview:
                    with self.lock:
                        if not self._tracker_engine or not self._busy():
                            continue
                import cv2
                ok, encoded = cv2.imencode(".jpg", packet.image, [cv2.IMWRITE_JPEG_QUALITY, 85])
                if not ok:
                    raise RuntimeError("JPEG encode failed")
                jpeg = encoded.tobytes()
                with self.lock:
                    if self._stop.is_set():
                        break
                    if not self.smooth_preview:
                        self._publish_preview(jpeg)
                    if self._tracker_engine and self._busy():
                        self._vision.jpeg = jpeg
                        try:
                            self._tracker_engine.process(packet)
                        finally:
                            self.alert_observer.annotate(packet.frame_id, packet.image,
                                                         self._tracker_engine.last_view)
                            self.alert_observer.flush()
                        self._last_view = self._tracker_engine.last_view
        except Exception:
            with self.lock:
                self._camera_error = fault
                if self._session:
                    self._session.fail(self._camera_error)
        finally:
            self._stop.set()
            self._join_preview()
            try:
                self._camera.stop()
            except Exception:
                with self.lock:
                    self._camera_error = "CAMERA_DRIVER_STILL_OWNED"
                # Keep handle and external lock so a blocked driver is not raced.
            else:
                with self.lock:
                    self._camera = None
                    if self._owner:
                        self._owner.release()
                        self._owner = None
            self._clear_preview()

    def stop_camera(self):
        with self._operation:
            with self.lock:
                self._stop.set()
                if self._session and self._busy():
                    self._session.cancel()
                thread = self._thread
            if thread:
                thread.join(5)
                if thread.is_alive():
                    raise RuntimeError("Camera/AI chưa dừng hẳn. Không khởi động bản thứ hai.")
            if not self._join_preview():
                raise RuntimeError("Luồng xem trước chưa dừng hẳn. Không mở thêm camera.")
            with self.lock:
                self._thread = None
                if self._camera is not None:
                    try:
                        self._camera.stop()
                    except Exception:
                        raise RuntimeError("Driver camera vẫn đang giữ thiết bị.") from None
                    self._camera = None
                    if self._owner:
                        self._owner.release()
                        self._owner = None
                    if self._camera_error == "CAMERA_DRIVER_STILL_OWNED":
                        self._camera_error = None
                self._clear_preview()
            return self.status()

    def start_session(self, direction="AUTO"):
        if direction not in {"AUTO", "IN", "OUT"}:
            raise ValueError("Loại chấm công không hợp lệ.")
        with self.lock:
            if self._camera is None or self._camera_error or self._stop.is_set():
                raise ValueError("Hãy mở camera trước khi bắt đầu phiên.")
            if self._busy():
                return self.status()  # Repeat does not reset or extend the deadline.
            self.activate_idle()
            if self._snapshot is None or self._vision is None:
                raise ValueError("Chưa có gallery hợp lệ đã nạp. Hãy chờ đồng bộ hoặc đăng ký ảnh.")
            profile_id = hashlib.sha256(json.dumps({"version": self._snapshot["version"],
                "generation": self._snapshot["generation"], "pad": self._loaded_pad,
                "policy": "rolling_2of5_v3", "min_face_size": 64,
                "early_tracks": self.early_tracks,
                "hard_pad_floor": 0.002 if self.early_tracks else 0.5,
                "stable_identity_seconds": 1.5 if self.early_tracks else None}, sort_keys=True).encode()).hexdigest()
            recorder = KioskRecorder(self.store, self.attendance, self.enrollment, self._snapshot)
            controller = WindowsSessionController
            if self.early_tracks:
                from .early_session import EarlySessionController
                controller = EarlySessionController
            self._session = controller(recorder, profile_id, list(self._snapshot["identities"]),
                policy=SessionPolicy(same_identity_mode="one_live_one_rejected_v1", max_frame_age_seconds=1.5,
                                     early_commit_per_track=self.early_tracks),
                evidence_policy=EvidencePolicy.windows_relaxed(hard_pad_floor=0.002 if self.early_tracks else 0.5), monotonic=self.clock,
                boot_id=self._camera.boot_id, alert_observer=self.alert_observer)
            self._tracker_engine = TrackingEngine(self._vision, LightweightTracker(), self._session,
                                                  monotonic=self.clock)
            self._last_view = []
            self._retired_report = None
            self._session.start(direction)
            return self.status()

    def cancel(self):
        with self.lock:
            if self._session:
                self._session.cancel()
            return self.status()

    def status(self):
        with self.lock:
            state = self._session.status() if self._session else self._retired_report or {"phase": "READY", "remaining_seconds": 0,
                "session_report": [], "results": {}, "blocked_reason": "NOT_STARTED"}
            if state["phase"] == "SUMMARY" and not self.alert_observer.storage_error:
                self.alert_observer.flush()
            current = self.enrollment.active_snapshot()
            valid = (self._snapshot is not None and current is not None
                     and current["version"] == self._snapshot["version"])
            people = {p["id"]: p["display_name"] for p in self.store.accounts()}
            views = {v["track_id"]: v for v in self._last_view}
            rows = []
            for item in state["session_report"]:
                if item["identity"] is not None and item["identity"] not in people:
                    continue
                row = dict(item)
                observation = views.get(item["track_id"], {})
                row.update(display_name=people.get(item["identity"], "Unknown — Chưa rõ danh tính"),
                           pad_score=(observation.get("pad_score") if not item.get("historical")
                                      and item["status"] not in {"COMMITTED", "VERIFIED"} else None),
                           pad_threshold=self._loaded_pad)
                # These flags affect presentation only. No biometric or
                # scheduling decision reads the admin warning threshold.
                denied = item["status"] == "BLOCKED" and item.get("reason") != "CANCELLED"
                row["alert_spoof"] = denied and self.alert_observer.is_strong(
                    state.get("session_id"), item["track_id"], item["identity"])
                row["alert_low_pad"] = denied and (
                    item.get("reason") in {"soft_pad_failed", "hard_pad_failed", "SAME_ID_SPOOF_BLOCKED"}
                    or item.get("pad_assessment") == "SPOOF")
                saved = state["results"].get(item["identity"], {})
                if row["status"] == "COMMITTED":
                    row["event_id"] = saved.get("event_id")
                    row["action"] = saved.get("action")
                rows.append(row)
            return {"camera_enabled": self._camera is not None and not self._camera_error,
                    "camera_error": self._camera_error, "busy": state["phase"] in ACTIVE_PHASES,
                    "phase": state["phase"], "remaining_seconds": state["remaining_seconds"],
                    "elapsed_seconds": state.get("elapsed_seconds"), "ended_early": state.get("ended_early", False),
                    "session_id": state.get("session_id"), "direction": state.get("direction"),
                    "gallery_version": self._snapshot["version"] if valid else None,
                    "enrolled_count": len(self._snapshot["identities"]) if valid else 0,
                    "ready": valid and self._vision is not None,
                    "gallery_count": len(self._snapshot["identities"]) if valid else None,
                    "results": rows, "blocked_reason": state.get("blocked_reason"),
                    "pad_threshold": self._loaded_pad, "policy": "rolling_2of5_v3",
                    "mode": "DEMO", "attendance_allowed": False,
                    "preview_mode": self.preview_mode, "preview_poll_ms": self.preview_poll_ms,
                    "preview_error": self._preview_error,
                    "preview_available": self._preview is not None}

    def preview(self):
        # Coupled mode serves the frame under the AI worker's lock.
        if self.smooth_preview:
            with self._preview_lock:
                return self._preview
        with self.lock, self._preview_lock:
            return self._preview

    def read_evidence(self, event_id):
        """Internal only: API must authorize employee_id before returning bytes."""
        with self.store.connect() as db:
            row = db.execute("""SELECT k.employee_id,k.expires_at,k.jpeg,k.sha256 FROM kiosk_evidence k
                JOIN accounts a ON a.id=k.employee_id AND a.active=1 AND a.role='employee'
                WHERE k.event_id=? AND NOT EXISTS (
                    SELECT 1 FROM kiosk_evidence other JOIN accounts hidden ON hidden.id=other.employee_id
                    WHERE hidden.active=0 AND other.session_id=k.session_id
                    AND (other.observed_at=k.observed_at OR other.sha256=k.sha256))
                AND NOT EXISTS (
                    SELECT 1 FROM spoof_alert_observations o JOIN accounts hidden ON hidden.id=o.identity
                    WHERE hidden.active=0 AND o.session_id=k.session_id
                    AND julianday(o.captured_at)=julianday(k.observed_at))""", (event_id,)).fetchone()
        if not row or not row["jpeg"] or datetime.now(timezone.utc) >= datetime.fromisoformat(row["expires_at"]):
            return None
        jpeg = bytes(row["jpeg"])
        if hashlib.sha256(jpeg).hexdigest() != row["sha256"]:
            return None
        return {"employee_id": row["employee_id"], "jpeg": jpeg}

    def purge_evidence(self):
        # Retain event/audit metadata; purge only expired images from this new DB.
        with self.lock:
            self.alert_observer.flush()
        self.alerts.purge_images()
        with self.store.connect() as db:
            rows = db.execute("SELECT event_id,expires_at FROM kiosk_evidence WHERE jpeg IS NOT NULL").fetchall()
            expired = [r["event_id"] for r in rows if datetime.now(timezone.utc) >= datetime.fromisoformat(r["expires_at"])]
            db.executemany("UPDATE kiosk_evidence SET jpeg=NULL WHERE event_id=?", [(e,) for e in expired])
        return len(expired)

    def close(self):
        self.stop_camera()
        with self.lock:
            self.alert_observer.flush()
