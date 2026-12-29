"""Admin review of low-PAD observations; never changes attendance decisions.

Only the trusted camera worker supplies observations. Legacy observations still
require a committed event. Policy 2 stores only qualified warnings.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
import hashlib
import json
import math
import uuid

from .attendance import _from_us
from .shift_evidence import scope_key, alert_shift_id
from .spoof_policy import SPOOF_WARNING_THRESHOLD


_VISIBLE_OBSERVATION = """(o.identity IS NULL OR EXISTS (
    SELECT 1 FROM accounts a WHERE a.id=o.identity AND a.active=1 AND a.role='employee'))"""
_HAS_OBSERVATION = f"""EXISTS (
    SELECT 1 FROM spoof_alert_observations o WHERE o.session_id=s.session_id AND {_VISIBLE_OBSERVATION})"""
_COMMITTED = """EXISTS (SELECT 1 FROM kiosk_evidence k
    JOIN attendance_events e ON e.event_id=k.event_id AND e.employee_id=k.employee_id
    JOIN accounts a ON a.id=e.employee_id AND a.active=1 AND a.role='employee'
    WHERE k.session_id=s.session_id"""
_VISIBLE_ALERT = f"{_HAS_OBSERVATION} AND (s.policy_version=2 OR {_COMMITTED}))"

_LEGACY_PARTICIPANT = """EXISTS (
    SELECT 1 FROM spoof_alert_observations o JOIN accounts a ON a.id=o.identity
    WHERE o.session_id=? AND a.active=0
    UNION ALL SELECT 1 FROM kiosk_evidence k JOIN accounts a ON a.id=k.employee_id
    WHERE k.session_id=? AND a.active=0)"""


class Conflict(ValueError):
    """A review was based on an older alert revision."""


class SpoofAlertStore:
    def __init__(self, store, now=None):
        self.store = store
        self.now = now or (lambda: datetime.now(timezone.utc))
        with store.connect() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS spoof_alerts (
                    session_id TEXT PRIMARY KEY,
                    first_seen TEXT NOT NULL, last_seen TEXT NOT NULL,
                    reviewed INTEGER NOT NULL DEFAULT 0,
                    note TEXT NOT NULL DEFAULT '', reviewed_at TEXT,
                    reviewed_by TEXT, revision INTEGER NOT NULL DEFAULT 1
                );
                CREATE TABLE IF NOT EXISTS spoof_alert_observations (
                    session_id TEXT NOT NULL REFERENCES spoof_alerts(session_id),
                    track_id INTEGER NOT NULL, frame_id INTEGER NOT NULL,
                    identity TEXT, captured_at TEXT NOT NULL, pad_score REAL NOT NULL,
                    repeated INTEGER NOT NULL,
                    PRIMARY KEY(session_id, track_id, frame_id)
                );
                CREATE TABLE IF NOT EXISTS spoof_alert_images (
                    image_id TEXT PRIMARY KEY,
                    session_id TEXT NOT NULL REFERENCES spoof_alerts(session_id),
                    track_id INTEGER NOT NULL, captured_at TEXT NOT NULL,
                    pad_score REAL NOT NULL, repeated INTEGER NOT NULL,
                    expires_at TEXT NOT NULL, jpeg BLOB, sha256 TEXT NOT NULL,
                    UNIQUE(session_id, track_id)
                );
                CREATE INDEX IF NOT EXISTS spoof_alert_image_expiry
                    ON spoof_alert_images(expires_at);
                CREATE TABLE IF NOT EXISTS spoof_purged_scopes (
                    scope_key BLOB PRIMARY KEY, cutoff TEXT NOT NULL
                );
            """)

            # Additive migration. A restart must never promote old pending rows.
            db.execute("BEGIN IMMEDIATE")
            for table, name, definition in (
                ("spoof_alerts", "policy_version", "INTEGER NOT NULL DEFAULT 1"),
                ("spoof_alerts", "alert_shift_id", "TEXT"),
                ("spoof_alert_observations", "conflict", "INTEGER NOT NULL DEFAULT 0"),
                ("spoof_alert_observations", "count_low", "INTEGER NOT NULL DEFAULT 1"),
            ):
                if name not in {r["name"] for r in db.execute(f"PRAGMA table_info({table})")}:
                    db.execute(f"ALTER TABLE {table} ADD COLUMN {name} {definition}")
            db.execute("CREATE INDEX IF NOT EXISTS spoof_alert_shift ON spoof_alerts(alert_shift_id)")

    @staticmethod
    def _utc(value):
        if isinstance(value, str):
            value = datetime.fromisoformat(value)
        if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("Thời điểm phải có múi giờ.")
        return value.astimezone(timezone.utc)

    @staticmethod
    def _visible(db, session_id):
        return db.execute("SELECT 1 FROM spoof_alerts s WHERE s.session_id=? AND " +
                          _VISIBLE_ALERT, (session_id,)).fetchone() is not None

    def record(self, session_id, track_id, identity, frame_id, captured_at,
               pad_score, repeated, jpeg=None):
        """Original single observations retain their event-gated visibility."""
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            return self._record(db, session_id, track_id, identity, frame_id, captured_at,
                                pad_score, repeated, jpeg, policy_version=1)

    def record_batch(self, records):
        """Persist trusted, qualified observations together after admission."""
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            for record in records:
                self._record(db, **record, policy_version=2)

    def _record(self, db, session_id, track_id, identity, frame_id, captured_at,
                pad_score, repeated, jpeg=None, *, policy_version, conflict=False):
        if not isinstance(session_id, str) or not 1 <= len(session_id) <= 128:
            raise ValueError("Phiên không hợp lệ.")
        if any(type(v) is not int or v < 0 for v in (track_id, frame_id)):
            raise ValueError("Track/frame không hợp lệ.")
        if (type(pad_score) not in (int, float) or not math.isfinite(pad_score)
                or not 0 <= pad_score <= 1 or type(repeated) is not bool
                or type(conflict) is not bool or (conflict and (not identity or repeated))
                or (not conflict and pad_score >= SPOOF_WARNING_THRESHOLD)):
            raise ValueError("Bằng chứng cảnh báo không hợp lệ.")
        if identity is not None and (not isinstance(identity, str) or len(identity) > 128):
            raise ValueError("Danh tính không hợp lệ.")
        captured = self._utc(captured_at)
        stamp = captured.isoformat()
        image = (jpeg if isinstance(jpeg, bytes) and 4 <= len(jpeg) <= 2 * 1024 * 1024
                 and jpeg.startswith(b"\xff\xd8") and jpeg.endswith(b"\xff\xd9") else None)
        if db.execute("""SELECT 1 FROM spoof_purged_scopes
                WHERE (scope_key IN (?,?,?) AND cutoff>=?)
                   OR (scope_key=? AND ?=2) LIMIT 1""",
                      (scope_key(session_id), scope_key(session_id, "person", identity),
                       scope_key(session_id, "track", track_id, identity), stamp,
                       scope_key(session_id), policy_version)).fetchone():
            return False
        if identity is not None and not db.execute(
                "SELECT 1 FROM accounts WHERE id=? AND active=1 AND role='employee'", (identity,)).fetchone():
            return False
        if db.execute("""SELECT 1 FROM spoof_alert_observations
            WHERE session_id=? AND track_id=? AND frame_id=?""",
            (session_id, track_id, frame_id)).fetchone():
            # The first conflict frame may already be a qualified low sample.
            if conflict and db.execute("""UPDATE spoof_alert_observations SET conflict=1
                    WHERE session_id=? AND track_id=? AND frame_id=? AND conflict=0""",
                    (session_id, track_id, frame_id)).rowcount:
                db.execute("""UPDATE spoof_alerts SET reviewed=0, reviewed_at=NULL, reviewed_by=NULL,
                           revision=revision+1 WHERE session_id=?""", (session_id,))
                return True
            return False
        existing = db.execute("SELECT 1 FROM spoof_alerts WHERE session_id=?",
                              (session_id,)).fetchone()
        if not existing:
            shift = alert_shift_id(db, captured) if policy_version == 2 else None
            db.execute("""INSERT INTO spoof_alerts(session_id,first_seen,last_seen,policy_version,alert_shift_id)
                       VALUES (?,?,?,?,?)""", (session_id, stamp, stamp, policy_version, shift))
        else:
            db.execute("""UPDATE spoof_alerts SET first_seen=MIN(first_seen,?),
                last_seen=MAX(last_seen,?), reviewed=0, reviewed_at=NULL,
                reviewed_by=NULL, revision=revision+1 WHERE session_id=?""",
                (stamp, stamp, session_id))
        db.execute("""INSERT INTO spoof_alert_observations
            (session_id,track_id,frame_id,identity,captured_at,pad_score,repeated,conflict,count_low)
            VALUES (?,?,?,?,?,?,?,?,?)""",
            (session_id, track_id, frame_id, identity, stamp, pad_score, int(repeated), int(conflict), int(not conflict)))
        if image:
            old = db.execute("""SELECT image_id,repeated FROM spoof_alert_images
                WHERE session_id=? AND track_id=?""", (session_id, track_id)).fetchone()
            # One representative per track leaves room for all four faces.
            # On first escalation retain the frame proving the repeated warning.
            if old and repeated and not old["repeated"]:
                db.execute("""UPDATE spoof_alert_images SET captured_at=?,pad_score=?,
                    repeated=1,expires_at=?,jpeg=?,sha256=? WHERE image_id=?""",
                    (stamp, pad_score, (captured + timedelta(days=30)).isoformat(),
                     image, hashlib.sha256(image).hexdigest(), old["image_id"]))
            elif not old and db.execute("SELECT COUNT(*) FROM spoof_alert_images WHERE session_id=?",
                                        (session_id,)).fetchone()[0] < 4:
                db.execute("""INSERT INTO spoof_alert_images
                    (image_id,session_id,track_id,captured_at,pad_score,repeated,expires_at,jpeg,sha256)
                    VALUES (?,?,?,?,?,?,?,?,?)""", (uuid.uuid4().hex, session_id, track_id,
                    stamp, pad_score, int(repeated), (captured + timedelta(days=30)).isoformat(),
                    image, hashlib.sha256(image).hexdigest()))
        return True

    def _present(self, db, row):
        session_id = row["session_id"]
        observations = db.execute(f"""SELECT o.*,a.display_name FROM spoof_alert_observations o
            LEFT JOIN accounts a ON a.id=o.identity WHERE o.session_id=?
            AND {_VISIBLE_OBSERVATION}
            ORDER BY o.captured_at,o.frame_id,o.track_id""", (session_id,)).fetchall()
        tracks = {}
        for obs in observations:
            track = tracks.setdefault(obs["track_id"], dict(track_id=obs["track_id"],
                identity=obs["identity"], display_name=obs["display_name"] or "Chưa rõ danh tính",
                low_count=0, min_pad=None, repeated=False, conflict=False))
            if obs["conflict"]:
                track["conflict"] = True
            if obs["count_low"]:
                track["low_count"] += 1
                track["min_pad"] = min(track["min_pad"] if track["min_pad"] is not None else 1.,
                                       obs["pad_score"])
            track["repeated"] |= bool(obs["repeated"])
            # A geometric track can change identity; never attribute all its
            # observations to one employee when recognition was inconsistent.
            if track["identity"] != obs["identity"]:
                track["identity"] = None
                track["display_name"] = "Danh tính thay đổi / chưa rõ"
        events = db.execute("""SELECT e.event_id,e.action,e.occurred_us,a.display_name
            FROM kiosk_evidence k JOIN attendance_events e ON e.event_id=k.event_id AND e.employee_id=k.employee_id
            JOIN accounts a ON a.id=e.employee_id AND a.active=1 AND a.role='employee' WHERE k.session_id=?
            ORDER BY e.occurred_us,e.event_id""", (session_id,)).fetchall()
        now = self._utc(self.now())
        # Alert evidence is a full-frame photograph. While a legacy participant
        # awaits deletion, a shared frame or free-text review can identify them.
        legacy = db.execute("SELECT " + _LEGACY_PARTICIPANT, (session_id, session_id)).fetchone()[0]
        images = []
        for image in db.execute("""SELECT image_id,track_id,captured_at,pad_score,expires_at,
                                jpeg IS NOT NULL AS has_image FROM spoof_alert_images
                                WHERE session_id=? AND NOT ? ORDER BY captured_at,image_id""", (session_id, legacy)):
            available = bool(image["has_image"] and now < self._utc(image["expires_at"]))
            images.append(dict(image_id=image["image_id"], track_id=image["track_id"],
                captured_at=image["captured_at"], pad_score=image["pad_score"], available=available,
                url=f"/api/admin/spoof-alerts/{session_id}/images/{image['image_id']}"))
        reviewer = db.execute("SELECT display_name FROM accounts WHERE id=?",
                              (row["reviewed_by"],)).fetchone() if row["reviewed_by"] else None
        return dict(session_id=session_id, first_seen=observations[0]["captured_at"], last_seen=observations[-1]["captured_at"],
            level="repeated" if any(t["repeated"] for t in tracks.values()) else "review",
            low_frame_count=len({o["frame_id"] for o in observations if o["count_low"]}), tracks=list(tracks.values()),
            committed_events=[dict(event_id=e["event_id"], display_name=e["display_name"],
                                   action=e["action"], occurred_at=_from_us(e["occurred_us"])) for e in events],
            reviewed=bool(row["reviewed"]), note="" if legacy else row["note"], reviewed_at=row["reviewed_at"],
            reviewed_by_name=reviewer["display_name"] if reviewer else None,
            revision=row["revision"], images=images)

    def list(self, day=None, offset=0, limit=20):
        if type(offset) is not int or offset < 0 or type(limit) is not int or not 1 <= limit <= 100:
            raise ValueError("Phân trang không hợp lệ.")
        if day is not None and (not isinstance(day, str) or date.fromisoformat(day).isoformat() != day):
            raise ValueError("Ngày phải có dạng YYYY-MM-DD.")
        where = _VISIBLE_ALERT
        values = []
        if day is not None:
            # Existing event dates take priority. Standalone warnings use
            # the first qualifying observation's UTC+7 business date.
            where += f""" AND ({_COMMITTED} AND e.day=?) OR
                (s.policy_version=2 AND NOT EXISTS (
                    SELECT 1 FROM kiosk_evidence k WHERE k.session_id=s.session_id)
                    AND date(substr(s.first_seen,1,19),'+7 hours')=?))"""
            values.extend((day, day))
        with self.store.connect() as db:
            db.execute("BEGIN")
            total = db.execute("SELECT COUNT(*) FROM spoof_alerts s WHERE " + where, values).fetchone()[0]
            rows = db.execute("SELECT s.* FROM spoof_alerts s WHERE " + where +
                " ORDER BY s.first_seen DESC,s.session_id LIMIT ? OFFSET ?", values + [limit, offset]).fetchall()
            return dict(alerts=[self._present(db, row) for row in rows], total=total, offset=offset, limit=limit)

    def get(self, session_id):
        with self.store.connect() as db:
            db.execute("BEGIN")
            row = db.execute("SELECT * FROM spoof_alerts WHERE session_id=?", (session_id,)).fetchone()
            return self._present(db, row) if row and self._visible(db, session_id) else None

    def review(self, session_id, actor, reviewed, note, revision):
        if type(reviewed) is not bool or not isinstance(note, str) or len(note) > 2000:
            raise ValueError("Ghi chú tối đa 2.000 ký tự; trạng thái đã xem phải hợp lệ.")
        if type(revision) is not int or revision < 1:
            raise ValueError("Phiên bản cảnh báo không hợp lệ.")
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            account = db.execute("SELECT role,active FROM accounts WHERE id=?", (actor,)).fetchone()
            if not account or account["role"] != "admin" or not account["active"]:
                raise ValueError("Chỉ quản trị viên được xử lý cảnh báo.")
            row = db.execute("SELECT * FROM spoof_alerts WHERE session_id=?", (session_id,)).fetchone()
            if not row or not self._visible(db, session_id):
                raise KeyError(session_id)
            if row["revision"] != revision:
                raise Conflict("Cảnh báo đã thay đổi. Hãy tải lại rồi lưu ghi chú.")
            stamp = self._utc(self.now()).isoformat()
            clean_note = note.strip()
            db.execute("""UPDATE spoof_alerts SET reviewed=?,note=?,reviewed_at=?,
                reviewed_by=?,revision=revision+1 WHERE session_id=?""",
                (int(reviewed), clean_note, stamp if reviewed else None,
                 actor if reviewed else None, session_id))
            db.execute("INSERT INTO account_audit(actor,action,detail) VALUES (?,?,?)",
                (actor, "spoof_alert_reviewed", json.dumps(dict(session_id=session_id,
                    before=dict(reviewed=bool(row["reviewed"]), note=row["note"], revision=row["revision"]),
                    after=dict(reviewed=reviewed, note=clean_note, revision=revision + 1)), ensure_ascii=False)))
            updated = db.execute("SELECT * FROM spoof_alerts WHERE session_id=?", (session_id,)).fetchone()
            return self._present(db, updated)

    def read_image(self, session_id, image_id):
        with self.store.connect() as db:
            db.execute("BEGIN")
            if not self._visible(db, session_id):
                return None
            if db.execute("SELECT " + _LEGACY_PARTICIPANT, (session_id, session_id)).fetchone()[0]:
                return None
            row = db.execute("SELECT * FROM spoof_alert_images WHERE session_id=? AND image_id=?",
                             (session_id, image_id)).fetchone()
        if not row or not row["jpeg"] or self._utc(self.now()) >= self._utc(row["expires_at"]):
            return None
        image = bytes(row["jpeg"])
        return image if hashlib.sha256(image).hexdigest() == row["sha256"] else None

    def purge_images(self):
        with self.store.connect() as db:
            result = db.execute("UPDATE spoof_alert_images SET jpeg=NULL WHERE jpeg IS NOT NULL AND expires_at<=?",
                                (self._utc(self.now()).isoformat(),))
            return result.rowcount
