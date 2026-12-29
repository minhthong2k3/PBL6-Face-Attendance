"""Local attendance rules, SQLite persistence, and exact UTC+7 accounting.

Only the trusted local kiosk/server may call ``record``. The clock is injectable
for tests, never supplied by a request. Transactions acquire the SQLite write
lock before sampling the server clock; acceptance is committed before returning.
No method creates a substitute OUT, restores a missing pair, or adjusts credit.
"""

from __future__ import annotations

from contextlib import contextmanager
from datetime import date, datetime, time, timedelta, timezone
import hashlib
import json
from pathlib import Path
import re
import sqlite3
import threading
import uuid


BUSINESS_TZ = timezone(timedelta(hours=7))
_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
_TIME_FIELDS = (
    "in_open", "in_close", "work_start", "work_end", "out_open", "out_close"
)


def _json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _day(value):
    if not isinstance(value, str):
        raise ValueError("day must be YYYY-MM-DD")
    try:
        parsed = date.fromisoformat(value)
    except ValueError as exc:
        raise ValueError("day must be YYYY-MM-DD") from exc
    if parsed.isoformat() != value:
        raise ValueError("day must be YYYY-MM-DD")
    return parsed


def _us(value):
    delta = value.astimezone(timezone.utc) - _EPOCH
    return (delta.days * 86400 + delta.seconds) * 1_000_000 + delta.microseconds


def _iso(value):
    return value.astimezone(BUSINESS_TZ).isoformat(timespec="microseconds")


def _from_us(value):
    return _iso(_EPOCH + timedelta(microseconds=value))


def _seconds(value):
    return value // 1_000_000 if value % 1_000_000 == 0 else value / 1_000_000


def _at(day, value):
    return datetime.combine(_day(day), time.fromisoformat(value), BUSINESS_TZ)


def merge_intervals(intervals):
    """Return merged half-open integer intervals; empty intervals add nothing."""
    merged = []
    for start, end in sorted((a, b) for a, b in intervals if b > a):
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(end, merged[-1][1]))
        else:
            merged.append((start, end))
    return merged


