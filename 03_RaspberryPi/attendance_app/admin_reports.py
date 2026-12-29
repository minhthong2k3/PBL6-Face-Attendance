"""Additive administrator views over existing attendance accounting.

These reports never create IN/OUT events, substitute an OUT, restore missing
credit, or alter an employee. Credit continues to come from AttendanceEngine;
lateness is descriptive information, not a new deduction rule.
"""

from __future__ import annotations

import calendar
from datetime import date, datetime, time, timedelta, timezone
import json
from itertools import islice
import re
from urllib.parse import quote

from .attendance import BUSINESS_TZ
from .audit_view import present_audit_entry
from .employee_purge import audit_row_ids


_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
_PERSON_COLUMNS = """a.id AS employee_id, a.display_name, a.username,
    a.email, a.active, d.name AS department_name"""


def _day(value):
    if not isinstance(value, str):
        raise ValueError("Ngày phải theo định dạng YYYY-MM-DD.")
    try:
        result = date.fromisoformat(value)
    except ValueError as exc:
        raise ValueError("Ngày phải theo định dạng YYYY-MM-DD.") from exc
    if result.isoformat() != value:
        raise ValueError("Ngày phải theo định dạng YYYY-MM-DD.")
    return result


def _month_days(month):
    if not isinstance(month, str) or not re.fullmatch(r"[0-9]{4}-[0-9]{2}", month):
        raise ValueError("Tháng phải theo định dạng YYYY-MM.")
    try:
        first = date.fromisoformat(month + "-01")
    except ValueError as exc:
        raise ValueError("Tháng phải theo định dạng YYYY-MM.") from exc
    return [first.replace(day=n).isoformat()
            for n in range(1, calendar.monthrange(first.year, first.month)[1] + 1)]


def _now(current):
    value = current() if callable(current) else current
    if not isinstance(value, datetime) or value.utcoffset() is None:
        raise ValueError("Thời gian báo cáo phải có múi giờ.")
    return value.astimezone(BUSINESS_TZ)


def _from_us(value):
    return (_EPOCH + timedelta(microseconds=value)).astimezone(BUSINESS_TZ)


def _person(row):
    # Explicit allowlist: do not pass account rows, hashes or enrollment metadata.
    return {name: row[name] for name in (
        "employee_id", "display_name", "username", "email", "department_name"
    )}


def audit_entries(engine):
    """Filter legacy employee records before applying the portal's 100-entry limit."""
    with engine.report_snapshot() as (db, _):
        hidden_accounts, hidden_attendance = set(), set()
        for row in db.execute("SELECT id FROM accounts WHERE role='employee' AND active=0"):
            account_ids, attendance_ids = audit_row_ids(db, row["id"])
            hidden_accounts.update(account_ids)
            hidden_attendance.update(attendance_ids)
        accounts = {row["id"]: dict(row) for row in db.execute(
            "SELECT id,display_name,username,active FROM accounts WHERE active=1")}
        departments = {row["id"]: dict(row) for row in db.execute(
            "SELECT id,name,active FROM departments")}
        entries = []
        for table, hidden in (("account_audit", hidden_accounts), ("attendance_audit", hidden_attendance)):
            rows = db.execute(f"SELECT * FROM {table} ORDER BY id DESC")
            for row in islice((row for row in rows if row["id"] not in hidden), 100):
                entry = dict(row)
                if "detail_json" in entry:
                    entry["detail"] = json.loads(entry.pop("detail_json"))
                stamp = datetime.fromisoformat(entry.get("at") or entry["occurred_at"])
                if stamp.tzinfo is None:
                    stamp = stamp.replace(tzinfo=timezone.utc)
                entry["at"] = stamp.astimezone(BUSINESS_TZ).isoformat()
                entries.append(entry)
    entries = sorted(entries, key=lambda e: datetime.fromisoformat(e["at"]), reverse=True)[:100]
    for entry in entries:
        entry.update(present_audit_entry(entry, accounts, departments))
    return entries


def _evidence_ids(db, day, now):
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table'"
                      " AND name='kiosk_evidence'").fetchone():
        return set()
    result = set()
    # Read metadata only, never load the JPEG into a report response.
    for row in db.execute("""
        SELECT k.event_id, k.expires_at FROM kiosk_evidence k
        JOIN attendance_events e ON e.event_id=k.event_id
            AND e.employee_id=k.employee_id
        WHERE e.day=? AND k.jpeg IS NOT NULL AND length(k.jpeg)>0
    """, (day,)):
        try:
            expires = datetime.fromisoformat(row["expires_at"])
            if expires.utcoffset() is not None and expires > now:
                result.add(row["event_id"])
        except (ValueError, TypeError):
            # A malformed/expired image must not make the attendance rows vanish.
            continue
    return result


