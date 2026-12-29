"""Device credentials: console pairing, or guarded Pi-local authorization."""
import hashlib
import secrets
import time

DEVICE_COOKIE = "web_tracking_kiosk_device"


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


class DeviceAuth:
    def __init__(self, store):
        self.store = store
        with store.connect() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS kiosk_pairing (
                    token_hash TEXT PRIMARY KEY, expires REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS kiosk_devices (
                    token_hash TEXT PRIMARY KEY, expires REAL NOT NULL
                );
            """)

    def issue_pairing(self):
        """Local CLI only. Never expose as an HTTP endpoint."""
        token = secrets.token_urlsafe(32)
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("DELETE FROM kiosk_pairing")
            db.execute("INSERT INTO kiosk_pairing VALUES (?,?)", (digest(token), time.time() + 300))
        return token

    def pair(self, token):
        if not isinstance(token, str) or not 20 <= len(token) <= 100:
            raise ValueError("Mã ghép kiosk không hợp lệ hoặc đã hết hạn.")
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT expires FROM kiosk_pairing WHERE token_hash=?", (digest(token),)).fetchone()
            if not row or row["expires"] <= time.time():
                raise ValueError("Mã ghép kiosk không hợp lệ hoặc đã hết hạn. Mở lại công cụ kiosk.")
            db.execute("DELETE FROM kiosk_pairing")
            db.execute("DELETE FROM kiosk_devices")
            device = secrets.token_urlsafe(32)
            db.execute("INSERT INTO kiosk_devices VALUES (?,?)", (digest(device), time.time() + 8 * 3600))
        return device

    def authorize_local(self, token=None):
        """Only call after verifying the Pi-local HTTPS/Origin boundary.

        Reuse a valid credential; clock jumps or cleared browser cookies get a
        fresh one. Do not invalidate another local browser's valid credential.
        """
        now = time.time()
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("DELETE FROM kiosk_devices WHERE expires<=?", (now,))
            row = None
            if isinstance(token, str) and 20 <= len(token) <= 100:
                row = db.execute("SELECT 1 FROM kiosk_devices WHERE token_hash=?",
                                 (digest(token),)).fetchone()
            if row:
                db.execute("UPDATE kiosk_devices SET expires=? WHERE token_hash=?",
                           (now + 8 * 3600, digest(token)))
            else:
                token = secrets.token_urlsafe(32)
                db.execute("INSERT INTO kiosk_devices VALUES (?,?)",
                           (digest(token), now + 8 * 3600))
        return token

    def valid(self, token):
        if not isinstance(token, str) or len(token) > 100:
            return False
        with self.store.connect() as db:
            row = db.execute("SELECT expires FROM kiosk_devices WHERE token_hash=?", (digest(token),)).fetchone()
            return bool(row and row["expires"] > time.time())