class AttendanceEngine:
    """SQLite attendance service independent of account and gallery tables."""

    def __init__(self, db_path, clock=None):
        self.db_path = str(db_path)
        self.clock = clock or (lambda: datetime.now(BUSINESS_TZ))
        self._lock = threading.RLock()
        if self.db_path != ":memory:":
            Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(
            self.db_path, timeout=30, isolation_level=None, check_same_thread=False
        )
        self._db.row_factory = sqlite3.Row
        self._db.execute("PRAGMA foreign_keys = ON")
        self._db.execute("PRAGMA busy_timeout = 30000")
        self._db.execute("PRAGMA journal_mode = WAL")
        self._db.executescript(
            """
            CREATE TABLE IF NOT EXISTS attendance_schedules (
                day TEXT PRIMARY KEY,
                holiday INTEGER NOT NULL CHECK(holiday IN (0, 1)),
                shifts_json TEXT NOT NULL,
                version INTEGER NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS attendance_schedule_snapshots (
                day TEXT PRIMARY KEY,
                holiday INTEGER NOT NULL,
                shifts_json TEXT NOT NULL,
                version INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS attendance_periods (
                period_id TEXT PRIMARY KEY,
                employee_id TEXT NOT NULL,
                day TEXT NOT NULL,
                shift_name TEXT NOT NULL,
                schedule_version INTEGER NOT NULL,
                shift_json TEXT,
                status TEXT NOT NULL CHECK(status IN
                    ('open', 'completed', 'expired', 'closed_uncounted')),
                in_us INTEGER NOT NULL,
                out_us INTEGER,
                expires_us INTEGER NOT NULL,
                midnight_us INTEGER NOT NULL,
                processed_us INTEGER,
                close_reason TEXT,
                CHECK((status = 'completed' AND out_us IS NOT NULL AND out_us >= in_us)
                   OR (status != 'completed' AND out_us IS NULL))
            );
            CREATE UNIQUE INDEX IF NOT EXISTS attendance_one_open_per_employee
                ON attendance_periods(employee_id) WHERE status = 'open';
            CREATE INDEX IF NOT EXISTS attendance_period_day_employee
                ON attendance_periods(day, employee_id);
            CREATE TABLE IF NOT EXISTS attendance_events (
                event_id TEXT PRIMARY KEY,
                employee_id TEXT NOT NULL,
                action TEXT NOT NULL CHECK(action IN ('IN', 'OUT')),
                period_id TEXT NOT NULL REFERENCES attendance_periods(period_id),
                day TEXT NOT NULL,
                shift_name TEXT NOT NULL,
                schedule_version INTEGER NOT NULL,
                occurred_us INTEGER NOT NULL
            );
            CREATE UNIQUE INDEX IF NOT EXISTS attendance_period_action
                ON attendance_events(period_id, action);
            CREATE TABLE IF NOT EXISTS attendance_requests (
                event_id TEXT PRIMARY KEY,
                employee_id TEXT NOT NULL,
                action TEXT NOT NULL,
                result_json TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS attendance_retired_requests (
                key_hash TEXT PRIMARY KEY
            );
            CREATE TABLE IF NOT EXISTS attendance_daily_summaries (
                employee_id TEXT NOT NULL,
                day TEXT NOT NULL,
                summary_json TEXT NOT NULL,
                finalized_at TEXT NOT NULL,
                PRIMARY KEY(employee_id, day)
            );
            CREATE TABLE IF NOT EXISTS attendance_audit (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                action TEXT NOT NULL,
                actor TEXT NOT NULL,
                occurred_at TEXT NOT NULL,
                detail_json TEXT NOT NULL
            );
            """
        )
        self._migrate_period_shifts()
        self._migrate_shift_versions()
        self.reconcile()

    def _migrate_period_shifts(self):
        """Capture the legacy rules for existing check-ins before any schedule is replaced."""
        with self._transaction() as db:
            columns = {row["name"] for row in db.execute("PRAGMA table_info(attendance_periods)")}
            if "shift_json" not in columns:
                db.execute("ALTER TABLE attendance_periods ADD COLUMN shift_json TEXT")
            days = db.execute(
                "SELECT DISTINCT day FROM attendance_periods WHERE shift_json IS NULL"
            ).fetchall()
            for day_row in days:
                day = day_row["day"]
                # Before editable schedules, each snapshot kept all accepted shifts
                # unchanged. It takes precedence over the mutable calendar row.
                rows = db.execute(
                    "SELECT shifts_json, 0 AS priority FROM attendance_schedule_snapshots WHERE day=?"
                    " UNION ALL SELECT shifts_json, 1 FROM attendance_schedules WHERE day=? ORDER BY priority",
                    (day, day),
                )
                for row in rows:
                    for shift in json.loads(row["shifts_json"]):
                        db.execute(
                            "UPDATE attendance_periods SET shift_json=?"
                            " WHERE day=? AND shift_name=? AND shift_json IS NULL",
                            (_json(shift), day, shift["name"]),
                        )
                if db.execute(
                    "SELECT 1 FROM attendance_periods WHERE day=? AND shift_json IS NULL LIMIT 1",
                    (day,),
                ).fetchone():
                    raise ValueError(f"Cannot recover the original shift for attendance on {day}")

    def _migrate_shift_versions(self):
        """Link each historical period's (day, revision, name) to its schedule row."""
        with self._transaction() as db:
            if db.execute("SELECT 1 FROM sqlite_master WHERE type='table'"
                          " AND name='attendance_shift_versions'").fetchone():
                return
            db.execute("CREATE TABLE attendance_shift_versions ("
                       "day TEXT NOT NULL, version INTEGER NOT NULL, name TEXT NOT NULL,"
                       " shift_id TEXT NOT NULL, PRIMARY KEY(day,version,name))")
            # Older clients could retain a row by name only. A missing revision or
            # a removed then reused name cannot establish continuity between shifts.
            history = db.execute("""
                WITH history(day,version,shifts,priority) AS (
                    SELECT json_extract(detail_json,'$.day'),json_extract(detail_json,'$.version'),
                           json_extract(detail_json,'$.shifts'),0 FROM attendance_audit
                     WHERE action='schedule_set' AND json_valid(detail_json)
                    UNION ALL SELECT day,version,shifts_json,1 FROM attendance_schedule_snapshots
                    UNION ALL SELECT day,version,shifts_json,2 FROM attendance_schedules
                ) SELECT day,version,shifts FROM history WHERE day IS NOT NULL
                    AND version IS NOT NULL AND shifts IS NOT NULL
                    ORDER BY day,version,priority DESC
            """)
            previous_day, previous_version, previous_keys = None, None, {}
            for day, version, encoded in history:
                if (day, version) == (previous_day, previous_version):
                    continue
                if day != previous_day or version != previous_version + 1:
                    previous_keys = {}
                keys = {s["name"]: previous_keys.get(s["name"]) or uuid.uuid4().hex
                        for s in json.loads(encoded)}
                self._store_shift_keys(db, day, version, keys)
                previous_day, previous_version, previous_keys = day, version, keys

    @staticmethod
    def _store_shift_keys(db, day, version, keys):
        db.executemany("INSERT INTO attendance_shift_versions(day,version,name,shift_id)"
                       " VALUES (?,?,?,?)",
                       ((day, version, name, key) for name, key in keys.items()))

    def close(self):
        with self._lock:
            self._db.close()

    @contextmanager
    def _transaction(self):
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                yield self._db
                self._db.execute("COMMIT")
            except BaseException:
                self._db.execute("ROLLBACK")
                raise

    def _now(self):
        value = self.clock()
        if not isinstance(value, datetime) or value.utcoffset() is None:
            raise ValueError("clock must return a timezone-aware datetime")
        return value.astimezone(BUSINESS_TZ)

    @contextmanager
    def report_snapshot(self):
        """Keep all parts of one report on one reconciled database/clock view.

        Call the private read helpers inside this context; public methods open
        their own transaction and must not be nested here.
        """
        with self._transaction() as db:
            now = self._now()
            self._reconcile(db, now)
            yield db, now

    def _audit(self, db, action, actor, now, detail):
        db.execute(
            "INSERT INTO attendance_audit(action, actor, occurred_at, detail_json)"
            " VALUES (?, ?, ?, ?)",
            (action, actor, _iso(now), _json(detail)),
        )

    @staticmethod
    def _validate_shifts(shifts):
        if not isinstance(shifts, list):
            raise ValueError("shifts must be a list")
        normalized = []
        names = set()
        for raw in shifts:
            if not isinstance(raw, dict):
                raise ValueError("each shift must be an object")
            name = raw.get("name")
            if not isinstance(name, str) or not name.strip() or len(name.strip()) > 100:
                raise ValueError("each shift needs a name of 1-100 characters")
            name = name.strip()
            if name in names:
                raise ValueError("shift names must be unique")
            names.add(name)
            shift = {"name": name}
            for key in _TIME_FIELDS:
                value = raw.get(key)
                if not isinstance(value, str) or not re.fullmatch(
                    r"\d{2}:\d{2}(?::\d{2})?", value
                ):
                    raise ValueError(f"{key} must be HH:MM or HH:MM:SS within the day")
                try:
                    shift[key] = time.fromisoformat(value).isoformat(timespec="seconds")
                except ValueError as exc:
                    raise ValueError(f"invalid {key}; shifts cannot cross midnight") from exc
            if shift["in_open"] > shift["in_close"]:
                raise ValueError("IN open must be no later than IN close")
            if shift["out_open"] > shift["out_close"]:
                raise ValueError("OUT open must be no later than OUT close")
            if shift["work_start"] >= shift["work_end"]:
                raise ValueError("work duration must be positive within one day")
            if shift["in_open"] > shift["out_close"]:
                raise ValueError("IN and OUT windows cannot be in reverse order")
            if shift["in_close"] > shift["out_close"]:
                raise ValueError("IN close cannot be after OUT close")
            if shift["in_open"] >= shift["work_end"] or shift["out_close"] <= shift["work_start"]:
                raise ValueError("windows must allow some attendance during work")
            normalized.append(shift)
        # Check every interval via sorted neighbors, not adjacent input rows.
        for kind in ("work", "in", "out"):
            start, end = ("work_start", "work_end") if kind == "work" else (kind + "_open", kind + "_close")
            ordered = sorted(normalized, key=lambda item: item[start])
            for left, right in zip(ordered, ordered[1:]):
                overlap = right[start] < left[end] if kind == "work" else right[start] <= left[end]
                if overlap:
                    if kind == "work":
                        raise ValueError("work intervals cannot overlap")
                    raise ValueError(f"ambiguous overlapping {kind.upper()} windows")
        return sorted(normalized, key=lambda shift: (shift["work_start"], shift["name"]))

    def set_schedule(self, day, shifts, holiday=False, actor="admin", expected_version=None,
                     *, shift_origins=None):
        _day(day)
        if not isinstance(holiday, bool):
            raise ValueError("holiday must be a boolean")
        normalized = self._validate_shifts(shifts)
        if shift_origins is not None:
            if expected_version is None or not isinstance(shift_origins, list) or len(shift_origins) != len(shifts):
                raise ValueError("Mỗi buổi cần khớp với một dòng trong phiên bản lịch đang sửa.")
            if any(name is not None and not isinstance(name, str) for name in shift_origins):
                raise ValueError("Thông tin buổi gốc không hợp lệ.")
            origins = {s["name"].strip(): old for s, old in zip(shifts, shift_origins)}
        shifts = normalized
        with self._transaction() as db:
            now = self._now()
            self._reconcile(db, now)
            current = self._schedule(db, day)
            current_keys = dict(db.execute(
                "SELECT name,shift_id FROM attendance_shift_versions WHERE day=? AND version=?",
                (day, current["version"])))
            if shift_origins is None:
                origins = {s["name"]: s["name"] if s["name"] in current_keys else None for s in shifts}
            if (current["configured"] and current["holiday"] == holiday and current["shifts"] == shifts
                    and all(name == old for name, old in origins.items())):
                return {"status": "accepted", "reason": "schedule_saved", **current}
            if expected_version is not None and expected_version != current["version"]:
                self._audit(db, "schedule_edit_rejected", actor, now, {
                    "day": day, "reason": "schedule_conflict", "version": current["version"],
                })
                return {"status": "rejected", "reason": "schedule_conflict", **current}
            retained = [old for old in origins.values() if old is not None]
            if len(set(retained)) != len(retained) or any(old not in current_keys for old in retained):
                raise ValueError("Danh sách buổi gốc không còn khớp với lịch đang sửa.")
            keys = {name: current_keys[old] if old is not None else uuid.uuid4().hex
                    for name, old in origins.items()}
            removed = set(current_keys.values()) - set(keys.values())
            version = current["version"] + 1
            db.execute(
                "INSERT INTO attendance_schedules(day,holiday,shifts_json,version,updated_at)"
                " VALUES (?, ?, ?, ?, ?) ON CONFLICT(day) DO UPDATE SET"
                " holiday=excluded.holiday,shifts_json=excluded.shifts_json,"
                " version=excluded.version,updated_at=excluded.updated_at",
                (day, int(holiday), _json(shifts), version, _iso(now)),
            )
            self._store_shift_keys(db, day, version, keys)
            if removed:
                self._purge_removed_shifts(db, day, removed, now)
            self._audit(db, "schedule_set", actor, now, {
                "day": day, "holiday": holiday, "shifts": shifts, "version": version,
                "mode": "replace",
            })
            return {"status": "accepted", "reason": "schedule_saved",
                    **self._schedule(db, day)}

    def _purge_removed_shifts(self, db, day, removed, now):
        from .shift_evidence import purge_eventless_alerts
        purge_eventless_alerts(db, removed, now)
        periods = db.execute("""
            SELECT p.period_id FROM attendance_periods p JOIN attendance_shift_versions v
              ON v.day=p.day AND v.version=p.schedule_version AND v.name=p.shift_name
            WHERE p.day=? AND v.shift_id IN (SELECT value FROM json_each(?))
        """, (day, _json(sorted(removed)))).fetchall()
        self._purge_periods(db, day, [row[0] for row in periods], now)

    def _purge_periods(self, db, day, period_ids, now=None):
        """Erase an already resolved set of periods and refresh this day's payroll."""
        if not period_ids:
            return
        period_ids = _json(period_ids)
        linked_period = "period_id IN (SELECT value FROM json_each(?))"
        if db.execute("SELECT 1 FROM json_each(?) ids WHERE NOT EXISTS (SELECT 1 FROM"
                      " attendance_periods p WHERE p.period_id=ids.value AND p.day=?) LIMIT 1",
                      (period_ids, day)).fetchone():
            raise ValueError("Lượt chấm cần xóa không thuộc ngày đang sửa.")
        finalized_people = db.execute(
            "SELECT DISTINCT s.employee_id FROM attendance_daily_summaries s"
            " JOIN attendance_periods p ON p.employee_id=s.employee_id AND p.day=s.day"
            " WHERE s.day=? AND p." + linked_period, (day, period_ids)).fetchall()
        event_ids = [row[0] for row in db.execute(
            "SELECT event_id FROM attendance_events WHERE " + linked_period, (period_ids,))]
        # Rejected attempts can also point to an accepted period that is going away.
        request_ids = [row[0] for row in db.execute("""
            SELECT event_id FROM attendance_requests
            WHERE json_extract(result_json,'$.period_id') IN (SELECT value FROM json_each(?))
               OR event_id IN (SELECT value FROM json_each(?))
        """, (period_ids, _json(event_ids)))]
        from .shift_evidence import purge_shift_evidence
        purge_shift_evidence(db, event_ids, now or self._now())
        db.executemany("INSERT OR IGNORE INTO attendance_retired_requests(key_hash) VALUES (?)",
                       ((hashlib.sha256(i.encode()).hexdigest(),) for i in set(event_ids + request_ids)))
        db.execute("DELETE FROM attendance_audit WHERE json_valid(detail_json) AND (json_extract(detail_json,'$.period_id')"
                   " IN (SELECT value FROM json_each(?)) OR json_extract(detail_json,'$.event_id')"
                   " IN (SELECT value FROM json_each(?)))", (period_ids, _json(request_ids)))
        db.executemany("DELETE FROM attendance_requests WHERE event_id=?", ((i,) for i in request_ids))
        db.execute("DELETE FROM attendance_events WHERE " + linked_period, (period_ids,))
        db.execute("DELETE FROM attendance_periods WHERE " + linked_period, (period_ids,))
        # Rebuild finalized totals for this date too. Live reports use the remaining
        # periods directly. Leave other days' payroll and finalization stamps alone.
        for row in finalized_people:
            employee = row["employee_id"]
            remains = db.execute("SELECT 1 FROM attendance_periods WHERE employee_id=? AND day=? LIMIT 1",
                                 (employee, day)).fetchone()
            if remains:
                summary = self._compute_summary(db, employee, day, True)
                db.execute("UPDATE attendance_daily_summaries SET summary_json=? WHERE employee_id=? AND day=?",
                           (_json(summary), employee, day))
            else:
                db.execute("DELETE FROM attendance_daily_summaries WHERE employee_id=? AND day=?",
                           (employee, day))

    def _schedule(self, db, day):
        row = db.execute("SELECT * FROM attendance_schedules WHERE day=?", (day,)).fetchone()
        return {
            "day": day,
            "holiday": bool(row["holiday"]) if row else False,
            "shifts": json.loads(row["shifts_json"]) if row else [],
            "version": row["version"] if row else 0,
            "configured": row is not None,
            "frozen": False, "day_closed": False, "can_append_shifts": True, "locked_shift_names": [],
        }

    def get_schedule(self, day):
        _day(day)
        with self._transaction() as db:
            now = self._now()
            self._reconcile(db, now)
            return self._schedule(db, day)

    def record(self, event_id, employee_id, action, *, admission_check=None, on_accept=None):
        """Trusted local writer only; optional hooks run inside the same transaction.

        Browser input must never supply either hook. A failed evidence write rolls
        back the event and period as well. Retries return the durable original result.
        """
        for field, value in (("event_id", event_id), ("employee_id", employee_id)):
            if not isinstance(value, str) or not value.strip() or len(value) > 200:
                raise ValueError(f"{field} must be a nonempty string of at most 200 characters")
        if not isinstance(action, str) or len(action) > 32:
            raise ValueError("action must be AUTO, IN or OUT")
        with self._transaction() as db:
            now = self._now()
            now_us = _us(now)
            today = now.date().isoformat()
            self._reconcile(db, now)
            existing = db.execute(
                "SELECT * FROM attendance_requests WHERE event_id = ?", (event_id,)
            ).fetchone()
            if existing:
                saved = json.loads(existing["result_json"])
                requested = "AUTO" if saved.get("automatic") else existing["action"]
                if existing["employee_id"] == employee_id and requested == action:
                    return saved
                self._audit(db, "event_id_conflict", "kiosk", now, {
                    "event_id": event_id, "employee_id": employee_id, "action": action,
                })
                return {
                    "status": "rejected", "reason": "event_id_conflict",
                    "event_id": event_id, "employee_id": employee_id, "action": action,
                    "period_id": None, "occurred_at": _iso(now),
                }
            # Resolve once per employee, under the write lock and AFTER replay
            # detection. The normal IN/OUT writers still enforce all windows.
            automatic = action == "AUTO"
            if automatic:
                action = "OUT" if self._live_period(db, employee_id, now) else "IN"
            result = {
                "status": "rejected", "reason": "", "event_id": event_id,
                "employee_id": employee_id, "action": action,
                "period_id": None, "occurred_at": _iso(now),
            }
            if automatic:
                result["automatic"] = True  # Keep the request mode for retries, the action stays IN/OUT.
            if db.execute("SELECT 1 FROM attendance_retired_requests WHERE key_hash=?",
                          (hashlib.sha256(event_id.encode()).hexdigest(),)).fetchone():
                result["reason"] = "shift_removed"
                return result
            latest = db.execute(
                "SELECT MAX(occurred_us) AS occurred_us FROM attendance_events"
                " WHERE employee_id = ?", (employee_id,)
            ).fetchone()["occurred_us"]
            if admission_check is not None and not admission_check(db):
                result["reason"] = "admission_revoked"
                # A stale frame is not a durable business decision. A fresh
                # observation may retry this same idempotency key in-session.
                return result
            elif action not in ("IN", "OUT"):
                result["reason"] = "invalid_action"
            elif latest is not None and now_us < latest:
                result["reason"] = "clock_regression"
            elif db.execute(
                "SELECT 1 FROM attendance_daily_summaries WHERE employee_id = ? AND day = ?",
                (employee_id, today),
            ).fetchone():
                result["reason"] = "day_finalized"
            elif action == "IN":
                self._record_in(db, result, now)
            else:
                self._record_out(db, result, now)
            if result["status"] == "accepted" and on_accept is not None:
                on_accept(db, result)
            db.execute(
                "INSERT INTO attendance_requests(event_id,employee_id,action,result_json)"
                " VALUES (?, ?, ?, ?)", (event_id, employee_id, action, _json(result))
            )
            if result["status"] == "rejected":
                self._audit(db, "attendance_rejected", "kiosk", now, result)
        return result

    @staticmethod
    def _live_period(db, employee_id, now):
        period = db.execute("SELECT * FROM attendance_periods WHERE employee_id=? AND status='open'",
                            (employee_id,)).fetchone()
        if period and _us(now) <= period['expires_us'] and _us(now) < period['midnight_us']:
            return period
        return None

    def seconds_until_window(self, employee_id, action, remaining):
        wait = self.window_wait(employee_id, action, remaining)
        return wait[1] if wait else None

    def window_wait(self, employee_id, action, remaining):
        """Read-only (action, seconds) hint. Never authorizes or persists a write.

        Uses the current server clock and the OUT period's schedule snapshot.
        Opening exactly at the session deadline is too late for admission.
        """
        if remaining <= 0 or action not in {'AUTO', 'IN', 'OUT'}:
            return None
        with self._lock:
            db, now = self._db, self._now()
            today = now.date().isoformat()
            if db.execute('SELECT 1 FROM attendance_daily_summaries WHERE employee_id=? AND day=?',
                          (employee_id, today)).fetchone():
                return None
            period = self._live_period(db, employee_id, now)
            if action == 'AUTO':
                action = 'OUT' if period else 'IN'
            if action == 'IN':
                if period:
                    return None
                schedule = self._schedule(db, today)
                if not schedule['configured'] or schedule['holiday']:
                    return None
                if any(_at(today, s['in_open']) <= now <= _at(today, s['in_close']) for s in schedule['shifts']):
                    return None
                openings = [_at(today, s['in_open']) for s in schedule['shifts']]
            else:
                if not period or period['day'] != today:
                    return None
                shift = json.loads(period['shift_json'])
                openings = [_at(today, shift['out_open'])]
            waits = [(opening - now).total_seconds() for opening in openings]
            wait = min((delay for delay in waits if 0 < delay < remaining), default=None)
            return (action, wait) if wait is not None else None

    def _record_in(self, db, result, now):
        today = now.date().isoformat()
        opened = db.execute(
            "SELECT period_id FROM attendance_periods WHERE employee_id = ? AND status = 'open'",
            (result["employee_id"],),
        ).fetchone()
        if opened:
            result.update(reason="already_open", period_id=opened["period_id"])
            return
        schedule = self._schedule(db, today)
        if not schedule["configured"]:
            result["reason"] = "schedule_not_configured"
            return
        if schedule["holiday"]:
            result["reason"] = "holiday"
            return
        matches = [
            shift for shift in schedule["shifts"]
            if _at(today, shift["in_open"]) <= now <= _at(today, shift["in_close"])
        ]
        if len(matches) != 1:
            result["reason"] = "ambiguous_schedule" if matches else "outside_in_window"
            return
        shift = matches[0]
        period_id = uuid.uuid4().hex
        midnight = datetime.combine(now.date() + timedelta(days=1), time(), BUSINESS_TZ)
        db.execute(
            "INSERT INTO attendance_periods(period_id,employee_id,day,shift_name,"
            "schedule_version,shift_json,status,in_us,expires_us,midnight_us)"
            " VALUES (?, ?, ?, ?, ?, ?, 'open', ?, ?, ?)",
            (period_id, result["employee_id"], today, shift["name"], schedule["version"], _json(shift),
             _us(now), _us(_at(today, shift["out_close"])), _us(midnight)),
        )
        result.update(status="accepted", reason="in_recorded", period_id=period_id)
        self._insert_event(db, result, today, shift["name"], schedule["version"], now)

    def _record_out(self, db, result, now):
        today = now.date().isoformat()
        period = db.execute(
            "SELECT * FROM attendance_periods WHERE employee_id = ? AND status = 'open'",
            (result["employee_id"],),
        ).fetchone()
        if period is None:
            previous = db.execute(
                "SELECT period_id,status FROM attendance_periods WHERE employee_id = ?"
                " AND day = ? ORDER BY in_us DESC, rowid DESC LIMIT 1",
                (result["employee_id"], today),
            ).fetchone()
            if previous and previous["status"] == "expired":
                result.update(reason="period_expired", period_id=previous["period_id"])
            else:
                result["reason"] = "no_open_period"
            return
        result["period_id"] = period["period_id"]
        shift = json.loads(period["shift_json"])
        if period["day"] != today or not (
            _at(today, shift["out_open"]) <= now <= _at(today, shift["out_close"])
        ):
            result["reason"] = "outside_out_window"
            return
        if _us(now) < period["in_us"]:
            result["reason"] = "clock_regression"
            return
        db.execute(
            "UPDATE attendance_periods SET status = 'completed', out_us = ?, processed_us = ?"
            " WHERE period_id = ? AND status = 'open'",
            (_us(now), _us(now), period["period_id"]),
        )
        result.update(status="accepted", reason="out_recorded")
        self._insert_event(db, result, today, shift["name"], period["schedule_version"], now)

    @staticmethod
    def _insert_event(db, result, day, shift_name, version, now):
        db.execute(
            "INSERT INTO attendance_events(event_id,employee_id,action,period_id,day,"
            "shift_name,schedule_version,occurred_us) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (result["event_id"], result["employee_id"], result["action"], result["period_id"],
             day, shift_name, version, _us(now)),
        )

    def _reconcile(self, db, now):
        now_us = _us(now)
        today = now.date().isoformat()
        expired = db.execute(
            "SELECT * FROM attendance_periods WHERE status = 'open'"
            " AND (expires_us < ? OR midnight_us <= ?)", (now_us, now_us)
        ).fetchall()
        for period in expired:
            reason = ("out_window_expired" if period["expires_us"] < period["midnight_us"]
                      else "day_boundary")
            db.execute(
                "UPDATE attendance_periods SET status='expired',processed_us=?,close_reason=?"
                " WHERE period_id=? AND status='open'",
                (now_us, reason, period["period_id"]),
            )
            self._audit(db, "period_expired", "system", now, {
                "period_id": period["period_id"], "employee_id": period["employee_id"],
                "day": period["day"], "reason": reason,
                "expires_at": _from_us(min(period["expires_us"], period["midnight_us"])),
                "processed_at": _iso(now),
            })
        pending = db.execute(
            "SELECT DISTINCT p.employee_id,p.day FROM attendance_periods p"
            " LEFT JOIN attendance_daily_summaries s"
            " ON s.employee_id=p.employee_id AND s.day=p.day"
            " WHERE p.day < ? AND s.day IS NULL", (today,)
        ).fetchall()
        for item in pending:
            summary = self._compute_summary(db, item["employee_id"], item["day"], True)
            db.execute(
                "INSERT INTO attendance_daily_summaries"
                " (employee_id,day,summary_json,finalized_at) VALUES (?, ?, ?, ?)",
                (item["employee_id"], item["day"], _json(summary), _iso(now)),
            )
            self._audit(db, "day_finalized", "system", now, {
                "employee_id": item["employee_id"], "day": item["day"],
                "credit": summary["credit"], "seconds": summary["seconds"],
            })
        return {"expired": len(expired), "finalized": len(pending), "processed_at": _iso(now)}

    def reconcile(self):
        with self._transaction() as db:
            return self._reconcile(db, self._now())

    @staticmethod
    def _filters(employee_id, day):
        clauses, values = [], []
        if employee_id is not None:
            clauses.append("employee_id = ?")
            values.append(employee_id)
        if day is not None:
            _day(day)
            clauses.append("day = ?")
            values.append(day)
        return (" WHERE " + " AND ".join(clauses) if clauses else ""), values

    @staticmethod
    def _period_dict(row):
        result = dict(row)
        result.pop("shift_json")
        result["id"] = result["period_id"]
        for source, target in (
            ("in_us", "in_at"), ("out_us", "out_at"),
            ("processed_us", "processed_at"), ("expires_us", "expires_at"),
            ("midnight_us", "midnight_at"),
        ):
            value = result.pop(source)
            result[target] = _from_us(value) if value is not None else None
        return result

    def list_periods(self, employee_id=None, day=None):
        with self.report_snapshot() as (db, now):
            return self._list_periods(db, employee_id, day)

    def _list_periods(self, db, employee_id=None, day=None):
        where, values = self._filters(employee_id, day)
        return [self._period_dict(row) for row in db.execute(
            "SELECT * FROM attendance_periods" + where + " ORDER BY in_us, rowid", values
        )]

    def list_events(self, employee_id=None, day=None):
        with self.report_snapshot() as (db, now):
            return self._list_events(db, employee_id, day)

    def _list_events(self, db, employee_id=None, day=None):
        where, values = self._filters(employee_id, day)
        rows = db.execute(
            "SELECT * FROM attendance_events" + where + " ORDER BY occurred_us, rowid", values
        ).fetchall()
        result = []
        for row in rows:
            event = dict(row)
            event["id"] = event["event_id"]
            event["occurred_at"] = _from_us(event.pop("occurred_us"))
            event["status"] = "accepted"
            result.append(event)
        return result

    def _compute_summary(self, db, employee_id, day, finalized):
        schedule = self._schedule(db, day)
        periods = db.execute(
            "SELECT * FROM attendance_periods WHERE employee_id=? AND day=? ORDER BY in_us, rowid",
            (employee_id, day),
        ).fetchall()
        # Retain the current planned shifts and the actual shifts this employee
        # attended. Check-in gate edits alone do not create extra payroll shifts.
        by_work_shift = {
            (s["work_start"], s["work_end"], s["name"]): [] for s in schedule["shifts"]
        }
        for period in periods:
            original = json.loads(period["shift_json"])
            key = (original["work_start"], original["work_end"], original["name"])
            by_work_shift.setdefault(key, []).append(period)
        shifts = []
        total_us = 0
        for (work_start, work_end, name), assigned in sorted(by_work_shift.items()):
            start, end = _us(_at(day, work_start)), _us(_at(day, work_end))
            planned_us = end - start
            intervals = [
                (max(start, p["in_us"]), min(end, p["out_us"]))
                for p in assigned if p["status"] == "completed"
            ]
            # Accepted INs occurred on working days even if the calendar now
            # shows a holiday or the shift has been removed.
            valid_us = sum(
                stop - begin for begin, stop in merge_intervals(intervals)
            )
            credit = (1 if valid_us >= planned_us else 0.5 if valid_us * 2 >= planned_us else 0)
            total_us += valid_us
            shifts.append({
                "name": name, "credit": credit,
                "seconds": _seconds(valid_us), "duration_us": valid_us,
                "planned_seconds": _seconds(planned_us), "planned_us": planned_us,
                "completed_count": sum(p["status"] == "completed" for p in assigned),
                "open_count": sum(p["status"] == "open" for p in assigned),
                "missing_out_count": sum(
                    p["status"] in ("expired", "closed_uncounted") for p in assigned
                ),
            })
        return {
            "day": day, "employee_id": employee_id, "credit": sum(s["credit"] for s in shifts),
            "seconds": _seconds(total_us), "duration_us": total_us, "finalized": finalized,
            "configured": schedule["configured"], "holiday": schedule["holiday"],
            "schedule_version": schedule["version"], "shifts": shifts,
        }

    def summary(self, employee_id, day):
        _day(day)
        with self.report_snapshot() as (db, now):
            return self._summary(db, employee_id, day, now)

    def _summary(self, db, employee_id, day, now):
        saved = db.execute(
            "SELECT summary_json FROM attendance_daily_summaries"
            " WHERE employee_id=? AND day=?", (employee_id, day),
        ).fetchone()
        if saved:
            return json.loads(saved["summary_json"])
        return self._compute_summary(db, employee_id, day, day < now.date().isoformat())

    def close_uncounted(self, period_id, actor, reason):
        if not isinstance(actor, str) or not actor.strip():
            raise ValueError("actor is required")
        if not isinstance(reason, str) or not reason.strip() or len(reason) > 2000:
            raise ValueError("a reason of 1-2000 characters is required")
        with self._transaction() as db:
            now = self._now()
            self._reconcile(db, now)
            period = db.execute(
                "SELECT * FROM attendance_periods WHERE period_id=?", (period_id,)
            ).fetchone()
            if not period:
                return {"status": "rejected", "reason": "period_not_found", "period_id": period_id}
            if period["status"] != "open":
                self._audit(db, "close_uncounted_rejected", actor, now, {
                    "period_id": period_id, "reason": "period_not_open", "note": reason.strip(),
                })
                return {"status": "rejected", "reason": "period_not_open",
                        "period_id": period_id, "period": self._period_dict(period)}
            db.execute(
                "UPDATE attendance_periods SET status='closed_uncounted',processed_us=?,"
                "close_reason=? WHERE period_id=? AND status='open'",
                (_us(now), reason.strip(), period_id),
            )
            self._audit(db, "period_closed_uncounted", actor, now, {
                "period_id": period_id, "employee_id": period["employee_id"],
                "day": period["day"], "reason": reason.strip(),
            })
            updated = db.execute(
                "SELECT * FROM attendance_periods WHERE period_id=?", (period_id,)
            ).fetchone()
            return {"status": "accepted", "reason": "closed_uncounted", "period_id": period_id,
                    "period": self._period_dict(updated)}

    def audit(self, limit=100):
        if not isinstance(limit, int) or not 1 <= limit <= 10000:
            raise ValueError("audit limit must be between 1 and 10000")
        with self._transaction() as db:
            self._reconcile(db, self._now())
            records = []
            for row in db.execute(
                "SELECT * FROM attendance_audit ORDER BY id DESC LIMIT ?", (limit,)
            ):
                item = dict(row)
                item["detail"] = json.loads(item.pop("detail_json"))
                records.append(item)
            return records
