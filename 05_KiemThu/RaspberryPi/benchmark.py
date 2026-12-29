"""Đo lại Bảng 13–15 trên Pi 4 với C930e và một người đã đăng ký.

Dùng Python của 03_RaspberryPi trên chính Pi. Chạy máy chủ HTTPS, để camera tắt,
không thao tác trên kiosk trong khi đo. Chỉ chạy khi có cờ --camera.
Hai phép đo xem trước dùng API nội bộ. Bốn lượt IN/OUT dùng bản sao tạm
SQLite và lịch thử cả ngày. Không xuất ảnh, tên người hoặc mẫu sinh trắc.
"""
import argparse
import hashlib
import http.cookiejar
import json
import os
import platform
import sqlite3
import sys
import threading
import time
import urllib.request
from contextlib import ExitStack, closing, contextmanager
from datetime import datetime, timezone, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic as clock

from assemble import RESULTS, assemble, print_tables
from resource_monitor import ResourceMonitor


class Client:
    def __init__(self, root):
        from attendance_app.deployment import load_deployment

        deployment = load_deployment(root / "config/pi.json")
        self.url = deployment.local_url
        self.opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}),
            urllib.request.HTTPSHandler(context=deployment.ssl_client_context()),
            urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
        self.csrf = self.ask("/api/session")["csrf_token"]
        self.ask("/api/kiosk/local-authorize", {})

    def ask(self, path, body=None):
        data = None if body is None else json.dumps(body).encode()
        req = urllib.request.Request(self.url + path, data=data, headers={
            "Origin": self.url, "Content-Type": "application/json",
            "X-CSRF-Token": getattr(self, "csrf", "")})
        with self.opener.open(req, timeout=25) as response:
            return json.load(response)

    def idle(self):
        status = self.ask("/api/kiosk/status")
        if status["busy"] or status["camera_enabled"] or not status["ready"] or not status["gallery_count"]:
            raise RuntimeError("Cần máy chủ sẵn sàng, có người đã đăng ký và camera đang tắt.")
        if status["preview_poll_ms"] != 500:
            raise RuntimeError("Cần cấu hình xem trước 500 ms như lần đo trong báo cáo.")
        return status

    @contextmanager
    def preview(self):
        self.idle()
        try:
            self.ask("/api/kiosk/camera", {"enabled": True, "camera_index": 0})
            time.sleep(2)
            yield
        finally:
            if not self.ask("/api/kiosk/status")["busy"]:
                self.ask("/api/kiosk/camera", {"enabled": False, "camera_index": 0})


def measure_resources(client, out):
    monitor = ResourceMonitor(out).start()
    try:
        monitor.phase = "idle_camera_off"
        time.sleep(25)
        monitor.phase = "opening_camera"
        with client.preview():
            monitor.phase = "preview_only"
            time.sleep(30)
            monitor.phase = "closing_camera"
    finally:
        monitor.stop()
    return monitor.rows


def preview_http(client):
    unique = set()
    ok = 0
    with client.preview():
        start = clock()
        for i in range(40):
            time.sleep(max(0, start + i * .5 - clock()))
            with client.opener.open(client.url + "/api/kiosk/preview.jpg?t=" + str(i), timeout=4) as response:
                jpg = response.read()
                if response.status == 200 and jpg.startswith(b"\xff\xd8"):
                    ok += 1
                    unique.add(hashlib.sha256(jpg).digest())
        time.sleep(max(0, 20 - (clock() - start)))
        elapsed = clock() - start
    return dict(requests=40, ok=ok, different_images=len(unique), seconds=elapsed,
                distinct_fps=len(unique)/elapsed,
                method="Số JPEG khác nhau nhận được qua HTTPS nội bộ, không đo tần số quét màn hình.")


def business_counts(source):
    tables = ["attendance_events", "attendance_periods", "kiosk_evidence", "accounts",
              "enrollment_templates", "attendance_schedules"]
    with closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True)) as db:
        return [db.execute("SELECT count(*) FROM " + t).fetchone()[0] for t in tables]


