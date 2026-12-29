"""Employee-scoped erasure. The caller owns the SQLite transaction."""
import hashlib
import hmac
import json
import csv
import os
from pathlib import Path
from tempfile import NamedTemporaryFile

from .enrollment import EnrollmentService, _json


class DeletionConflict(ValueError):
    """A credited statement requires confirmation against current data."""


def _has_table(db, name):
    return db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                      (name,)).fetchone() is not None


def statement(db, engine, employee_id, require_inactive, signing_key):
    person = db.execute("""SELECT a.id AS employee_id,a.display_name,a.username,a.active,
               d.name AS department_name FROM accounts a LEFT JOIN departments d
               ON d.id=a.department_id WHERE a.id=? AND a.role='employee'""",
                        (employee_id,)).fetchone()
    if not person or (require_inactive and person["active"]):
        raise ValueError("Không tìm thấy nhân viên thuộc diện xóa.")
    result = dict(person)
    result["active"] = bool(result["active"])
    now = engine._now()
    days = [row[0] for row in db.execute("""
        SELECT day FROM attendance_daily_summaries WHERE employee_id=?
        UNION SELECT day FROM attendance_periods WHERE employee_id=? ORDER BY day
    """, (employee_id, employee_id))]
    months = {}
    credited_days = []
    finalized = provisional = seconds = 0
    daily = []
    for day in days:
        summary = engine._summary(db, employee_id, day, now)
        credit = summary["credit"]
        elapsed = summary["seconds"]
        daily.append(summary)
        month = day[:7]
        group = months.setdefault(month, {"month": month, "credit": 0, "seconds": 0,
                                          "credited_days": 0})
        group["credit"] += credit
        group["seconds"] += elapsed
        seconds += elapsed
        if credit > 0:
            credited_days.append(day)
            group["credited_days"] += 1
        if summary["finalized"]:
            finalized += credit
        else:
            provisional += credit
    result.update(total_credit=finalized + provisional, finalized_credit=finalized,
                  provisional_credit=provisional, total_seconds=seconds,
                  credited_days=len(credited_days), first_day=days[0] if days else None,
                  last_day=days[-1] if days else None, months=list(months.values()),
                  confirmation_required=finalized + provisional > 0)
    # The signature covers identity, profile and daily breakdown. It cannot be
    # reused for a replacement account or after the employee's statement changes.
    result["confirmation_token"] = hmac.new(signing_key, _json([result, daily]).encode(),
                                            hashlib.sha256).hexdigest()
    return result


def confirm(current, token):
    if token is None and not current["confirmation_required"]:
        return
    if not (isinstance(token, str) and token.isascii()
            and hmac.compare_digest(current["confirmation_token"], token)):
        raise DeletionConflict("Hãy mở lại bảng công mới nhất, chụp bảng và xác nhận trước khi xóa.")


def _subject_ids(db, employee_id, table, key):
    if not _has_table(db, table):
        return set()
    return {row[0] for row in db.execute(
        f"SELECT DISTINCT {key} FROM {table} WHERE employee_id=?", (employee_id,))}


def _alert_sessions(db, employee_id):
    sessions = _subject_ids(db, employee_id, "kiosk_evidence", "session_id")
    if _has_table(db, "spoof_alert_observations"):
        sessions.update(row[0] for row in db.execute(
            "SELECT DISTINCT session_id FROM spoof_alert_observations WHERE identity=?",
            (employee_id,)))
    return sessions


def _matches_detail(value, references, key=None):
    if isinstance(value, dict):
        return any(_matches_detail(v, references, k) for k, v in value.items())
    if isinstance(value, list):
        return any(_matches_detail(v, references, key) for v in value)
    return isinstance(value, str) and value in references.get(key, ())


