"""Read-only, allowlisted presentation of account and attendance audit entries.

Callers supply all accounts (including admins and inactive accounts) and all
departments, keyed by id. Nothing here queries storage or rewrites history.
Returned strings are plain text: HTML consumers must escape them as usual.
Raw fields deliberately stay with the caller for a separate technical view.
"""
from __future__ import annotations

from collections.abc import Mapping
from datetime import date, time
import json
import math
from uuid import UUID


ACTION_LABELS = {
    "account_created": "Tạo tài khoản",
    "account_updated": "Sửa thông tin nhân viên",
    "account_deleted": "Xóa tài khoản nhân viên",
    "admin_recovered": "Khôi phục mật khẩu quản trị viên",
    "department_created": "Tạo phòng ban",
    "department_deleted": "Xóa phòng ban",
    "schedule_set": "Cập nhật lịch làm việc",
    "schedule_edit_rejected": "Từ chối sửa lịch làm việc",
    "event_id_conflict": "Trùng mã yêu cầu chấm công",
    "attendance_rejected": "Từ chối chấm công",
    "period_expired": "Tự đóng lượt thiếu Check-OUT",
    "day_finalized": "Chốt công ngày",
    "close_uncounted_rejected": "Từ chối đóng lượt chấm công",
    "period_closed_uncounted": "Đóng lượt không tính công",
    "enrollment_prepared": "Chuẩn bị dữ liệu khuôn mặt",
    "gallery_ack": "Kiosk xác nhận dữ liệu khuôn mặt",
    "gallery_revoke": "Thu hồi dữ liệu khuôn mặt",
    "gallery_legacy_import": "Nhập dữ liệu khuôn mặt ban đầu",
    "pad_threshold_changed": "Thay đổi ngưỡng chống giả mạo (PAD)",
    "spoof_alert_reviewed": "Xem và ghi chú cảnh báo PAD",
}

REASON_LABELS = {
    "schedule_frozen": "Các buổi đã lưu sau khi có lượt chấm không thể sửa hoặc bỏ; chỉ được thêm buổi mới",
    "schedule_day_closed": "Ngày đã kết thúc hoặc đã chốt công",
    "schedule_conflict": "Lịch đã được thay đổi trong lúc chỉnh sửa",
    "shift_must_be_future": "Giờ Mở Check-IN và Bắt đầu làm của buổi mới phải sau thời điểm hiện tại",
    "event_id_conflict": "Mã yêu cầu đã được dùng cho một yêu cầu khác",
    "admission_revoked": "Quyền ghi nhận chấm công không còn hiệu lực",
    "invalid_action": "Thao tác chấm công không hợp lệ",
    "clock_regression": "Thời gian hệ thống lùi so với lần chấm công trước",
    "day_finalized": "Công của ngày này đã được chốt",
    "already_open": "Nhân viên đã có một lượt Check-IN chưa đóng",
    "schedule_not_configured": "Chưa thiết lập lịch làm việc cho ngày này",
    "holiday": "Ngày nghỉ, không nhận chấm công",
    "ambiguous_schedule": "Có nhiều ca cùng khớp thời gian chấm công",
    "outside_in_window": "Ngoài khoảng thời gian được phép Check-IN",
    "period_expired": "Lượt Check-IN đã hết hạn và thiếu lượt Check-OUT",
    "no_open_period": "Không có lượt Check-IN đang mở để ghi nhận Check-OUT",
    "outside_out_window": "Ngoài khoảng thời gian được phép Check-OUT",
    "out_window_expired": "Đã hết khoảng thời gian Check-OUT; lượt thiếu Check-OUT không được tính công",
    "day_boundary": "Đã sang ngày mới; lượt thiếu Check-OUT không được tính công",
    "period_not_open": "Lượt chấm công không còn mở",
    "period_not_found": "Không tìm thấy lượt chấm công",
}

SYSTEM_ACTORS = {
    "system": "Hệ thống",
    "kiosk": "Kiosk chấm công",
    "self_registration": "Người dùng tự đăng ký",
    "local_bootstrap": "Công cụ khởi tạo cục bộ",
    "local_console": "Công cụ quản trị cục bộ",
    "local_maintenance": "Công cụ bảo trì cục bộ",
    "local_import": "Công cụ nhập dữ liệu cục bộ",
    "admin": "Quản trị viên (nhật ký cũ, chưa xác định tài khoản)",
}

UNRESOLVED_DETAIL = "Chi tiết chưa xác định (dữ liệu không hợp lệ hoặc định dạng chưa hỗ trợ)."


def _mapping(value):
    return value if isinstance(value, Mapping) else {}


def _text(value, limit=200):
    if not isinstance(value, str):
        return ""
    # Keep display text bounded and remove line breaks and control characters.
    value = " ".join("".join(c for c in value[:4096] if c.isprintable() or c.isspace()).split())
    return value if len(value) <= limit else value[:limit - 1] + "…"


def _lookup(records, identifier):
    if not isinstance(identifier, str) or len(identifier) > 200:
        return {}
    return _mapping(_mapping(records).get(identifier))


