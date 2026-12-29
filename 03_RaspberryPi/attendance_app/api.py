from __future__ import annotations

import asyncio
import base64
import binascii
import calendar
import hmac
import os
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlsplit

from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field, field_validator
from starlette.middleware.trustedhost import TrustedHostMiddleware

from .attendance import AttendanceEngine
from .admin_reports import audit_entries, dashboard_details, schedule_month, month_matrix
from .store import DeletionConflict, Store
from .device import DeviceAuth, DEVICE_COOKIE
from .enrollment import EnrollmentService
from .kiosk import KioskService
from .spoof_alerts import Conflict
from .models import ModelBundle
from .deployment import Deployment

ROOT = Path(__file__).resolve().parent.parent
TZ = timezone(timedelta(hours=7))
COOKIE = "web_tracking_v1_session"
STAGE = "G4-G5_WINDOWS_EXPERIMENTAL"


class StrictBody(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class LoginBody(StrictBody):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=False)
    username: str = Field(min_length=2, max_length=40, pattern=r"^[A-Za-z0-9_.-]+$")
    password: str = Field(min_length=1, max_length=128)


class RegisterBody(LoginBody):
    username: str = Field(min_length=3, max_length=40, pattern=r"^[A-Za-z0-9_.-]+$")
    display_name: str = Field(min_length=2, max_length=100)
    password: str = Field(min_length=10, max_length=128)
    department_id: str = Field(min_length=1, max_length=64)
    email: str = Field(default="", max_length=200)
    gender: str = Field(default="", max_length=30)
    birth_date: str = Field(default="", max_length=10)

    @field_validator("birth_date")
    @classmethod
    def date_field(cls, value):
        if value:
            date.fromisoformat(value)
        return value


class DepartmentBody(StrictBody):
    name: str = Field(min_length=1, max_length=80)


class EmployeeUpdateBody(StrictBody):
    # Preserve password whitespace. Store validates/normalizes profile fields.
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=False)
    display_name: str = Field(min_length=2, max_length=100)
    username: str = Field(min_length=2, max_length=40)
    email: str = Field(default="", max_length=200)
    gender: str = Field(default="", max_length=30)
    department_id: str = Field(min_length=1, max_length=64)
    password: str | None = Field(default=None, max_length=128)


class ReasonBody(StrictBody):
    reason: str = Field(min_length=3, max_length=500)


class ShiftBody(StrictBody):
    name: str = Field(min_length=1, max_length=60)
    in_open: str
    in_close: str
    work_start: str
    work_end: str
    out_open: str
    out_close: str


class ScheduleBody(StrictBody):
    day: str
    holiday: bool = False
    shifts: list[ShiftBody] = Field(default_factory=list)
    expected_version: int | None = Field(default=None, ge=0)
    shift_origins: list[str | None] | None = None


class EnrollmentBody(StrictBody):
    source: str = Field(pattern=r"^(webcam|upload)$")
    images: list[str] = Field(min_length=20, max_length=20)


class PairBody(StrictBody):
    token: str = Field(min_length=20, max_length=100)


class CameraBody(StrictBody):
    enabled: bool
    camera_index: int = Field(default=0, ge=0, le=20, strict=True)


class DirectionBody(StrictBody):
    direction: str = Field(default="AUTO", pattern=r"^(IN|OUT|AUTO)$")


class PADBody(StrictBody):
    pad_threshold: float = Field(gt=0.5, le=1, strict=True)


class AlertReviewBody(StrictBody):
    reviewed: bool = Field(strict=True)
    note: str = Field(default="", max_length=2000)
    revision: int = Field(ge=1, strict=True)