def audit_row_ids(db, account_id):
    """Find both audit streams using exact actor, subject or linked record IDs."""
    refs = {"account_id": {account_id}, "employee_id": {account_id}, "identity": {account_id},
            "period_id": _subject_ids(db, account_id, "attendance_periods", "period_id"),
            "event_id": (_subject_ids(db, account_id, "attendance_events", "event_id")
                         | _subject_ids(db, account_id, "attendance_requests", "event_id")),
            "session_id": _alert_sessions(db, account_id)}
    results = []
    for table, field in [("account_audit", "detail"), ("attendance_audit", "detail_json")]:
        ids = set()
        results.append(ids)
        if not _has_table(db, table):
            continue
        for row in db.execute(f"SELECT id,actor,action,{field} AS detail FROM {table}"):
            raw = row["detail"].strip()
            if (row["actor"] == account_id
                    or (row["action"] in ("account_created", "gallery_revoke") and raw == account_id)
                    or (row["action"] == "account_deleted" and raw.partition(":")[0].strip() == account_id)):
                ids.add(row["id"])
                continue
            if raw.startswith(("{", "[")):
                try:
                    detail = json.loads(raw)
                except ValueError:
                    continue
                if _matches_detail(detail, refs):
                    ids.add(row["id"])
    return tuple(results)


def _purge_alerts(db, employee_id):
    sessions = _alert_sessions(db, employee_id)
    has_evidence = _has_table(db, "kiosk_evidence")
    has_alerts = _has_table(db, "spoof_alerts")
    for session in sessions:
        frames = set()
        tracked = set()
        if has_evidence:
            for row in db.execute("""SELECT observed_at,summary_json FROM kiosk_evidence
                    WHERE session_id=? AND employee_id=?""", (session, employee_id)):
                frames.add(row["observed_at"])
                try:
                    track = json.loads(row["summary_json"]).get("track_id")
                except (ValueError, AttributeError):
                    track = None
                if type(track) is int:
                    tracked.add(track)
        if has_alerts:
            for row in db.execute("""SELECT track_id,captured_at FROM spoof_alert_observations
                    WHERE session_id=? AND identity=?""", (session, employee_id)):
                frames.add(row["captured_at"])
                tracked.add(row["track_id"])
            db.execute("DELETE FROM spoof_alert_observations WHERE session_id=? AND identity=?",
                       (session, employee_id))
            for track in tracked:
                db.execute("DELETE FROM spoof_alert_images WHERE session_id=? AND track_id=?",
                           (session, track))
                db.execute("""DELETE FROM spoof_alert_observations WHERE session_id=? AND track_id=?
                    AND identity IS NULL AND NOT EXISTS (SELECT 1 FROM spoof_alert_observations
                    WHERE session_id=? AND track_id=? AND identity IS NOT NULL)""",
                           (session, track, session, track))
            db.executemany("DELETE FROM spoof_alert_images WHERE session_id=? AND captured_at=?",
                           ((session, stamp) for stamp in frames))
            times = db.execute("""SELECT MIN(captured_at),MAX(captured_at)
                FROM spoof_alert_observations WHERE session_id=?""", (session,)).fetchone()
            if times[0] is None:
                db.execute("DELETE FROM spoof_alert_images WHERE session_id=?", (session,))
                db.execute("DELETE FROM spoof_alerts WHERE session_id=?", (session,))
            else:
                # Notes apply to an entire session and may identify the erased
                # employee. Preserve the other participants' observations.
                db.execute("""UPDATE spoof_alerts SET first_seen=?,last_seen=?,reviewed=0,
                    reviewed_at=NULL,reviewed_by=NULL,note='',revision=revision+1 WHERE session_id=?""",
                           (times[0], times[1], session))
        if has_evidence:
            # Two accepted employees can share the very same full-camera frame.
            # Keep the other event and its metadata, discard that shared image.
            db.execute("""UPDATE kiosk_evidence SET jpeg=NULL,sha256='' WHERE session_id=?
                AND employee_id<>? AND sha256<>'' AND sha256 IN (
                    SELECT sha256 FROM kiosk_evidence WHERE session_id=? AND employee_id=?)""",
                       (session, employee_id, session, employee_id))
            db.executemany("""UPDATE kiosk_evidence SET jpeg=NULL,sha256='' WHERE session_id=?
                AND employee_id<>? AND observed_at=?""",
                           ((session, employee_id, stamp) for stamp in frames))