def _known_identifier(identifier, records):
    if _lookup(records, identifier):
        return True
    if isinstance(identifier, str) and len(identifier) in (32, 36):
        try:
            UUID(identifier)
            return True
        except ValueError:
            pass
    return False


def _account_label(identifier, accounts):
    account = _lookup(accounts, identifier)
    if not account:
        return "Tài khoản chưa xác định"
    name = _text(account.get("display_name"), 100) or "Tài khoản"
    username = _text(account.get("username"), 100) or "chưa xác định"
    inactive = " · đã ngừng hoạt động" if account.get("active") in (False, 0) else ""
    return f"{name} (Tên đăng nhập: {username}){inactive}"


def _actor_label(actor, accounts):
    if _lookup(accounts, actor):
        return _account_label(actor, accounts)
    return SYSTEM_ACTORS.get(actor, "Người thực hiện chưa xác định") if isinstance(actor, str) else "Người thực hiện chưa xác định"


def _department_label(identifier, departments):
    department = _lookup(departments, identifier)
    name = _text(department.get("name"), 100)
    if not name:
        return "Phòng ban chưa xác định"
    inactive = " · đã ngừng hoạt động" if department.get("active") in (False, 0) else ""
    return name + inactive


def _detail(entry):
    raw = entry.get("detail", entry.get("detail_json"))
    if isinstance(raw, Mapping):
        return raw, None
    if isinstance(raw, str) and len(raw) <= 16384:
        if raw.lstrip().startswith(("{", "[")):
            try:
                return _mapping(json.loads(raw)), None
            except (ValueError, TypeError, RecursionError):
                return {}, None
        return {}, raw.strip()
    return {}, None


def _reason(value):
    return REASON_LABELS.get(value, "Lý do chưa xác định") if isinstance(value, str) else "Lý do chưa xác định"


def _day(value):
    if isinstance(value, str) and len(value) == 10:
        try:
            return date.fromisoformat(value).strftime("%d/%m/%Y")
        except ValueError:
            pass
    return "chưa xác định"


def _number(value, maximum=1_000_000_000):
    if type(value) not in (int, float):
        return None
    try:
        if not math.isfinite(value) or not 0 <= value <= maximum:
            return None
    except (ValueError, OverflowError):
        return None
    return f"{value:.8g}".replace(".", ",")


def _count(value):
    return str(value) if type(value) is int and 0 <= value <= 1_000_000_000 else None


def _time(value):
    if isinstance(value, str) and len(value) in (5, 8):
        try:
            return time.fromisoformat(value).isoformat(timespec="seconds")
        except ValueError:
            pass
    return "chưa xác định"


def _schedule_text(data):
    parts = [f"Ngày {_day(data.get('day'))}"]
    if data.get("holiday") is True:
        parts.append("ngày nghỉ")
    elif data.get("holiday") is False:
        shifts = data.get("shifts")
        if isinstance(shifts, list):
            parts.append(f"{len(shifts)} ca làm việc")
            for shift in shifts[:4]:
                shift = _mapping(shift)
                name = _text(shift.get("name"), 60) or "Ca chưa xác định tên"
                parts.append(f"{name}: {_time(shift.get('work_start'))}–{_time(shift.get('work_end'))}")
            if len(shifts) > 4:
                parts.append("còn các ca khác trong chi tiết kỹ thuật")
        else:
            parts.append("ca làm việc chưa xác định")
    else:
        parts.append("loại ngày chưa xác định")
    version = _count(data.get("version"))
    if version is not None:
        parts.append(f"phiên bản {version}")
    return "; ".join(parts) + "."


