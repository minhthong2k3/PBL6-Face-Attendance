"""Remove kiosk photos and their alert records inside a schedule transaction."""
from collections import defaultdict
from datetime import datetime, timezone
import hashlib
import json

from .attendance import BUSINESS_TZ, _at


def alert_shift_id(db, captured):
    """Associate an eventless alert only with an unambiguous attendance window."""
    if db.execute("""SELECT COUNT(*) FROM sqlite_master WHERE type='table'
            AND name IN ('attendance_schedules','attendance_shift_versions')""").fetchone()[0] != 2:
        return None
    day = captured.astimezone(BUSINESS_TZ).date().isoformat()
    row = db.execute("""SELECT version,shifts_json,updated_at FROM attendance_schedules
        WHERE day=? AND holiday=0""", (day,)).fetchone()
    # A retry after an edit must never attach earlier evidence to a new shift.
    if not row or datetime.fromisoformat(row[2]) > captured:
        return None
    matches = [shift["name"] for shift in json.loads(row[1])
               if any(_at(day, shift[k + "_open"]) <= captured <= _at(day, shift[k + "_close"])
                      for k in ("in", "out"))]
    # One shift can permit both actions, or IN and OUT can span two shifts.
    if len(matches) != 1:
        return None
    key = db.execute("""SELECT shift_id FROM attendance_shift_versions
        WHERE day=? AND version=? AND name=?""", (day, row[0], matches[0])).fetchone()
    return key[0] if key else None


def scope_key(session, *scope):
    # The camera can retry buffered observations after the admin commits. Only
    # keep an opaque lookup key and cutoff, never the deleted photo or identity.
    encoded = json.dumps((session, *scope), separators=(",", ":")).encode()
    return hashlib.sha256(encoded).digest()


def _track(record):
    try:
        info = json.loads(record["summary"])
    except (TypeError, ValueError):
        return None
    track = info.get("track_id") if isinstance(info, dict) else None
    return track if type(track) is int else None


def _clean_shared_session(db, session, removed, remaining):
    """Keep other events and their observations, even on a mixed camera track."""
    removed_people = {row["employee_id"] for row in removed}
    remaining_people = {row["employee_id"] for row in remaining}
    erased_people = removed_people - remaining_people
    kept_tracks = {_track(row) for row in remaining}
    erased_tracks = {(track, row["employee_id"]) for row in removed
                     if (track := _track(row)) is not None and track not in kept_tracks}
    candidates = {track for track, _ in erased_tracks}
    protected = set(kept_tracks)
    observations = db.execute("""
        SELECT track_id, frame_id, identity FROM spoof_alert_observations WHERE session_id=?
    """, (session,)).fetchall()
    for track, _, person in observations:
        if person is not None:
            if person in erased_people or (track, person) in erased_tracks:
                candidates.add(track)
            else:
                protected.add(track)

    # Unlabelled observations belong to an erased track only if no remaining
    # participant has used it. A named observation may still share that track.
    erased_tracks.update((track, None) for track in candidates - protected)
    removed_count = db.executemany("""
        DELETE FROM spoof_alert_observations WHERE session_id=? AND track_id=? AND frame_id=?
    """, ((session, track, frame) for track, frame, person in observations
          if person in erased_people or (track, person) in erased_tracks)).rowcount
    db.execute("""DELETE FROM spoof_alert_images WHERE session_id=? AND NOT EXISTS (
        SELECT 1 FROM spoof_alert_observations o WHERE o.session_id=spoof_alert_images.session_id
        AND o.track_id=spoof_alert_images.track_id AND o.captured_at=spoof_alert_images.captured_at)
    """, (session,))
    first, last = db.execute("""SELECT MIN(captured_at),MAX(captured_at)
        FROM spoof_alert_observations WHERE session_id=?""", (session,)).fetchone()
    if first is None:
        db.execute("DELETE FROM spoof_alerts WHERE session_id=?", (session,))
    elif removed_count:
        db.execute("""UPDATE spoof_alerts SET first_seen=?, last_seen=?, reviewed=0, note='',
            reviewed_by=NULL, reviewed_at=NULL, revision=revision+1 WHERE session_id=?""",
                   (first, last, session))
    else:
        # The committed-event list changed; the reviewed observations did not.
        db.execute("UPDATE spoof_alerts SET revision=revision+1 WHERE session_id=?", (session,))
    keys = ([scope_key(session, "person", person) for person in erased_people]
            + [scope_key(session, "track", track, person) for track, person in erased_tracks])
    return keys, bool(removed_count) or first is None