def _purge_gallery(db, account_id):
    if not _has_table(db, "enrollment_state"):
        return
    removed = db.execute("DELETE FROM enrollment_templates WHERE account_id=?", (account_id,)).rowcount
    removed_jobs = db.execute("DELETE FROM enrollment_jobs WHERE account_id=?", (account_id,)).rowcount
    # A first-time enrollment may be deleted before its worker creates a template.
    # Publish the remaining (possibly empty) gallery in that case as well.
    rebuild = bool(removed or (removed_jobs and not db.execute(
        "SELECT 1 FROM gallery_versions WHERE state IN ('pending','active') LIMIT 1").fetchone()))
    # Historical version numbers are referenced by other employees' evidence.
    # Strip just this identity, preserving the model binding and remaining vectors.
    for row in db.execute("SELECT id,payload,state FROM gallery_versions WHERE instr(payload,?)>0",
                          (account_id,)).fetchall():
        data = json.loads(row["payload"])
        if account_id not in data["identities"]:
            continue
        del data["identities"][account_id]
        payload = _json(data)
        state = row["state"]
        if state in ("active", "pending"):
            state = "revoked"
            rebuild = True
        db.execute("UPDATE gallery_versions SET payload=?,sha256=?,state=? WHERE id=?",
                   (payload, hashlib.sha256(payload.encode()).hexdigest(), state, row["id"]))
    if rebuild:
        db.execute("""UPDATE enrollment_state SET active_version=NULL WHERE active_version IN
            (SELECT id FROM gallery_versions WHERE state='revoked')""")
        EnrollmentService._build_pending(db)


_OMIT = object()


def _prune_diagnostic(value, employee_id):
    """Remove the person's rows, keyed results and IDs from a mixed session."""
    if isinstance(value, dict):
        if any(value.get(k) == employee_id for k in ("identity", "employee_id", "account_id")):
            return _OMIT
        return {k: clean for k, item in value.items()
                if employee_id not in k and (clean := _prune_diagnostic(item, employee_id)) is not _OMIT}
    if isinstance(value, list):
        return [clean for item in value if (clean := _prune_diagnostic(item, employee_id)) is not _OMIT]
    if isinstance(value, str) and employee_id in value:
        return _OMIT
    return value


def _purge_diagnostics(database_path, account_id):
    root = Path(database_path).parent / "diagnostics"
    if root.is_symlink() or not root.is_dir():
        return
    for path in root.glob("*/*"):
        if (path.parent.is_symlink() or path.is_symlink() or not path.is_file()
                or path.name not in {"samples.csv", "timeline.csv", "session.json"}):
            continue
        if account_id.encode() not in path.read_bytes():
            continue
        temporary = None
        try:
            with path.open(encoding="utf-8-sig", newline="") as src, NamedTemporaryFile(
                    mode="w", encoding="utf-8", newline="", dir=path.parent,
                    prefix=".purge-", delete=False) as out:
                temporary = Path(out.name)
                if path.suffix == ".json":
                    clean = _prune_diagnostic(json.load(src), account_id)
                    json.dump({} if clean is _OMIT else clean, out, ensure_ascii=False)
                else:
                    writer = csv.writer(out)
                    writer.writerows(row for row in csv.reader(src) if all(account_id not in v for v in row))
            os.replace(temporary, path)
        finally:
            if temporary:
                temporary.unlink(missing_ok=True)


def purge(db, account_id, database_path):
    from .bootstrap_credentials import bootstrap_username, remove_bootstrap_credentials

    account_audit, attendance_audit = audit_row_ids(db, account_id)
    original_name = bootstrap_username(db, account_id)
    _purge_gallery(db, account_id)
    _purge_alerts(db, account_id)
    for table in ("kiosk_evidence", "attendance_requests", "attendance_events",
                  "attendance_periods", "attendance_daily_summaries"):
        if _has_table(db, table):
            db.execute(f"DELETE FROM {table} WHERE employee_id=?", (account_id,))
    db.execute("DELETE FROM web_sessions WHERE account_id=?", (account_id,))
    db.execute("DELETE FROM auth_attempts WHERE bucket=?", ("enrollment:" + account_id,))
    db.executemany("DELETE FROM account_audit WHERE id=?", ((k,) for k in account_audit))
    db.executemany("DELETE FROM attendance_audit WHERE id=?", ((k,) for k in attendance_audit))
    db.execute("DELETE FROM accounts WHERE id=? AND role='employee'", (account_id,))
    _purge_diagnostics(database_path, account_id)
    remove_bootstrap_credentials(database_path, original_name)