def present_audit_entry(entry, accounts_by_id, departments_by_id):
    """Return three display fields, without modifying entry or lookup values.

    Legacy strings and JSON-object details are supported. Unknown action/reason
    codes and arbitrary payload fields are never echoed into the default view.
    Missing identities are described as unresolved, never guessed from a name.
    """
    entry = _mapping(entry)
    action = entry.get("action")
    action = action if isinstance(action, str) else ""
    data, legacy = _detail(entry)
    detail = UNRESOLVED_DETAIL

    if action in ("account_created", "admin_recovered", "gallery_revoke", "account_deleted"):
        target = data.get("account_id", data.get("employee_id"))
        note = data.get("reason")
        if legacy:
            target, _, note = legacy.partition(":") if action == "account_deleted" else (legacy, "", "")
            target = target.strip()
            if not _known_identifier(target, accounts_by_id):
                note = None
        person = _account_label(target, accounts_by_id)
        verbs = {"account_created": "Tạo tài khoản", "admin_recovered": "Khôi phục mật khẩu cho",
                 "gallery_revoke": "Thu hồi dữ liệu khuôn mặt của", "account_deleted": "Xóa tài khoản"}
        detail = f"{verbs[action]}: {person}."
        if action == "account_deleted":
            detail += f" Lý do: {_text(note, 240) or 'chưa xác định'}."
    elif action == "account_updated":
        person = _account_label(data.get("account_id"), accounts_by_id)
        before, after = _mapping(data.get("before")), _mapping(data.get("after"))
        changes = []
        for field, label in (("display_name", "Tên"), ("username", "Tên đăng nhập"),
                             ("email", "Email"), ("gender", "Giới tính"),
                             ("department_name", "Phòng ban")):
            if field in before and field in after and before[field] != after[field]:
                old = _text(before[field], 200) or "chưa cung cấp"
                new = _text(after[field], 200) or "chưa cung cấp"
                changes.append(f"{label}: {old} → {new}")
        if data.get("password_changed") is True:
            changes.append("Mật khẩu: đã thay đổi (không hiển thị giá trị)")
        detail = f"Cập nhật {person}. " + ("; ".join(changes) + "." if changes else "Không có trường thay đổi được ghi nhận.")
    elif action == "department_created":
        identifier = data.get("department_id")
        if identifier is not None:
            name = _department_label(identifier, departments_by_id)
        else:
            name = _text(data.get("name", legacy), 100) or "Phòng ban chưa xác định"
        detail = f"Tạo phòng ban: {name}."
    elif action == "department_deleted":
        detail = f"Xóa phòng ban: {_department_label(data.get('department_id', legacy), departments_by_id)}."
    elif action == "enrollment_prepared":
        person = _account_label(data.get("account_id", entry.get("actor")), accounts_by_id)
        detail = f"Đã chuẩn bị dữ liệu khuôn mặt của {person}; chờ kiosk nạp và xác nhận."
    elif action == "gallery_ack":
        version = data.get("version", legacy)
        if isinstance(version, str) and version.isascii() and version.isdecimal() and len(version) <= 9:
            version = int(version)
        version = _count(version)
        detail = f"Kiosk đã nạp và xác nhận bộ dữ liệu khuôn mặt, phiên bản {version}." if version is not None else UNRESOLVED_DETAIL
    elif data:
        person = _account_label(data.get("employee_id", data.get("account_id")), accounts_by_id)
        day = _day(data.get("day"))
        if action == "schedule_set":
            detail = _schedule_text(data)
        elif action == "schedule_edit_rejected":
            detail = f"Ngày {day}: {_reason(data.get('reason'))}."
        elif action == "event_id_conflict":
            detail = f"{person}: {_reason('event_id_conflict')}."
        elif action == "attendance_rejected":
            attendance_action = {"IN": "Check-IN", "OUT": "Check-OUT"}.get(data.get("action")) if isinstance(data.get("action"), str) else None
            attempt = f"Chấm công {attendance_action}" if attendance_action else "Thao tác chấm công chưa xác định"
            detail = f"{person}; {attempt}: {_reason(data.get('reason'))}."
        elif action == "period_expired":
            detail = f"{person}; ngày {day}: {_reason(data.get('reason'))}."
        elif action == "day_finalized":
            credit, seconds = _number(data.get("credit")), _number(data.get("seconds"))
            detail = f"{person}; ngày {day}; công: {credit or 'chưa xác định'}; thời gian được tính: {seconds or 'chưa xác định'} giây."
        elif action == "period_closed_uncounted":
            detail = f"{person}; ngày {day}; đóng lượt và không tính công. Lý do: {_text(data.get('reason'), 240) or 'chưa xác định'}."
        elif action == "close_uncounted_rejected":
            detail = f"{_reason(data.get('reason'))}."
            note = _text(data.get("note"), 240)
            if note:
                detail += f" Lý do yêu cầu đóng: {note}."
        elif action == "gallery_legacy_import":
            count, version = _count(data.get("count")), _count(data.get("version"))
            detail = f"Đã nhập dữ liệu khuôn mặt cho {count or 'số lượng chưa xác định'} tài khoản; chờ kiosk xác nhận phiên bản {version or 'chưa xác định'}."
        elif action == "spoof_alert_reviewed":
            before, after = _mapping(data.get("before")), _mapping(data.get("after"))
            status = "Đã xem" if after.get("reviewed") is True else "Chưa xem"
            old_note = _text(before.get("note"), 300) or "trống"
            new_note = _text(after.get("note"), 300) or "trống"
            detail = f"Cảnh báo phiên {_text(data.get('session_id'), 128)}: {status}. Ghi chú: {old_note} → {new_note}. Công đã lưu được giữ nguyên."
        elif action == "pad_threshold_changed":
            old, new = _number(data.get("old"), 1), _number(data.get("new"), 1)
            detail = f"Ngưỡng PAD: {old or 'chưa xác định'} → {new or 'chưa xác định'}."
            if data.get("effective") == "next_session":
                detail += " Áp dụng từ phiên kiosk tiếp theo."
            if data.get("experimental") is True:
                detail += " Thiết lập thử nghiệm."

    return {
        "action_label": ACTION_LABELS.get(action, "Thao tác chưa xác định"),
        "actor_label": _actor_label(entry.get("actor"), accounts_by_id),
        "detail_text": detail,
    }
