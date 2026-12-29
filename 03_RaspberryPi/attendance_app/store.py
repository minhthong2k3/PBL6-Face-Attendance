from __future__ import annotations

import hashlib
import hmac
import json
import re
import secrets
import sqlite3
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

from . import employee_purge
from .employee_purge import DeletionConflict


def password_hash(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode(), salt=salt, n=16384, r=8, p=1)
    return f"scrypt${salt.hex()}${digest.hex()}"


def password_matches(password: str, encoded: str) -> bool:
    try:
        method, salt, expected = encoded.split("$")
        if method != "scrypt":
            return False
        actual = hashlib.scrypt(password.encode(), salt=bytes.fromhex(salt),
                                n=16384, r=8, p=1).hex()
        return hmac.compare_digest(actual, expected)
    except (ValueError, TypeError):
        return False


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


class Store:
    def __init__(self, path: Path):
        self.path = Path(path)
        self._statement_key = secrets.token_bytes(32)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as db:
            db.executescript("""
                PRAGMA journal_mode=WAL;
                CREATE TABLE IF NOT EXISTS app_migrations (
                    version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL
                );
                INSERT OR IGNORE INTO app_migrations VALUES (1, datetime('now'));
                CREATE TABLE IF NOT EXISTS departments (
                    id TEXT PRIMARY KEY, name TEXT NOT NULL,
                    active INTEGER NOT NULL DEFAULT 1
                );
                CREATE UNIQUE INDEX IF NOT EXISTS active_department_name
                    ON departments(name COLLATE NOCASE) WHERE active=1;
                CREATE TABLE IF NOT EXISTS accounts (
                    id TEXT PRIMARY KEY, username TEXT NOT NULL,
                    display_name TEXT NOT NULL, password_hash TEXT NOT NULL,
                    role TEXT NOT NULL CHECK(role IN ('employee','admin')),
                    department_id TEXT REFERENCES departments(id),
                    email TEXT NOT NULL DEFAULT '', gender TEXT NOT NULL DEFAULT '',
                    birth_date TEXT NOT NULL DEFAULT '',
                    legacy_gallery TEXT, enrollment_status TEXT NOT NULL DEFAULT 'not_integrated',
                    active INTEGER NOT NULL DEFAULT 1,
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                );
                CREATE UNIQUE INDEX IF NOT EXISTS active_username
                    ON accounts(username COLLATE NOCASE) WHERE active=1;
                CREATE TABLE IF NOT EXISTS web_sessions (
                    token_hash TEXT PRIMARY KEY, account_id TEXT REFERENCES accounts(id),
                    csrf TEXT NOT NULL, expires REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS auth_attempts (
                    id INTEGER PRIMARY KEY, bucket TEXT NOT NULL, at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS auth_attempt_bucket ON auth_attempts(bucket,at);
                CREATE TABLE IF NOT EXISTS account_audit (
                    id INTEGER PRIMARY KEY, at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    actor TEXT NOT NULL, action TEXT NOT NULL, detail TEXT NOT NULL
                );
            """)

    @contextmanager
    def connect(self):
        db = sqlite3.connect(self.path, timeout=15)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("PRAGMA busy_timeout=15000")
        try:
            yield db
            db.commit()
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()

    @staticmethod
    def public(row):
        if not row:
            return None
        data = dict(row)
        data.pop("password_hash", None)
        data["active"] = bool(data["active"])
        return data

    def account(self, account_id):
        with self.connect() as db:
            row = db.execute("""
                SELECT a.*, d.name AS department_name FROM accounts a
                LEFT JOIN departments d ON d.id=a.department_id WHERE a.id=?
            """, (account_id,)).fetchone()
            return self.public(row)

    def accounts(self, include_inactive=False):
        with self.connect() as db:
            rows = db.execute("""
                SELECT a.*, d.name AS department_name FROM accounts a
                LEFT JOIN departments d ON d.id=a.department_id
                WHERE a.role='employee' AND (? OR a.active=1)
                ORDER BY a.created_at,a.display_name
            """, (int(include_inactive),)).fetchall()
            return [self.public(row) for row in rows]

    def departments(self):
        with self.connect() as db:
            return [dict(row) for row in db.execute(
                "SELECT * FROM departments WHERE active=1 ORDER BY name")]

    def add_department(self, name, actor):
        name = name.strip()
        if not 1 <= len(name) <= 80:
            raise ValueError("Tên phòng ban phải có 1–80 ký tự.")
        with self.connect() as db:
            value = {"id": uuid.uuid4().hex, "name": name, "active": True}
            try:
                db.execute("INSERT INTO departments(id,name) VALUES (?,?)",
                           (value["id"], name))
            except sqlite3.IntegrityError:
                raise ValueError("Phòng ban đã tồn tại.") from None
            db.execute("INSERT INTO account_audit(actor,action,detail) VALUES (?,?,?)",
                       (actor, "department_created", name))
            return value

    def delete_department(self, department_id, actor):
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute("SELECT 1 FROM accounts WHERE department_id=? AND active=1",
                          (department_id,)).fetchone():
                raise ValueError("Không xóa phòng ban còn nhân viên hoạt động.")
            result = db.execute("UPDATE departments SET active=0 WHERE id=? AND active=1",
                                (department_id,))
            if result.rowcount != 1:
                raise ValueError("Không tìm thấy phòng ban.")
            db.execute("INSERT INTO account_audit(actor,action,detail) VALUES (?,?,?)",
                       (actor, "department_deleted", department_id))

    def create_account(self, username, display_name, password, department_id=None,
                       role="employee", legacy_gallery=None, email="", gender="",
                       birth_date="", actor="self_registration"):
        # Role is never taken from browser input; the public API always uses employee.
        encoded = password_hash(password)
        account_id = uuid.uuid4().hex
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if role == "employee" and not db.execute(
                    "SELECT 1 FROM departments WHERE id=? AND active=1",
                    (department_id,)).fetchone():
                raise ValueError("Hãy chọn phòng ban đang hoạt động.")
            try:
                db.execute("""
                    INSERT INTO accounts(id,username,display_name,password_hash,role,
                        department_id,legacy_gallery,email,gender,birth_date)
                    VALUES (?,?,?,?,?,?,?,?,?,?)
                """, (account_id, username.lower(), display_name, encoded, role,
                      department_id, legacy_gallery, email, gender, birth_date))
            except sqlite3.IntegrityError:
                raise ValueError("Tên đăng nhập đã được sử dụng.") from None
            db.execute("INSERT INTO account_audit(actor,action,detail) VALUES (?,?,?)",
                       (actor, "account_created", account_id))
        return self.account(account_id)

    def authenticate(self, username, password):
        with self.connect() as db:
            row = db.execute("SELECT * FROM accounts WHERE username=? COLLATE NOCASE AND active=1",
                             (username,)).fetchone()
        # Do equivalent expensive work when the username does not exist.
        candidate = row["password_hash"] if row else password_hash("not-a-real-user")
        valid = password_matches(password, candidate)
        return self.account(row["id"]) if row and valid else None

    def update_employee(self, account_id, actor, display_name, username, email,
                        gender, department_id, password=None):
        """Edit an active employee without replacing their persistent identity.

        Authorization is enforced by the admin API. Passwords are never read
        back or put in audit details; None/empty means leave the hash unchanged.
        Profile updates and any session invalidation commit atomically.
        """
        if not isinstance(display_name, str) or not 2 <= len(display_name.strip()) <= 100:
            raise ValueError("Tên nhân viên phải có 2–100 ký tự.")
        display_name = display_name.strip()
        if not isinstance(username, str):
            raise ValueError("Tên đăng nhập phải có 2–40 ký tự: chữ, số, dấu chấm, gạch dưới hoặc gạch ngang.")
        username = username.strip()
        if not re.fullmatch(r"[A-Za-z0-9_.-]{2,40}", username, flags=re.ASCII):
            raise ValueError("Tên đăng nhập phải có 2–40 ký tự: chữ, số, dấu chấm, gạch dưới hoặc gạch ngang.")
        username = username.lower()
        if not isinstance(email, str):
            raise ValueError("Email không hợp lệ hoặc dài quá 200 ký tự.")
        email = email.strip()
        if len(email) > 200 or (email and not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email)):
            raise ValueError("Email không hợp lệ hoặc dài quá 200 ký tự.")
        if not isinstance(gender, str) or gender.strip() not in ("", "Nam", "Nữ", "Khác"):
            raise ValueError("Giới tính phải là Nam, Nữ, Khác hoặc để trống.")
        gender = gender.strip()
        if password is not None and (not isinstance(password, str) or
                                     (password != "" and not 10 <= len(password) <= 128)):
            raise ValueError("Mật khẩu mới phải có 10–128 ký tự; để trống nếu không đổi.")
        password_changed = password is not None and password != ""

        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM accounts WHERE id=? AND role='employee' AND active=1",
                             (account_id,)).fetchone()
            if not row:
                raise ValueError("Không tìm thấy nhân viên hoạt động.")
            department = db.execute("SELECT id,name FROM departments WHERE id=? AND active=1",
                                    (department_id,)).fetchone()
            if not department:
                raise ValueError("Hãy chọn phòng ban đang hoạt động.")
            old_department = db.execute("SELECT name FROM departments WHERE id=?",
                                        (row["department_id"],)).fetchone()
            fields = ("display_name", "username", "email", "gender", "department_id")
            before = {key: row[key] for key in fields}
            before["department_name"] = old_department["name"] if old_department else ""
            after = {"display_name": display_name, "username": username, "email": email,
                     "gender": gender, "department_id": department_id,
                     "department_name": department["name"]}
            encoded = password_hash(password) if password_changed else row["password_hash"]
            try:
                db.execute("""UPDATE accounts SET display_name=?,username=?,email=?,gender=?,
                              department_id=?,password_hash=? WHERE id=?""",
                           (display_name, username, email, gender, department_id, encoded, account_id))
            except sqlite3.IntegrityError:
                raise ValueError("Tên đăng nhập đã được sử dụng.") from None
            if row["username"].lower() != username or password_changed:
                db.execute("DELETE FROM web_sessions WHERE account_id=?", (account_id,))
            detail = {"account_id": account_id, "before": before, "after": after,
                      "password_changed": password_changed}
            db.execute("INSERT INTO account_audit(actor,action,detail) VALUES (?,?,?)",
                       (actor, "account_updated", json.dumps(detail, ensure_ascii=False)))
            result = dict(row)
            result.update(after)
            return self.public(result)

    def employee_deletion_preview(self, account_id, engine, *, require_inactive=False):
        with self.connect() as db:
            db.execute("BEGIN")
            return employee_purge.statement(db, engine, account_id, require_inactive,
                                            self._statement_key)

    def purge_employee(self, account_id, engine, *, confirmation_token=None,
                       require_inactive=False, revoke_gallery=None):
        with self.connect() as db:
            db.execute("PRAGMA secure_delete=ON")
            db.execute("BEGIN IMMEDIATE")
            current = employee_purge.statement(db, engine, account_id, require_inactive,
                                               self._statement_key)
            employee_purge.confirm(current, confirmation_token)
            employee_purge.purge(db, account_id, self.path)
            if revoke_gallery:
                revoke_gallery(db, account_id)
        return {"ok": True}

    def delete_account(self, account_id, actor, reason, *, revoke_gallery=None,
                       confirmation_token=None):
        """Compatibility entry point for local callers; uses the same credit gate."""
        from .attendance import AttendanceEngine
        if not reason.strip():
            raise ValueError("Cần ghi lý do xóa nhân viên.")
        engine = AttendanceEngine(self.path)
        try:
            return self.purge_employee(account_id, engine, confirmation_token=confirmation_token,
                                       revoke_gallery=revoke_gallery)
        finally:
            engine.close()

    def new_session(self, account_id=None):
        token = secrets.token_urlsafe(32)
        csrf = secrets.token_urlsafe(32)
        with self.connect() as db:
            db.execute("DELETE FROM web_sessions WHERE expires<?", (time.time(),))
            db.execute("INSERT INTO web_sessions VALUES (?,?,?,?)",
                       (token_hash(token), account_id, csrf,
                        time.time() + (8 * 3600 if account_id else 1800)))
        return token, {"account_id": account_id, "csrf": csrf}

    def session(self, token):
        if not token or len(token) > 200:
            return None
        with self.connect() as db:
            row = db.execute("SELECT * FROM web_sessions WHERE token_hash=? AND expires>?",
                             (token_hash(token), time.time())).fetchone()
            if row and row["account_id"] and not db.execute(
                    "SELECT 1 FROM accounts WHERE id=? AND active=1",
                    (row["account_id"],)).fetchone():
                return None
            return dict(row) if row else None

    def end_session(self, token):
        if token:
            with self.connect() as db:
                db.execute("DELETE FROM web_sessions WHERE token_hash=?", (token_hash(token),))

    def rate_limit(self, bucket, limit=8):
        now = time.time()
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("DELETE FROM auth_attempts WHERE at<?", (now - 120,))
            count = db.execute("SELECT COUNT(*) FROM auth_attempts WHERE bucket=? AND at>?",
                               (bucket, now - 60)).fetchone()[0]
            if count >= limit:
                return False
            db.execute("INSERT INTO auth_attempts(bucket,at) VALUES (?,?)", (bucket, now))
            return True

    def audit(self):
        with self.connect() as db:
            return [dict(row) for row in db.execute(
                "SELECT * FROM account_audit ORDER BY id DESC LIMIT 100")]

    def recover_admin(self, username, password):
        with self.connect() as db:
            row = db.execute("SELECT id FROM accounts WHERE username=? AND role='admin' AND active=1",
                             (username,)).fetchone()
            if not row:
                raise ValueError("Không tìm thấy admin.")
            db.execute("UPDATE accounts SET password_hash=? WHERE id=?",
                       (password_hash(password), row["id"]))
            db.execute("DELETE FROM web_sessions WHERE account_id=?", (row["id"],))
            db.execute("INSERT INTO account_audit(actor,action,detail) VALUES (?,?,?)",
                       ("local_console", "admin_recovered", row["id"]))