def _erase_alert(db, session):
    db.execute("DELETE FROM spoof_alert_images WHERE session_id=?", (session,))
    db.execute("DELETE FROM spoof_alert_observations WHERE session_id=?", (session,))
    db.execute("DELETE FROM spoof_alerts WHERE session_id=?", (session,))


def _retire(db, session, keys, cutoff, clear_reviews):
    db.executemany("""INSERT INTO spoof_purged_scopes(scope_key,cutoff) VALUES (?,?)
        ON CONFLICT(scope_key) DO UPDATE SET cutoff=MAX(cutoff,excluded.cutoff)""",
                   ((key, cutoff) for key in keys))
    if clear_reviews:
        db.execute("""DELETE FROM account_audit WHERE action='spoof_alert_reviewed'
            AND CASE WHEN json_valid(detail) THEN json_extract(detail,'$.session_id') END=?""",
                   (session,))


def purge_eventless_alerts(db, removed, now):
    """Run even when a removed shift had no accepted attendance periods."""
    columns = {row[1] for row in db.execute("PRAGMA table_info(spoof_alerts)")}
    if not {"alert_shift_id", "policy_version"} <= columns:
        return
    tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    query = """SELECT s.session_id FROM spoof_alerts s WHERE s.policy_version=2
        AND s.alert_shift_id IN (SELECT value FROM json_each(?))"""
    # For mixed sessions, actual attendance takes precedence over the fallback.
    if "kiosk_evidence" in tables:
        query += " AND NOT EXISTS (SELECT 1 FROM kiosk_evidence k WHERE k.session_id=s.session_id)"
    cutoff = now.astimezone(timezone.utc).isoformat()
    for (session,) in db.execute(query, (json.dumps(sorted(removed)),)).fetchall():
        _erase_alert(db, session)
        _retire(db, session, [scope_key(session)], cutoff, "account_audit" in tables)


def purge_shift_evidence(db, event_ids, now):
    if not event_ids:
        return
    columns = {row["name"] for row in db.execute("PRAGMA table_info(kiosk_evidence)")}
    if not columns:
        return
    # JSON avoids a variable per employee/event and supports large workdays.
    ids = (json.dumps(list(event_ids)),)
    matched = "event_id IN (SELECT value FROM json_each(?))"
    tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    sessions = defaultdict(list)
    summary = "summary_json" if "summary_json" in columns else "NULL"
    if "spoof_alerts" in tables:
        for row in db.execute(f"SELECT session_id,employee_id,{summary} AS summary "
                              f"FROM kiosk_evidence WHERE {matched}", ids):
            sessions[row["session_id"]].append(row)
    db.execute(f"DELETE FROM kiosk_evidence WHERE {matched}", ids)
    cutoff = now.astimezone(timezone.utc).isoformat()
    for session, removed in sessions.items():
        remaining = db.execute(f"SELECT employee_id,{summary} AS summary FROM kiosk_evidence "
                               "WHERE session_id=?", (session,)).fetchall()
        if remaining:
            keys, clear_reviews = _clean_shared_session(db, session, removed, remaining)
        else:
            _erase_alert(db, session)
            keys = [scope_key(session)]
            clear_reviews = True
        _retire(db, session, keys, cutoff, clear_reviews and "account_audit" in tables)