def dashboard_details(store, engine, day, current):
    """Three additional tables; a completed row means one real IN/OUT pair.

    Active employees only, as on the existing dashboard. A person can have both
    completed pairs and a currently open pair. Missing OUTs appear in neither
    completed nor not-checked-in; the existing missing-OUT view remains the
    authority for those cases.
    """
    _day(day)
    # The engine owns the same SQLite database as Store. Reuse its transaction
    # and accounting primitives so each report has one clock sample, one
    # reconciliation and one consistent snapshot, even at midnight.
    with engine._transaction() as db:
        now = _now(current)
        engine._reconcile(db, now)
        people = db.execute(f"""
            SELECT {_PERSON_COLUMNS} FROM accounts a
            LEFT JOIN departments d ON d.id=a.department_id
            WHERE a.role='employee' AND a.active=1
            ORDER BY a.display_name COLLATE NOCASE, a.id
        """).fetchall()
        periods = db.execute(f"""
            SELECT {_PERSON_COLUMNS}, p.period_id, p.status, p.in_us, p.out_us,
                e_in.event_id AS in_event_id, e_out.event_id AS out_event_id
            FROM attendance_periods p JOIN accounts a ON a.id=p.employee_id
            LEFT JOIN departments d ON d.id=a.department_id
            LEFT JOIN attendance_events e_in
                ON e_in.period_id=p.period_id AND e_in.action='IN'
            LEFT JOIN attendance_events e_out
                ON e_out.period_id=p.period_id AND e_out.action='OUT'
            WHERE p.day=? AND a.role='employee' AND a.active=1
            ORDER BY p.in_us, p.period_id
        """, (day,)).fetchall()
        checked_in = {row[0] for row in db.execute(
            "SELECT DISTINCT employee_id FROM attendance_events"
            " WHERE day=? AND action='IN'", (day,))}
        evidence_ids = _evidence_ids(db, day, now)

    working, checked_out = [], []
    for row in periods:
        if row["status"] not in ("open", "completed"):
            continue
        started = _from_us(row["in_us"])
        finished = _from_us(row["out_us"]) if row["out_us"] is not None else None
        event_id = row["in_event_id"] if row["status"] == "open" else row["out_event_id"]
        evidence_event_id = event_id if event_id in evidence_ids else None
        item = {
            **_person(row), "period_id": row["period_id"],
            "in_at": started.isoformat(),
            "out_at": finished.isoformat() if finished else None,
            "elapsed_seconds": max(0, int(((finished or now) - started).total_seconds())),
            "evidence_event_id": evidence_event_id,
            "evidence_url": ("/api/evidence/" + quote(evidence_event_id, safe="")
                             if evidence_event_id else None),
        }
        (working if row["status"] == "open" else checked_out).append(item)
    return {
        "day": day, "server_now": now.isoformat(),
        "working": working, "checked_out": checked_out,
        "not_checked_in": [_person(person) for person in people
                           if person["employee_id"] not in checked_in],
    }


def schedule_month(engine, month):
    """Return configured dates, including unconfigured dates and real holidays.

    There is deliberately no implicit weekend or holiday policy here.
    """
    days = _month_days(month)
    with engine._transaction() as db:
        now = engine._now()
        engine._reconcile(db, now)
        schedules = [engine._schedule(db, day) for day in days]
    return {"month": month, "days": schedules}


def _lateness(db, days):
    """Use the working hours in effect at the employee's first IN for that shift."""
    periods = db.execute("""
        SELECT employee_id, day, json_extract(shift_json, '$.work_start') AS work_start,
               MIN(in_us) AS first_in_us
        FROM attendance_periods WHERE day BETWEEN ? AND ?
        GROUP BY employee_id, day, shift_name, work_start, json_extract(shift_json, '$.work_end')
    """, (days[0], days[-1]))
    late = {}
    for period in periods:
        planned = datetime.combine(_day(period["day"]), time.fromisoformat(period["work_start"]),
                                   BUSINESS_TZ)
        seconds = max(0, (_from_us(period["first_in_us"]) - planned).total_seconds())
        key = (period["employee_id"], period["day"])
        late[key] = late.get(key, 0) + seconds
    return late


def month_matrix(store, engine, month, current, employee_id=None):
    """Rectangular month report without changing the engine's credit semantics.

    Reports cover active employees. Today's completed-pair credit is separate
    from finalized month totals.
    """
    days = _month_days(month)
    with engine._transaction() as db:
        now = _now(current)
        today = now.date().isoformat()
        engine._reconcile(db, now)
        people = db.execute(f"""
            SELECT {_PERSON_COLUMNS} FROM accounts a
            LEFT JOIN departments d ON d.id=a.department_id
            WHERE a.role='employee' AND a.active=1
            ORDER BY a.display_name COLLATE NOCASE, a.id
        """).fetchall()
        if employee_id is not None:
            people = [person for person in people if person["employee_id"] == employee_id]
            if not people:
                raise ValueError("Không tìm thấy nhân viên.")
        lateness = _lateness(db, days)
        schedules = {day: engine._schedule(db, day) for day in days}
        saved = {(row["employee_id"], row["day"]): json.loads(row["summary_json"])
                 for row in db.execute(
                     "SELECT employee_id,day,summary_json FROM attendance_daily_summaries"
                     " WHERE day BETWEEN ? AND ?", (days[0], days[-1]))}
        rows = []
        for person in people:
            cells = []
            for day in days:
                if day > today:
                    cells.append({"day": day, "credit": None, "seconds": 0,
                                  "finalized": False, "future": True,
                                  "holiday": schedules[day]["holiday"],
                                  "late_seconds": 0, "missing_count": 0})
                    continue
                # Exactly the same saved-summary-first policy and calculator as
                # engine.summary(), without opening/reconciling a transaction
                # for each employee and date.
                summary = saved.get((person["employee_id"], day))
                if summary is None:
                    summary = engine._compute_summary(db, person["employee_id"], day, day < today)
                cells.append({
                    "day": day, "credit": summary["credit"], "seconds": summary["seconds"],
                    "finalized": summary["finalized"], "future": False,
                    "holiday": summary["holiday"],
                    "late_seconds": lateness.get((person["employee_id"], day), 0),
                    "missing_count": sum(shift["missing_out_count"] for shift in summary["shifts"]),
                })
            rows.append({
                "employee_id": person["employee_id"], "display_name": person["display_name"],
                "username": person["username"], "active": bool(person["active"]), "days": cells,
                "total_finalized": sum(cell["credit"] for cell in cells if cell["finalized"]),
                "today_provisional": sum(cell["credit"] for cell in cells if cell["day"] == today),
                "total_late_seconds": sum(cell["late_seconds"] for cell in cells),
            })
    return {"month": month, "days": days, "rows": rows}