def create_app(data_dir=None, clock=None, *, model_bundle=None, kiosk_factory=KioskService, deployment=None):
    deployment = deployment or Deployment()
    stage = deployment.stage
    runtime = Path(data_dir or os.environ.get("WEB_TRACKING_DATA", ROOT / "runtime"))
    runtime.mkdir(parents=True, exist_ok=True)
    store = Store(runtime / "attendance.sqlite3")
    engine = AttendanceEngine(runtime / "attendance.sqlite3", clock=clock)
    models = model_bundle or ModelBundle(ROOT)
    enrollment = EnrollmentService(store, runtime, extractor=models.extract)
    kiosk = kiosk_factory(store, engine, enrollment, models, runtime)
    device = DeviceAuth(store)
    current = clock or (lambda: datetime.now(TZ))

    def legacy_deletions(*, cleanup=False):
        with store.connect() as db:
            ids = [row[0] for row in db.execute(
                "SELECT id FROM accounts WHERE role='employee' AND active=0 ORDER BY id")]
        pending = []
        for account_id in ids:
            if cleanup:
                # An absent confirmation can only purge zero-credit records. The
                # store rechecks both inactivity and credit inside its write transaction.
                try:
                    store.purge_employee(account_id, engine, require_inactive=True)
                except DeletionConflict:
                    pass
            else:
                review = store.employee_deletion_preview(account_id, engine, require_inactive=True)
                if review["total_credit"] > 0:
                    pending.append({"id": account_id})
        return pending

    @asynccontextmanager
    async def lifespan(app):
        legacy_deletions(cleanup=True)
        engine.reconcile()
        enrollment.start()

        async def maintain_kiosk():
            try:
                await asyncio.to_thread(kiosk.purge_evidence)
                activation = await asyncio.to_thread(kiosk.activate_idle)
                app.state.gallery_error = (
                    "Gallery mới chưa nạp được; bộ cũ chỉ tiếp tục nếu còn hợp lệ."
                    if activation.get("status") == "failed" or activation.get("candidate_error") else None)
            except Exception:
                # Do not kill attendance expiry/reconciliation if AI load fails.
                app.state.gallery_error = "Không nạp được gallery/model; chưa sẵn sàng chấm công."

        await maintain_kiosk()

        async def upkeep():
            while True:
                await asyncio.sleep(5)
                await asyncio.to_thread(engine.reconcile)
                await maintain_kiosk()

        task = asyncio.create_task(upkeep())
        try:
            yield
        finally:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            try:
                await asyncio.to_thread(kiosk.close)
            finally:
                await asyncio.to_thread(enrollment.close)
                engine.close()

    app = FastAPI(title="PBL6 · Web Tracking", lifespan=lifespan,
                  docs_url=None, redoc_url=None, openapi_url=None)
    app.state.store = store
    app.state.engine = engine
    app.state.enrollment = enrollment
    app.state.kiosk = kiosk
    app.state.device = device
    app.state.gallery_error = None
    allowed_hosts = ["127.0.0.1", "localhost", *deployment.allowed_hosts]
    if deployment.platform != "raspberry_pi":
        allowed_hosts += ["testserver"] + [
            h.strip() for h in os.environ.get("WEB_TRACKING_ALLOWED_HOSTS", "").split(",") if h.strip()]
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=allowed_hosts)

    @app.exception_handler(ValueError)
    async def invalid_value(request, exc):
        message = str(exc)
        schedule_errors = {
            "shifts must be a list": "Danh sách buổi làm không hợp lệ.",
            "shift names must be unique": "Tên hai buổi phải khác nhau.",
            "IN open must be no later than IN close": "Mở Check-IN không được sau Đóng Check-IN.",
            "OUT open must be no later than OUT close": "Mở Check-OUT không được sau Đóng Check-OUT.",
            "work duration must be positive within one day": "Giờ làm phải có độ dài lớn hơn 0 và nằm trong cùng ngày.",
            "IN and OUT windows cannot be in reverse order": "Cửa sổ Check-IN không được nằm sau cửa sổ Check-OUT.",
            "IN close cannot be after OUT close": "Đóng Check-IN không được sau Đóng Check-OUT.",
            "windows must allow some attendance during work": "Cửa sổ chấm phải cho phép làm việc trong buổi đã đặt.",
            "work intervals cannot overlap": "Giờ làm của hai buổi không được chồng lấn.",
            "ambiguous overlapping IN windows": "Cửa sổ Check-IN của hai buổi bị chồng lấn.",
            "ambiguous overlapping OUT windows": "Cửa sổ Check-OUT của hai buổi bị chồng lấn.",
            "day must be YYYY-MM-DD": "Ngày phải theo định dạng YYYY-MM-DD.",
        }
        return JSONResponse({"detail": schedule_errors.get(message, message)}, status_code=400)

    @app.exception_handler(RequestValidationError)
    async def invalid_request(request, exc):
        # Do not echo passwords or other submitted private data back into errors.
        fields = ", ".join(str(e["loc"][-1]) for e in exc.errors())
        return JSONResponse({"detail": f"Thông tin chưa hợp lệ: {fields}."}, status_code=422)

    @app.middleware("http")
    async def safety(request: Request, call_next):
        if request.method in {"POST", "PUT", "PATCH", "DELETE"}:
            limit = 28 * 1024 * 1024 if request.url.path == "/api/enrollment" else 16_384
            try:
                if int(request.headers.get("content-length", "0")) > limit:
                    return JSONResponse({"detail": "Yêu cầu quá lớn."}, status_code=413)
            except ValueError:
                return JSONResponse({"detail": "Yêu cầu không hợp lệ."}, status_code=400)
            origin = request.headers.get("origin")
            if origin and (urlsplit(origin).netloc != request.headers.get("host")
                           or urlsplit(origin).scheme != request.url.scheme):
                return JSONResponse({"detail": "Nguồn yêu cầu không hợp lệ."}, status_code=403)
            session = store.session(request.cookies.get(COOKIE))
            supplied = request.headers.get("x-csrf-token", "")
            if not session or not hmac.compare_digest(session["csrf"], supplied):
                return JSONResponse({"detail": "Phiên đã hết hạn. Tải lại trang rồi thử lại."},
                                    status_code=403)
            if request.url.path == "/api/enrollment":
                person = store.account(session["account_id"]) if session["account_id"] else None
                if not person or not person["active"] or person["role"] != "employee":
                    return JSONResponse({"detail": "Đăng nhập tài khoản nhân viên để đăng ký ảnh."}, status_code=403)
            # Enforce the actual streamed size, not only an untrusted header.
            body = bytearray()
            async for chunk in request.stream():
                if len(body) + len(chunk) > limit:
                    return JSONResponse({"detail": "Yêu cầu quá lớn."}, status_code=413)
                body.extend(chunk)
            request._body = bytes(body)
        response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "same-origin"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; script-src 'self'; style-src 'self'; "
            "img-src 'self' data: blob:; media-src 'self' blob:; connect-src 'self'; frame-ancestors 'none'; "
            "base-uri 'self'; form-action 'self'")
        response.headers["Permissions-Policy"] = "camera=(self), microphone=(), geolocation=()"
        if request.url.path.startswith("/api/"):
            response.headers["Cache-Control"] = "no-store"
        return response

    def user_for(request, admin=False):
        session = store.session(request.cookies.get(COOKIE))
        user = store.account(session["account_id"]) if session and session["account_id"] else None
        if not user or not user["active"]:
            raise HTTPException(401, "Vui lòng đăng nhập.")
        if admin and user["role"] != "admin":
            raise HTTPException(403, "Chỉ quản trị viên được dùng chức năng này.")
        return user

    def local_device(request, pairing=False):
        if not request.client or request.client.host not in {"127.0.0.1", "::1"}:
            raise HTTPException(403, "Kiosk chỉ điều khiển trực tiếp trên máy chủ; laptop LAN chỉ dùng web nhân viên/admin.")
        if not pairing and not device.valid(request.cookies.get(DEVICE_COOKIE)):
            raise HTTPException(403, "Mở kiosk bằng công cụ mở kiosk trên chính máy chủ để cấp quyền thiết bị.")

    def pi_local_request(request):
        # Never trust forwarded headers or the web account's role for this.
        return bool(deployment.platform == "raspberry_pi" and deployment.tls_certfile
                    and request.client and request.client.host in {"127.0.0.1", "::1"}
                    and request.url.scheme == "https"
                    and request.headers.get("host") == urlsplit(deployment.local_url).netloc)

    def own_or_admin(request, employee_id):
        user = user_for(request)
        if user["role"] == "employee":
            if employee_id and employee_id != user["id"]:
                raise HTTPException(403, "Bạn chỉ được xem dữ liệu của mình.")
            return user["id"]
        if employee_id:
            account = store.account(employee_id)
            if not account or not account["active"] or account["role"] != "employee":
                raise HTTPException(404, "Không tìm thấy nhân viên.")
        return employee_id

    def day_value(day, now=None):
        day = day or (now if now is not None else current()).astimezone(TZ).date().isoformat()
        parsed = date.fromisoformat(day)
        if day != parsed.isoformat():
            raise ValueError("Ngày phải theo định dạng YYYY-MM-DD.")
        return day

    def issue_session(request, user=None):
        store.end_session(request.cookies.get(COOKIE))
        token, session = store.new_session(user["id"] if user else None)
        response = JSONResponse({"user": user, "csrf_token": session["csrf"], "stage": stage})
        response.set_cookie(COOKIE, token, httponly=True, samesite="strict",
                            secure=request.url.scheme == "https", max_age=8 * 3600, path="/")
        return response

    @app.get("/api/health")
    def health(request: Request):
        return {"status": "ok", "stage": stage, "camera_enabled": kiosk.status()["camera_enabled"],
                "timezone": "UTC+07:00", "local_kiosk_auto_authorize": pi_local_request(request)}

    @app.get("/api/session")
    def session_info(request: Request):
        session = store.session(request.cookies.get(COOKIE))
        if not session:
            return issue_session(request)
        user = store.account(session["account_id"]) if session["account_id"] else None
        return {"user": user, "csrf_token": session["csrf"], "stage": stage}

    @app.get("/api/departments")
    def departments():
        return {"departments": store.departments()}

    @app.post("/api/login")
    def login(body: LoginBody, request: Request):
        address = request.client.host if request.client else "unknown"
        if not store.rate_limit(f"login:{address}", 12):
            raise HTTPException(429, "Thử quá nhiều lần. Vui lòng chờ một phút.")
        user = store.authenticate(body.username, body.password)
        if not user:
            raise HTTPException(401, "Tên đăng nhập hoặc mật khẩu không đúng.")
        return issue_session(request, user)

    @app.post("/api/register", status_code=201)
    def register(body: RegisterBody, request: Request):
        address = request.client.host if request.client else "unknown"
        if not store.rate_limit(f"register:{address}", 8):
            raise HTTPException(429, "Đăng ký quá nhiều lần. Vui lòng chờ một phút.")
        user = store.create_account(**body.model_dump(), role="employee")
        return issue_session(request, user)

    @app.post("/api/logout")
    def logout(request: Request):
        return issue_session(request)

    @app.get("/api/admin/employees")
    def employees(request: Request):
        user_for(request, admin=True)
        return {"employees": store.accounts()}

    @app.get("/api/admin/pending-deletions")
    def pending_deletions(request: Request):
        user_for(request, admin=True)
        with kiosk.lock:
            return {"items": legacy_deletions()}

    @app.get("/api/admin/employees/{employee_id}/deletion-preview")
    def deletion_preview(employee_id: str, request: Request):
        user_for(request, admin=True)
        review = store.employee_deletion_preview(employee_id, engine)
        return {
            "employee": {"id": employee_id, "display_name": review["display_name"],
                         "username": review["username"], "department_name": review["department_name"]},
            "total_credits": review["total_credit"],
            "months": [{"month": row["month"], "credits": row["credit"]} for row in review["months"]],
            "review_token": review["confirmation_token"],
            **{key: review[key] for key in ("first_day", "last_day", "credited_days",
                                            "finalized_credit", "provisional_credit", "total_seconds")},
        }

    @app.delete("/api/admin/employees/{employee_id}")
    def remove_employee(employee_id: str, request: Request, review_token: str | None = None):
        user_for(request, admin=True)
        with kiosk.lock:
            try:
                store.purge_employee(employee_id, engine, confirmation_token=review_token)
            except DeletionConflict as exc:
                raise HTTPException(409, str(exc)) from None
            enrollment.discard_queued_employee(employee_id)
            kiosk.invalidate_gallery(employee_id)
        return {"ok": True, "detail": "Đã xóa vĩnh viễn nhân viên và dữ liệu chấm công."}

    @app.patch("/api/admin/employees/{employee_id}")
    def update_employee(employee_id: str, body: EmployeeUpdateBody, request: Request):
        user = user_for(request, admin=True)
        with kiosk.lock:
            person = store.update_employee(employee_id, user["id"], **body.model_dump())
        return {"employee": person, "detail": "Đã sửa hồ sơ và lưu nhật ký; giữ nguyên lịch sử công và gallery."}

    @app.get("/api/admin/dashboard-details")
    def detailed_dashboard(request: Request, day: str | None = None):
        user_for(request, admin=True)
        return dashboard_details(store, engine, day_value(day), current)

    @app.get("/api/admin/schedule-month")
    def detailed_schedule(request: Request, month: str):
        user_for(request, admin=True)
        return schedule_month(engine, month)

    @app.get("/api/admin/month-matrix")
    def detailed_month(request: Request, month: str, employee_id: str | None = None):
        user_for(request, admin=True)
        person_id = own_or_admin(request, employee_id)
        return month_matrix(store, engine, month, current, employee_id=person_id)

    @app.post("/api/admin/departments")
    def create_department(body: DepartmentBody, request: Request):
        user = user_for(request, admin=True)
        return store.add_department(body.name, user["id"])

    @app.delete("/api/admin/departments/{department_id}")
    def remove_department(department_id: str, request: Request):
        user = user_for(request, admin=True)
        store.delete_department(department_id, user["id"])
        return {"ok": True}

    @app.get("/api/schedule")
    def schedule(request: Request, day: str | None = None):
        user_for(request)
        return engine.get_schedule(day_value(day))

    @app.put("/api/admin/schedule")
    def set_schedule(body: ScheduleBody, request: Request):
        user = user_for(request, admin=True)
        result = engine.set_schedule(day_value(body.day), [s.model_dump() for s in body.shifts],
                                     holiday=body.holiday, actor=user["id"],
                                     expected_version=body.expected_version,
                                     shift_origins=body.shift_origins)
        if result.get("status") == "rejected":
            if result["reason"] == "schedule_conflict":
                raise HTTPException(409, "Lịch vừa được cập nhật ở cửa sổ khác. Hãy tải lại lịch trước khi sửa tiếp.")
            raise HTTPException(409, "Không lưu được lịch.")
        return result

    @app.get("/api/dashboard")
    def dashboard(request: Request, day: str | None = None):
        output = []
        with engine.report_snapshot() as (db, now):
            user = user_for(request)
            people = store.accounts() if user["role"] == "admin" else [user]
            totals = dict(employees=len(people), inside=0, outside=0, missing=0, not_started=0)
            day = day_value(day, now)
            for person in people:
                periods = engine._list_periods(db, employee_id=person["id"], day=day)
                if any(p["status"] == "open" for p in periods):
                    status = "inside"
                elif any(p["status"] in ("expired", "closed_uncounted") for p in periods):
                    status = "missing"
                elif periods:
                    status = "outside"
                else:
                    status = "not_started"
                totals[status] += 1
                output.append({**person, "status": status,
                               "credit": engine._summary(db, person["id"], day, now)["credit"]})
        return {"day": day, "employees": output, "totals": totals}

    @app.get("/api/attendance")
    def attendance(request: Request, day: str | None = None, employee_id: str | None = None):
        with engine.report_snapshot() as (db, now):
            person_id = own_or_admin(request, employee_id)
            day = day_value(day, now)
            names = {row["id"]: row["display_name"] for row in db.execute(
                "SELECT id,display_name FROM accounts WHERE active=1 AND role='employee'")}
            periods = engine._list_periods(db, employee_id=person_id, day=day)
            events = engine._list_events(db, employee_id=person_id, day=day)
            summary = engine._summary(db, person_id, day, now) if person_id else None
        return {"periods": [dict(p, display_name=names[p["employee_id"]]) for p in periods
                            if p["employee_id"] in names],
                "events": [dict(e, display_name=names[e["employee_id"]]) for e in events
                           if e["employee_id"] in names], "summary": summary}

    @app.get("/api/month")
    def month_summary(request: Request, month: str, employee_id: str | None = None):
        days = []
        with engine.report_snapshot() as (db, now):
            person_id = own_or_admin(request, employee_id)
            if not person_id:
                raise ValueError("Chọn nhân viên để xem bảng công tháng.")
            first = date.fromisoformat(month + "-01")
            if first.strftime("%Y-%m") != month:
                raise ValueError("Tháng phải theo định dạng YYYY-MM.")
            today = now.date()
            for n in range(1, calendar.monthrange(first.year, first.month)[1] + 1):
                d = first.replace(day=n)
                if d <= today:
                    days.append(engine._summary(db, person_id, d.isoformat(), now))
                else:
                    days.append({"day": d.isoformat(), "credit": 0, "seconds": 0,
                                 "finalized": False, "future": True})
        return {"days": days, "total_finalized": sum(d["credit"] for d in days if d["finalized"])}

    @app.post("/api/admin/periods/{period_id}/close")
    def close_period(period_id: str, body: ReasonBody, request: Request):
        user = user_for(request, admin=True)
        with kiosk.lock:
            with store.connect() as db:
                visible = db.execute("""SELECT 1 FROM attendance_periods p
                    JOIN accounts a ON a.id=p.employee_id
                    WHERE p.period_id=? AND a.active=1 AND a.role='employee'""", (period_id,)).fetchone()
            if not visible:
                raise HTTPException(404, "Không tìm thấy lượt chấm công.")
            result = engine.close_uncounted(period_id, actor=user["id"], reason=body.reason)
        if result.get("status") == "rejected":
            raise HTTPException(409, "Không thể đóng: lượt không còn mở hoặc không tồn tại.")
        return result

    @app.get("/api/admin/audit")
    def audit(request: Request):
        user_for(request, admin=True)
        return {"entries": audit_entries(engine)}

    @app.get("/api/enrollment")
    def enrollment_status(request: Request):
        user = user_for(request)
        if user["role"] != "employee":
            raise HTTPException(403, "Đăng ký mặt bằng tài khoản nhân viên của chính mình.")
        result = enrollment.status(user["id"])
        loaded = kiosk.status()
        result["ready"] = result["ready"] and loaded["ready"] and result["active_version"] == loaded["gallery_version"]
        result["error"] = app.state.gallery_error
        return result

    @app.post("/api/enrollment", status_code=202)
    def submit_enrollment(body: EnrollmentBody, request: Request):
        user = user_for(request)
        if user["role"] != "employee":
            raise HTTPException(403, "Đăng ký mặt bằng tài khoản nhân viên.")
        if not store.rate_limit("enrollment:" + user["id"], 3):
            raise HTTPException(429, "Tối đa ba bộ ảnh mỗi phút. Hãy chờ kết quả bộ trước.")
        images, total = [], 0
        for encoded in body.images:
            if len(encoded) > 2_796_204:
                raise HTTPException(413, "Mỗi ảnh tối đa 2 MB.")
            try:
                decoded = base64.b64decode(encoded, validate=True)
            except (ValueError, binascii.Error):
                raise HTTPException(400, "Ảnh mã hóa không hợp lệ.") from None
            total += len(decoded)
            if total > 20 * 1024 * 1024:
                raise HTTPException(413, "Tổng bộ ảnh tối đa 20 MB.")
            images.append(decoded)
        return enrollment.submit(user["id"], images, body.source)

    @app.post("/api/kiosk/pair")
    def pair_kiosk(body: PairBody, request: Request):
        local_device(request, pairing=True)
        token = device.pair(body.token)
        response = JSONResponse({"ok": True})
        response.set_cookie(DEVICE_COOKIE, token, httponly=True, samesite="strict",
                            secure=request.url.scheme == "https", max_age=8 * 3600, path="/api/kiosk")
        return response

    @app.post("/api/kiosk/local-authorize")
    def authorize_local_kiosk(request: Request):
        if not pi_local_request(request) or request.headers.get("origin") != deployment.local_url:
            raise HTTPException(403, "Chỉ kiosk HTTPS mở trực tiếp trên Pi được tự cấp quyền.")
        token = device.authorize_local(request.cookies.get(DEVICE_COOKIE))
        response = JSONResponse({"ok": True})
        response.set_cookie(DEVICE_COOKIE, token, httponly=True, samesite="strict",
                            secure=True, max_age=8 * 3600, path="/api/kiosk")
        return response

    @app.get("/api/kiosk/status")
    def kiosk_status(request: Request):
        local_device(request)
        return {**kiosk.status(), "gallery_error": app.state.gallery_error}

    @app.post("/api/kiosk/camera")
    def camera(body: CameraBody, request: Request):
        local_device(request)
        try:
            return kiosk.start_camera(body.camera_index) if body.enabled else kiosk.stop_camera()
        except RuntimeError:
            raise HTTPException(409, "Không mở/dừng được camera. Kiểm tra C930e, chỉ số và đóng bản tracking cũ.") from None

    @app.post("/api/kiosk/start")
    def kiosk_start(body: DirectionBody, request: Request):
        local_device(request)
        return kiosk.start_session(body.direction)

    @app.post("/api/kiosk/cancel")
    def kiosk_cancel(request: Request):
        local_device(request)
        return kiosk.cancel()

    @app.get("/api/kiosk/preview.jpg")
    def kiosk_preview(request: Request):
        local_device(request)
        preview = kiosk.preview()
        return Response(preview, media_type="image/jpeg") if preview else Response(status_code=204)

    @app.get("/api/admin/kiosk-settings")
    def kiosk_settings(request: Request):
        user_for(request, admin=True)
        return kiosk.get_settings()

    @app.put("/api/admin/kiosk-settings")
    def change_kiosk_settings(body: PADBody, request: Request):
        user = user_for(request, admin=True)
        return kiosk.update_settings(body.pad_threshold, user["id"])

    @app.get("/api/evidence/{event_id}")
    def evidence(event_id: str, request: Request):
        user = user_for(request)
        saved = kiosk.read_evidence(event_id)
        if not saved or (user["role"] != "admin" and saved["employee_id"] != user["id"]):
            raise HTTPException(404, "Không có ảnh còn thời hạn thuộc quyền xem của bạn.")
        return Response(saved["jpeg"], media_type="image/jpeg")

    @app.get("/api/admin/spoof-alerts")
    def spoof_alerts(request: Request, day: str | None = None, offset: int = 0, limit: int = 20):
        user_for(request, admin=True)
        result = kiosk.alerts.list(day=day_value(day) if day else None, offset=offset, limit=limit)
        result["storage_pending"] = bool(kiosk.alert_observer.storage_error)
        return result

    @app.patch("/api/admin/spoof-alerts/{session_id}")
    def review_spoof_alert(session_id: str, body: AlertReviewBody, request: Request):
        user = user_for(request, admin=True)
        try:
            alert = kiosk.alerts.review(session_id, user["id"], body.reviewed, body.note, body.revision)
        except Conflict:
            raise HTTPException(409, "Cảnh báo đã thay đổi. Tải lại để xem dữ liệu mới trước khi lưu.") from None
        except KeyError:
            raise HTTPException(404, "Không tìm thấy cảnh báo.") from None
        return {"alert": alert}

    @app.get("/api/admin/spoof-alerts/{session_id}/images/{image_id}")
    def spoof_alert_image(session_id: str, image_id: str, request: Request):
        user_for(request, admin=True)
        jpeg = kiosk.alerts.read_image(session_id, image_id)
        if jpeg is None:
            raise HTTPException(404, "Ảnh minh chứng không còn hoặc đã hết hạn 30 ngày.")
        return Response(jpeg, media_type="image/jpeg")

    # No HTTP attendance-ingestion endpoint: only the trusted camera worker
    # may pass identity, gates and same-frame evidence to the atomic writer.
    app.mount("/static", StaticFiles(directory=ROOT / "attendance_app" / "static"), name="static")

    @app.get("/")
    @app.get("/login")
    @app.get("/employee")
    @app.get("/admin")
    @app.get("/kiosk")
    def page():
        return FileResponse(ROOT / "attendance_app" / "static" / "index.html")

    return app
