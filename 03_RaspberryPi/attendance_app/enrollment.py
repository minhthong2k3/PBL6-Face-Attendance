"""Private, versioned enrollment storage; no camera or neural inference on import.

The extractor is injected by the model adapter. Images stay in a bounded in-memory
queue and are never persisted here. Public job/status responses contain neither
embeddings nor another employee's identity. Gallery activation is a two-phase
operation: load a detached object, then ACK the still-current generation.
"""
from __future__ import annotations

import hashlib
import json
import math
import queue
import threading
import uuid
from pathlib import Path


MODEL_SHA256 = "815fcac019b90111c1cf701519d390201504bb7c50d29d71f654fc9649e282bc"
PREPROCESSING_ID = "yunet5_umeyama_112_rgb_minus1_plus1_l2_512_v1"
ENROLLMENT_SIMILARITY = 0.4950935542583466
IMAGE_COUNT = 20
MAX_IMAGE_BYTES = 2 * 1024 * 1024
MAX_TOTAL_BYTES = 20 * 1024 * 1024
MAX_JOBS = 4

ISSUES = {
    "IMAGE_INVALID": "Ảnh không đọc được hoặc không đúng định dạng cho phép.",
    "NO_FACE": "Không tìm thấy khuôn mặt đạt yêu cầu trong ảnh.",
    "MULTIPLE_FACES": "Ảnh phải có đúng một khuôn mặt.",
    "FACE_TOO_SMALL": "Khuôn mặt trong ảnh quá nhỏ.",
    "FACE_CLIPPED": "Khuôn mặt bị cắt ở mép ảnh.",
    "LANDMARK_OUTSIDE_FRAME": "Điểm mốc khuôn mặt nằm ngoài ảnh.",
    "DEGENERATE_LANDMARKS": "Không căn chỉnh được điểm mốc khuôn mặt.",
    "EXTRACTION_FAILED": "Không trích được đặc trưng; hãy thử lại hoặc báo quản trị viên.",
    "INCONSISTENT_IDENTITY": "Các ảnh chưa nhất quán một người; hãy chụp lại bộ ảnh của chính bạn.",
    "DUPLICATE_SUSPECT": "Bộ ảnh nghi trùng với một hồ sơ đã đăng ký; cần kiểm tra trước khi đăng ký lại.",
    "INTERRUPTED": "Tác vụ bị ngắt khi ứng dụng dừng; ảnh chưa lưu, hãy gửi lại.",
    "REVOKED": "Tài khoản đã bị thu hồi; không kích hoạt bộ ảnh này.",
}


class EnrollmentImageError(ValueError):
    """Safe per-image failure code supplied by the image/model adapter."""
    def __init__(self, code):
        self.code = code if code in ISSUES else "IMAGE_INVALID"
        super().__init__(ISSUES[self.code])


def _json(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True,
                      allow_nan=False)


def _unit(value):
    try:
        vector = [float(v) for v in value]
    except (TypeError, ValueError, OverflowError):
        raise ValueError("Invalid embedding") from None
    if len(vector) != 512 or not all(math.isfinite(v) for v in vector):
        raise ValueError("Invalid embedding")
    norm = math.sqrt(sum(v * v for v in vector))
    if not math.isfinite(norm) or norm < 1e-8:
        raise ValueError("Invalid embedding")
    return [v / norm for v in vector]


def _dot(a, b):
    return sum(x * y for x, y in zip(a, b))