def temporary_database(source, runtime):
    dest = runtime / "attendance.sqlite3"
    if dest.exists() or dest.resolve() == source.resolve():
        raise FileExistsError("Đích phải là tệp mới trong thư mục tạm.")
    with closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True)) as src, \
            closing(sqlite3.connect(dest)) as db:
        src.backup(db)
        # Chỉ dọn bảng nghiệp vụ trên bản sao. Giữ gallery để chạy đúng mô hình.
        names = db.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        for (name,) in names:
            if name.startswith(("attendance_", "spoof_alert")) or name == "kiosk_evidence":
                db.execute('DELETE FROM "' + name.replace('"', '""') + '"')
        db.commit()
    return dest


def timed(stack, obj, method, post):
    original = getattr(obj, method)

    def measured(*args, **kwargs):
        start = clock()
        value = original(*args, **kwargs)
        post(start, clock(), args, value)
        return value

    setattr(obj, method, measured)
    stack.callback(setattr, obj, method, original)


def live_sessions(root, source, initial, out):
    import cv2
    from attendance_app.attendance import AttendanceEngine
    from attendance_app.enrollment import EnrollmentService
    from attendance_app.kiosk import KioskService, KioskRecorder, TrackingEngine
    from attendance_app.models import ModelBundle
    from attendance_app.vendor.attendance_tracking import capture
    from attendance_app.store import Store

    frames, captures, commits, sessions, stages = [], [], [], [], {}
    stop = threading.Event()

    def reader():
        while not stop.wait(.5):
            svc.preview()

    with TemporaryDirectory(prefix="pbl6_measure_") as tmp, ExitStack() as stack:
        runtime = Path(tmp)
        dest = temporary_database(source, runtime)
        store, model = Store(dest), ModelBundle(root)
        engine = AttendanceEngine(dest)
        stack.callback(engine.close)
        enrollment = EnrollmentService(store, runtime, extractor=model.extract)
        stack.callback(enrollment.close)
        svc = KioskService(store, engine, enrollment, model, runtime)
        day = datetime.now(timezone(timedelta(hours=7))).date().isoformat()
        shift = dict(name="BENCH", work_start="00:00:00", work_end="23:59:59",
                     in_open="00:00:00", in_close="23:59:59", out_open="00:00:00", out_close="23:59:59")
        if engine.set_schedule(day, [shift], actor="isolated_benchmark")["status"] != "accepted":
            raise RuntimeError("Không tạo được ca thử trên bản sao.")
        # Ngưỡng được dùng trong phép đo ngày 27/11. Chỉ thay đổi bản sao tạm.
        if svc.get_settings()["pad_threshold"] != .7:
            svc.update_settings(.7, "isolated_benchmark")
        activation = svc.activate_idle()
        if (activation.get("status") != "ready" or activation.get("version") != initial["gallery_version"]
                or not svc.early_tracks or svc.preview_poll_ms != 500):
            raise RuntimeError("Kiểm tra gallery và cấu hình máy chủ trước khi đo.")
        timed(stack, capture, "make_packet", lambda a, b, args, v: captures.append((v.seq, v.captured_at)))
        timed(stack, TrackingEngine, "process",
              lambda a, b, args, v: frames.append((a, b, args[1].seq, v.get("detected_count"), v.get("ai_ran"))))
        timed(stack, KioskRecorder, "record", lambda a, b, args, v: commits.append((a, b, v.get("status"))))
        pipe = svc._vision.pipeline
        for obj, method, key in [(pipe.detector, "detect", "yunet"), (pipe.recognizer, "embedding", "encoder"),
                                 (pipe.pad, "score", "pad"), (pipe.gallery, "match", "match")]:
            stages[key] = []
            timed(stack, obj, method, lambda a, b, args, v, k=key: stages[k].append((a, b)))

        stack.callback(svc.close)
        svc.start_camera(0)
        worker = threading.Thread(target=reader, daemon=True)
        worker.start()
        stack.callback(worker.join, 3)
        stack.callback(stop.set)
        input("Một người đã đăng ký nhìn thẳng C930e. Nhấn Enter và giữ vị trí trong bốn lượt đo. ")
        monitor = ResourceMonitor(out).start()
        try:
            for i in range(4):
                with store.connect() as db:
                    opened = db.execute("SELECT count(*) FROM attendance_periods WHERE status='open'").fetchone()[0]
                direction = "OUT" if opened else "IN"
                monitor.phase = "session_" + str(i+1)
                start = clock()
                state = svc.start_session(direction)
                while state["busy"] and clock() - start < 27:
                    time.sleep(.05)
                    state = svc.status()
                end = clock()
                status = [x.get("status") for x in (state.get("results") or [])]
                sessions.append(dict(start=start, end=end, direction=direction, status=status))
                print(f"{i+1}/4  {direction}  {end-start:.3f} s  {status}", flush=True)
                if state["busy"] or state.get("camera_error") or status != ["COMMITTED"]:
                    raise RuntimeError("Phiên không ghi thành công đúng một người. Dừng phép đo.")
                monitor.phase = "between_sessions"
                time.sleep(.4)
        finally:
            monitor.stop()
    return dict(sessions=sessions, frames=frames, captures=captures, commits=commits,
                stages=stages, opencv_threads=cv2.getNumThreads()), monitor.rows


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--app", type=Path, default=Path(__file__).resolve().parents[2] / "03_RaspberryPi",
                        help="Thư mục Pi chứa attendance_app, models, config/pi.json và runtime")
    parser.add_argument("--camera", action="store_true", required=True, help="Xác nhận sử dụng camera của Pi")
    args = parser.parse_args()
    if platform.system() != "Linux" or platform.machine().lower() not in {"aarch64", "arm64"} or os.geteuid() == 0:
        parser.error("Cần tài khoản thường trên Raspberry Pi OS 64 bit.")
    os.umask(0o077)
    os.environ.update(PBL6_SMOOTH_PREVIEW="0", PBL6_EARLY_TRACKS="1")
    root = args.app.resolve(strict=True)
    sys.path.insert(0, str(root))
    import cv2
    from attendance_app.models import ModelBundle, MODEL_FILES

    ModelBundle(root).verify()
    cv2.setNumThreads(4)
    client = Client(root)
    initial = client.idle()
    source = root / "runtime/attendance.sqlite3"
    before = business_counts(source)
    tz = timezone(timedelta(hours=7))
    out = RESULTS / datetime.now(tz).strftime("pi4_%Y%m%d_%H%M%S_%f")
    out.mkdir(mode=0o700, parents=True)
    print("Đang đo khi chờ, xem trước và đếm JPEG. Chưa cần đứng trước camera.", flush=True)
    idle_rows = measure_resources(client, out / "idle_preview")
    preview = preview_http(client)
    client.idle()
    data, rows = live_sessions(root, source, initial, out / "live")
    final = client.idle()
    if business_counts(source) != before or final["gallery_version"] != initial["gallery_version"]:
        raise RuntimeError("Số bản ghi hoặc phiên bản gallery thay đổi trong lúc đo.")
    result = assemble(data, idle_rows, rows)
    device = {k: initial[k] for k in ("gallery_count", "gallery_version", "preview_mode", "preview_poll_ms")}
    files = {name: root / "models" / name for name in MODEL_FILES.values()}
    files.update({"attendance_app/" + name: root / "attendance_app" / name
                  for name in ["kiosk.py", "early_session.py", "models.py", "device.py"]})
    device.update(pad_threshold=.7, python=platform.python_version(), opencv=cv2.__version__,
                  hardware=Path("/proc/device-tree/model").read_text().rstrip("\0"),
                  hashes={name: hashlib.sha256(path.read_bytes()).hexdigest() for name, path in files.items()})
    result.update(date=datetime.now(tz).isoformat(), device=device, preview_http=preview,
                  final={"attendance_counts_equal": True, "camera_enabled": final["camera_enabled"]})
    for name, value in [("live/data.json", data), ("ket_qua.json", result)]:
        with (out / name).open("x", encoding="utf-8") as f:
            json.dump(value, f, indent=2, ensure_ascii=False, allow_nan=False)
    print_tables(result)
    print(out / "ket_qua.json")


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    main()