class EnrollmentService:
    def __init__(self, store, runtime, extractor=None):
        self.store = store
        self.runtime = Path(runtime)
        self.extractor = extractor
        self._queue = queue.Queue(maxsize=MAX_JOBS)
        self._stop = threading.Event()
        self._lifecycle = threading.RLock()
        self._activation = threading.Lock()
        self._thread = None
        self._closed = False
        with self.store.connect() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS enrollment_state (
                    singleton INTEGER PRIMARY KEY CHECK(singleton=1),
                    generation INTEGER NOT NULL DEFAULT 0,
                    active_version INTEGER, legacy_imported INTEGER NOT NULL DEFAULT 0
                );
                INSERT OR IGNORE INTO enrollment_state(singleton) VALUES (1);
                CREATE TABLE IF NOT EXISTS enrollment_jobs (
                    id TEXT PRIMARY KEY, account_id TEXT NOT NULL REFERENCES accounts(id),
                    source TEXT NOT NULL, status TEXT NOT NULL,
                    processed INTEGER NOT NULL DEFAULT 0, total INTEGER NOT NULL,
                    issues TEXT NOT NULL DEFAULT '[]',
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                );
                CREATE INDEX IF NOT EXISTS enrollment_job_account
                    ON enrollment_jobs(account_id,created_at);
                CREATE TABLE IF NOT EXISTS enrollment_templates (
                    account_id TEXT PRIMARY KEY REFERENCES accounts(id),
                    vector_json TEXT NOT NULL, job_id TEXT,
                    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                );
                CREATE TABLE IF NOT EXISTS gallery_versions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, generation INTEGER NOT NULL,
                    payload TEXT NOT NULL, sha256 TEXT NOT NULL,
                    state TEXT NOT NULL, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    acknowledged_at TEXT
                );
                CREATE TRIGGER IF NOT EXISTS enrollment_account_revoked
                AFTER UPDATE OF active ON accounts
                WHEN OLD.active=1 AND NEW.active=0
                BEGIN
                    DELETE FROM enrollment_templates WHERE account_id=NEW.id;
                    UPDATE enrollment_jobs SET status='revoked',updated_at=CURRENT_TIMESTAMP
                        WHERE account_id=NEW.id AND status IN ('queued','processing','pending','active');
                    UPDATE gallery_versions SET state='revoked' WHERE state IN ('pending','active');
                    UPDATE enrollment_state SET generation=generation+1,active_version=NULL
                        WHERE singleton=1;
                    UPDATE accounts SET enrollment_status='pending'
                        WHERE active=1 AND id IN (SELECT account_id FROM enrollment_templates);
                END;
            """)

    def start(self):
        with self._lifecycle:
            if self._closed:
                raise RuntimeError("Enrollment service is closed")
            if self._thread and self._thread.is_alive():
                return
            with self.store.connect() as db:
                db.execute("BEGIN IMMEDIATE")
                db.execute("""UPDATE enrollment_jobs SET status='failed',issues=?,
                              updated_at=CURRENT_TIMESTAMP WHERE status IN ('queued','processing')""",
                           (_json([self._issue(None, "INTERRUPTED")]),))
            self._thread = threading.Thread(target=self._worker, name="enrollment-worker", daemon=True)
            self._thread.start()

    def close(self):
        with self._lifecycle:
            self._closed = True
            self._stop.set()
            while True:
                try:
                    self._queue.get_nowait()
                    self._queue.task_done()
                except queue.Empty:
                    break
            with self.store.connect() as db:
                db.execute("BEGIN IMMEDIATE")
                db.execute("""UPDATE enrollment_jobs SET status='failed',issues=?,
                              updated_at=CURRENT_TIMESTAMP WHERE status IN ('queued','processing')""",
                           (_json([self._issue(None, "INTERRUPTED")]),))
        if self._thread:
            self._thread.join(timeout=10)
        return not self._thread or not self._thread.is_alive()

    def discard_queued_employee(self, account_id):
        """Release waiting images after a purge. The worker rechecks each image."""
        with self._lifecycle, self._queue.mutex:
            waiting = self._queue.queue
            retained = [job for job in waiting if job[1] != account_id]
            removed = len(waiting) - len(retained)
            if removed:
                waiting.clear()
                waiting.extend(retained)
                self._queue.unfinished_tasks -= removed
                self._queue.not_full.notify_all()
                if self._queue.unfinished_tasks == 0:
                    self._queue.all_tasks_done.notify_all()

    @staticmethod
    def _issue(index, code):
        return {"index": index, "code": code, "message": ISSUES[code]}

    @staticmethod
    def _employee(db, account_id):
        return db.execute("SELECT 1 FROM accounts WHERE id=? AND active=1 AND role='employee'",
                          (account_id,)).fetchone() is not None

    @staticmethod
    def _public_job(row):
        if not row:
            return None
        return {"id": row["id"], "status": row["status"], "source": row["source"],
                "processed": row["processed"], "total": row["total"],
                "issues": json.loads(row["issues"]), "created_at": row["created_at"],
                "updated_at": row["updated_at"]}

    def submit(self, account_id, images, source="upload"):
        if source not in {"upload", "webcam"}:
            raise ValueError("Nguồn đăng ký phải là upload hoặc webcam.")
        if not isinstance(images, (list, tuple)) or len(images) != IMAGE_COUNT:
            raise ValueError("Cần gửi đúng 20 ảnh.")
        if any(not isinstance(image, bytes) or not 0 < len(image) <= MAX_IMAGE_BYTES for image in images):
            raise ValueError("Mỗi ảnh phải có dữ liệu và không vượt 2 MB.")
        if sum(map(len, images)) > MAX_TOTAL_BYTES:
            raise ValueError("Tổng 20 ảnh không được vượt 20 MB.")
        if len({hashlib.sha256(image).digest() for image in images}) != IMAGE_COUNT:
            raise ValueError("Cần 20 ảnh khác nhau; không gửi lại cùng một ảnh nhiều lần.")
        with self._lifecycle:
            if self._closed or not self._thread or not self._thread.is_alive():
                raise ValueError("Bộ xử lý đăng ký chưa chạy; hãy mở lại ứng dụng.")
            if self.extractor is None:
                raise ValueError("Chưa nạp bộ model đăng ký ảnh.")
            job_id = uuid.uuid4().hex
            with self.store.connect() as db:
                db.execute("BEGIN IMMEDIATE")
                if not self._employee(db, account_id):
                    raise ValueError("Tài khoản không còn quyền đăng ký ảnh.")
                if db.execute("""SELECT 1 FROM enrollment_jobs WHERE account_id=?
                                 AND status IN ('queued','processing')""", (account_id,)).fetchone():
                    raise ValueError("Bộ ảnh trước đang được xử lý; hãy chờ kết quả.")
                count = db.execute("SELECT COUNT(*) FROM enrollment_jobs WHERE status IN ('queued','processing')").fetchone()[0]
                if count >= MAX_JOBS:
                    raise ValueError("Hàng đợi đăng ký đang đầy; hãy thử lại sau.")
                db.execute("INSERT INTO enrollment_jobs(id,account_id,source,status,total) VALUES (?,?,?,'queued',?)",
                           (job_id, account_id, source, IMAGE_COUNT))
                db.execute("UPDATE accounts SET enrollment_status='queued' WHERE id=?", (account_id,))
                row = db.execute("SELECT * FROM enrollment_jobs WHERE id=?", (job_id,)).fetchone()
            self._queue.put_nowait((job_id, account_id, tuple(images)))
            return self._public_job(row)

    def _worker(self):
        while not self._stop.is_set():
            try:
                job_id, account_id, images = self._queue.get(timeout=0.1)
            except queue.Empty:
                continue
            try:
                self._process(job_id, account_id, images)
            except Exception:
                # No exception text (paths/biometrics) crosses the public API.
                self._fail(job_id, account_id, [self._issue(None, "EXTRACTION_FAILED")])
            finally:
                images = None
                self._queue.task_done()

    def _fail(self, job_id, account_id, issues):
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            result = db.execute("""UPDATE enrollment_jobs SET status='failed',issues=?,
                                  updated_at=CURRENT_TIMESTAMP WHERE id=? AND status IN ('queued','processing')""",
                                (_json(issues), job_id))
            if result.rowcount:
                db.execute("UPDATE accounts SET enrollment_status='failed' WHERE id=? AND active=1", (account_id,))

    def _process(self, job_id, account_id, images):
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if self._stop.is_set() or not self._employee(db, account_id):
                return
            if db.execute("UPDATE enrollment_jobs SET status='processing' WHERE id=? AND status='queued'",
                          (job_id,)).rowcount != 1:
                return
            db.execute("UPDATE accounts SET enrollment_status='processing' WHERE id=?", (account_id,))
        vectors, issues = [], []
        for index, image in enumerate(images, 1):
            if self._stop.is_set():
                return
            with self.store.connect() as db:
                if not self._employee(db, account_id):
                    return
            try:
                vectors.append(_unit(self.extractor(image)))
            except EnrollmentImageError as exc:
                issues.append(self._issue(index, exc.code))
            except ValueError:
                issues.append(self._issue(index, "IMAGE_INVALID"))
            except Exception:
                issues.append(self._issue(index, "EXTRACTION_FAILED"))
            with self.store.connect() as db:
                db.execute("UPDATE enrollment_jobs SET processed=?,updated_at=CURRENT_TIMESTAMP WHERE id=? AND status='processing'",
                           (index, job_id))
        if issues:
            self._fail(job_id, account_id, issues)
            return
        # Every pair, not just centroid similarity: two distinct identity clusters
        # can both be close to their midpoint. This is an uncalibrated DEMO check.
        if any(_dot(a, b) < ENROLLMENT_SIMILARITY
               for i, a in enumerate(vectors) for b in vectors[i + 1:]):
            self._fail(job_id, account_id, [self._issue(None, "INCONSISTENT_IDENTITY")])
            return
        centroid = _unit([sum(v[i] for v in vectors) / IMAGE_COUNT for i in range(512)])
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            job = db.execute("SELECT status FROM enrollment_jobs WHERE id=?", (job_id,)).fetchone()
            if (self._stop.is_set() or not self._employee(db, account_id)
                    or not job or job["status"] != "processing"):
                return
            others = db.execute("""SELECT t.vector_json FROM enrollment_templates t
                                  JOIN accounts a ON a.id=t.account_id
                                  WHERE a.active=1 AND t.account_id<>?""", (account_id,)).fetchall()
            if any(_dot(centroid, _unit(json.loads(row["vector_json"]))) >= ENROLLMENT_SIMILARITY for row in others):
                db.execute("UPDATE enrollment_jobs SET status='failed',issues=?,updated_at=CURRENT_TIMESTAMP WHERE id=?",
                           (_json([self._issue(None, "DUPLICATE_SUSPECT")]), job_id))
                db.execute("UPDATE accounts SET enrollment_status='failed' WHERE id=?", (account_id,))
                return
            db.execute("""INSERT INTO enrollment_templates(account_id,vector_json,job_id) VALUES (?,?,?)
                          ON CONFLICT(account_id) DO UPDATE SET vector_json=excluded.vector_json,
                          job_id=excluded.job_id,updated_at=CURRENT_TIMESTAMP""", (account_id, _json(centroid), job_id))
            db.execute("UPDATE enrollment_jobs SET status='superseded' WHERE account_id=? AND status='pending' AND id<>?",
                       (account_id, job_id))
            db.execute("UPDATE enrollment_jobs SET status='pending',updated_at=CURRENT_TIMESTAMP WHERE id=?", (job_id,))
            db.execute("UPDATE accounts SET enrollment_status='pending' WHERE id=?", (account_id,))
            self._build_pending(db)
            db.execute("INSERT INTO account_audit(actor,action,detail) VALUES (?,?,?)",
                       (account_id, "enrollment_prepared", job_id))

    def ensure_initial_gallery(self):
        """Prepare the first empty gallery without replacing any existing version."""
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if not db.execute("SELECT 1 FROM gallery_versions LIMIT 1").fetchone():
                self._build_pending(db)

    @staticmethod
    def _build_pending(db):
        db.execute("UPDATE enrollment_state SET generation=generation+1 WHERE singleton=1")
        generation = db.execute("SELECT generation FROM enrollment_state WHERE singleton=1").fetchone()[0]
        rows = db.execute("""SELECT t.account_id,t.vector_json FROM enrollment_templates t
                             JOIN accounts a ON a.id=t.account_id WHERE a.active=1 AND a.role='employee'
                             ORDER BY t.account_id""").fetchall()
        identities = {r["account_id"]: _unit(json.loads(r["vector_json"])) for r in rows}
        db.execute("UPDATE gallery_versions SET state='superseded' WHERE state='pending'")
        version = db.execute("INSERT INTO gallery_versions(generation,payload,sha256,state) VALUES (?,'','', 'pending')",
                             (generation,)).lastrowid
        payload = {"schema_version": 1, "model_sha256": MODEL_SHA256,
                   "preprocessing_id": PREPROCESSING_ID, "dimensions": 512,
                   "version": version, "generation": generation, "identities": identities}
        encoded = _json(payload)
        digest = hashlib.sha256(encoded.encode()).hexdigest()
        db.execute("UPDATE gallery_versions SET payload=?,sha256=? WHERE id=?", (encoded, digest, version))
        return version

    @staticmethod
    def _checked_snapshot(db, row):
        if not row or hashlib.sha256(row["payload"].encode()).hexdigest() != row["sha256"]:
            raise ValueError("Gallery integrity check failed")
        data = json.loads(row["payload"])
        if (data.get("schema_version") != 1 or data.get("model_sha256") != MODEL_SHA256
                or data.get("preprocessing_id") != PREPROCESSING_ID or data.get("dimensions") != 512
                or data.get("version") != row["id"] or data.get("generation") != row["generation"]
                or not isinstance(data.get("identities"), dict)):
            raise ValueError("Gallery contract check failed")
        for account_id, vector in data["identities"].items():
            if not EnrollmentService._employee(db, account_id):
                raise ValueError("Gallery contains a revoked identity")
            _unit(vector)
        return data

    def validate_snapshot_in_transaction(self, db, snapshot, account_id=None):
        """Called by the trusted writer within its BEGIN IMMEDIATE transaction."""
        row = db.execute("""SELECT v.* FROM gallery_versions v JOIN enrollment_state s
                            ON s.active_version=v.id WHERE s.singleton=1 AND v.state='active'""").fetchone()
        try:
            current = self._checked_snapshot(db, row)
            return current == snapshot and (account_id is None or account_id in current["identities"])
        except (ValueError, TypeError, KeyError):
            return False

    def active_snapshot(self):
        """Trusted internal method only: contains private biometric vectors."""
        with self.store.connect() as db:
            row = db.execute("""SELECT v.* FROM gallery_versions v JOIN enrollment_state s
                                ON s.active_version=v.id WHERE s.singleton=1 AND v.state='active'""").fetchone()
            if not row:
                return None
            try:
                return self._checked_snapshot(db, row)
            except (ValueError, TypeError, KeyError):
                # Never silently fall back to an old, possibly revoked gallery.
                return None

    def activate_pending(self, loader):
        """Only call while kiosk is idle. Do not publish loader's object early.

        ``loader(snapshot)`` returns a detached model-bound gallery (or raises).
        Only ``status == 'activated'`` authorizes publishing ``loaded``. All
        other outcomes require discarding that detached object. No browser ACK.
        """
        with self._activation:
            with self.store.connect() as db:
                row = db.execute("SELECT * FROM gallery_versions WHERE state='pending' ORDER BY id DESC LIMIT 1").fetchone()
                if not row:
                    return {"status": "unchanged"}
                try:
                    snapshot = self._checked_snapshot(db, row)
                except (ValueError, TypeError, KeyError):
                    db.execute("UPDATE gallery_versions SET state='failed' WHERE id=?", (row["id"],))
                    return {"status": "failed", "reason": "GALLERY_INVALID"}
            try:
                loaded = loader(json.loads(_json(snapshot)))
            except Exception:
                # A bad candidate cannot destroy a still-valid active version.
                return {"status": "failed", "reason": "GALLERY_LOAD_FAILED", "version": row["id"]}
            with self.store.connect() as db:
                db.execute("BEGIN IMMEDIATE")
                state = db.execute("SELECT generation FROM enrollment_state WHERE singleton=1").fetchone()
                current = db.execute("SELECT * FROM gallery_versions WHERE id=? AND state='pending'", (row["id"],)).fetchone()
                if state["generation"] != snapshot["generation"] or not current:
                    return {"status": "stale"}
                try:
                    checked = self._checked_snapshot(db, current)
                except (ValueError, TypeError, KeyError):
                    return {"status": "stale"}
                if checked != snapshot:
                    return {"status": "stale"}
                db.execute("UPDATE gallery_versions SET state='superseded' WHERE state='active'")
                db.execute("UPDATE gallery_versions SET state='active',acknowledged_at=CURRENT_TIMESTAMP WHERE id=?", (row["id"],))
                db.execute("UPDATE enrollment_state SET active_version=? WHERE singleton=1", (row["id"],))
                for account_id in snapshot["identities"]:
                    db.execute("""UPDATE enrollment_jobs SET status='active',updated_at=CURRENT_TIMESTAMP
                                  WHERE id=(SELECT job_id FROM enrollment_templates WHERE account_id=?)
                                  AND status='pending'""", (account_id,))
                    # Do not hide a newer running enrollment job in profile state.
                    if not db.execute("SELECT 1 FROM enrollment_jobs WHERE account_id=? AND status IN ('queued','processing')",
                                      (account_id,)).fetchone():
                        db.execute("UPDATE accounts SET enrollment_status='ready' WHERE id=? AND active=1", (account_id,))
                db.execute("INSERT INTO account_audit(actor,action,detail) VALUES ('kiosk','gallery_ack',?)", (str(row["id"]),))
            return {"status": "activated", "version": row["id"], "snapshot": snapshot, "loaded": loaded}

    def status(self, account_id):
        snapshot = self.active_snapshot()
        with self.store.connect() as db:
            if not self._employee(db, account_id):
                return {"enrollment_status": "revoked", "ready": False, "active_version": None,
                        "pending_version": None, "job": None}
            row = db.execute("SELECT * FROM enrollment_jobs WHERE account_id=? ORDER BY rowid DESC LIMIT 1", (account_id,)).fetchone()
            pending = db.execute("SELECT * FROM gallery_versions WHERE state='pending' ORDER BY id DESC LIMIT 1").fetchone()
            pending_version = None
            if pending:
                try:
                    data = self._checked_snapshot(db, pending)
                    if account_id in data["identities"]:
                        pending_version = pending["id"]
                except (ValueError, TypeError, KeyError):
                    pass
            ready = bool(snapshot and account_id in snapshot["identities"])
            job = self._public_job(row)
            if job and job["status"] in {"queued", "processing", "failed"}:
                phase = job["status"]
            elif pending_version is not None:
                phase = "pending"
            elif ready:
                phase = "ready"
            else:
                phase = "not_enrolled"
            return {"enrollment_status": phase, "ready": ready,
                    "active_version": snapshot["version"] if ready else None,
                    "pending_version": pending_version, "job": job}

    def revoke(self, account_id):
        """Call after Store.delete_account; DB trigger already invalidated ACKs."""
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            return self.revoke_in_transaction(db, account_id)

    def revoke_in_transaction(self, db, account_id):
        """Trusted deletion callback; use the caller's existing transaction."""
        if self._employee(db, account_id):
            raise ValueError("Thu hồi tài khoản trước khi thu hồi gallery.")
        if not db.execute("SELECT 1 FROM accounts WHERE id=?", (account_id,)).fetchone():
            return {"status": "removed"}
        db.execute("DELETE FROM enrollment_templates WHERE account_id=?", (account_id,))
        version = self._build_pending(db)
        db.execute("INSERT INTO account_audit(actor,action,detail) VALUES ('system','gallery_revoke',?)", (account_id,))
        return {"status": "pending", "version": version}

    def import_legacy(self, data):
        """One-time explicit mapping, called only on hash-verified source data.

        Input is NV001..NV004 -> 512-vector. Never infer account from a name or
        attach a removed employee's biometric template to a new registration.
        """
        if not isinstance(data, dict) or set(data) != {"NV001", "NV002", "NV003", "NV004"}:
            raise ValueError("Gallery nguồn phải chứa đúng NV001–NV004.")
        vectors = {key: _unit(value) for key, value in data.items()}
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute("SELECT legacy_imported FROM enrollment_state WHERE singleton=1").fetchone()[0]:
                return {"status": "already_imported", "count": 0}
            rows = db.execute("""SELECT id,legacy_gallery FROM accounts WHERE active=1
                                 AND role='employee' AND legacy_gallery IS NOT NULL""").fetchall()
            labels = [row["legacy_gallery"] for row in rows]
            if any(label not in vectors for label in labels) or len(labels) != len(set(labels)):
                raise ValueError("Ánh xạ gallery ban đầu không rõ ràng; không tự gán theo tên.")
            count = 0
            for row in rows:
                if db.execute("SELECT 1 FROM enrollment_templates WHERE account_id=?", (row["id"],)).fetchone():
                    continue
                if db.execute("SELECT 1 FROM enrollment_jobs WHERE account_id=?", (row["id"],)).fetchone():
                    continue
                db.execute("INSERT INTO enrollment_templates(account_id,vector_json) VALUES (?,?)",
                           (row["id"], _json(vectors[row["legacy_gallery"]])))
                db.execute("UPDATE accounts SET enrollment_status='pending' WHERE id=?", (row["id"],))
                count += 1
            db.execute("UPDATE enrollment_state SET legacy_imported=1 WHERE singleton=1")
            version = self._build_pending(db)
            db.execute("INSERT INTO account_audit(actor,action,detail) VALUES ('local_import','gallery_legacy_import',?)",
                       (_json({"count": count, "version": version}),))
            return {"status": "pending", "count": count, "version": version}
