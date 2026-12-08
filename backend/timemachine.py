"""
TimeMachine — SQLite tabanlı kalıcı durum katmanı.

Elektrik kesintisi veya restart sonrasında sınav state'ini,
öğrenci bilgilerini ve her öğrencinin her soruda yazdığı son
kodu kurtarmak için kullanılır.

Tablolar:
  exam_session   — sınav durum bilgisi (tek satır, id=1)
  students       — bağlanan öğrenciler (student_no PRIMARY KEY)
  code_snapshots — her öğrenci/soru için son kod (INSERT OR REPLACE)
"""

import sqlite3
import os
import threading
import json
import logging
import secrets
import time
from collections import Counter, defaultdict, deque
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from functools import wraps

DB_PATH = os.getenv("EXAMIDE_DB_PATH", os.path.join("grader", "timemachine.db"))
GRADE_CLAIM_SECONDS = 120

_lock = threading.Lock()
_metrics_lock = threading.Lock()
_write_counts = Counter()
_write_latencies = defaultdict(lambda: deque(maxlen=512))


def measure_write(operation):
    @wraps(operation)
    def wrapped(*args, **kwargs):
        start = time.perf_counter()
        try:
            result = operation(*args, **kwargs)
        except Exception:
            with _metrics_lock:
                _write_counts[operation.__name__ + "_errors"] += 1
            raise
        with _metrics_lock:
            _write_counts[operation.__name__] += 1
            _write_latencies[operation.__name__].append((time.perf_counter() - start) * 1000)
        return result
    return wrapped


def write_metrics():
    with _metrics_lock:
        samples = {name: sorted(values) for name, values in _write_latencies.items()}
        return {"counts": dict(_write_counts), "p95_ms": {
            name: round(values[(95 * len(values) - 1) // 100], 2) for name, values in samples.items()
        }}


def _sqlite_sync_mode():
    mode = os.getenv("EXAMIDE_SQLITE_SYNC", "FULL").upper()
    if mode not in {"NORMAL", "FULL"}:
        raise ValueError("EXAMIDE_SQLITE_SYNC must be NORMAL or FULL")
    return mode


def _get_conn() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute(f"PRAGMA synchronous={_sqlite_sync_mode()}")
    return conn


def init_db():
    """Uygulama başlangıcında tabloları oluşturur (varsa dokunmaz)."""
    os.makedirs(os.path.dirname(os.path.abspath(DB_PATH)), exist_ok=True)
    with _lock:
        with closing(sqlite3.connect(DB_PATH, timeout=30)) as conn, conn:
            try:
                check_integrity(conn)
            except sqlite3.DatabaseError as exc:
                raise RuntimeError(
                    f"Database integrity check failed for {DB_PATH}. Restore a verified backup to a "
                    "separate path, then run: python -m backend.recover_drafts "
                    "--database <backup-copy.db> --history <history-dir> --exam-id <exam-id>"
                ) from exc
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute(f"PRAGMA synchronous={_sqlite_sync_mode()}")
            conn.executescript("""
                CREATE TABLE IF NOT EXISTS exam_session (
                    id                    INTEGER PRIMARY KEY DEFAULT 1,
                    exam_id               TEXT    NOT NULL DEFAULT 'exam_001',
                    state                 TEXT    NOT NULL DEFAULT 'idle',
                    language              TEXT,
                    exam_data_json        TEXT,
                    started_at            TEXT,
                    paused_at             TEXT,
                    total_paused_secs     REAL    NOT NULL DEFAULT 0.0,
                    updated_at            TEXT    NOT NULL DEFAULT '',
                    pending_close         INTEGER NOT NULL DEFAULT 0,
                    last_running_at       TEXT
                );

                INSERT OR IGNORE INTO exam_session (id, updated_at)
                VALUES (1, '');

                CREATE TABLE IF NOT EXISTS students (
                    exam_id       TEXT    NOT NULL,
                    student_no    TEXT    NOT NULL,
                    ip            TEXT    NOT NULL,
                    ad            TEXT    NOT NULL DEFAULT '',
                    soyad         TEXT    NOT NULL DEFAULT '',
                    bolum         TEXT,
                    sinif         TEXT,
                    current_q     INTEGER DEFAULT 1,
                    last_seen     TEXT,
                    joined_at     TEXT,
                    PRIMARY KEY (exam_id, student_no)
                );


                CREATE TABLE IF NOT EXISTS code_snapshots (
                    id            INTEGER PRIMARY KEY AUTOINCREMENT,
                    exam_id       TEXT    NOT NULL,
                    student_no    TEXT    NOT NULL,
                    question_id   TEXT    NOT NULL,
                    code          TEXT    NOT NULL,
                    lang          TEXT,
                    saved_at      TEXT    NOT NULL,
                    trigger       TEXT    DEFAULT 'autosave',
                    edited_at     REAL,
                    UNIQUE (exam_id, student_no, question_id)
                );

                CREATE TABLE IF NOT EXISTS process_log (
                    id INTEGER PRIMARY KEY,
                    exam_id TEXT NOT NULL, student_no TEXT NOT NULL,
                    question_id TEXT, timestamp TEXT NOT NULL,
                    kind TEXT NOT NULL, code TEXT, language TEXT
                );
                CREATE INDEX IF NOT EXISTS idx_process_student
                    ON process_log (exam_id, student_no, id);
                CREATE TABLE IF NOT EXISTS edit_events (
                    exam_id TEXT NOT NULL, student_no TEXT NOT NULL, event_id TEXT NOT NULL,
                    question_id TEXT NOT NULL, occurred_at TEXT NOT NULL, received_at TEXT NOT NULL,
                    range_offset INTEGER NOT NULL, range_length INTEGER NOT NULL,
                    inserted_length INTEGER NOT NULL, characters INTEGER NOT NULL, source TEXT NOT NULL,
                    PRIMARY KEY (exam_id, student_no, event_id)
                );
                CREATE INDEX IF NOT EXISTS idx_edit_timeline
                    ON edit_events (exam_id, student_no, occurred_at);
                CREATE TABLE IF NOT EXISTS review_settings (
                    exam_id TEXT PRIMARY KEY, block_size INTEGER NOT NULL, chars_per_minute INTEGER NOT NULL
                );

                CREATE TABLE IF NOT EXISTS participants (
                    exam_id TEXT NOT NULL, student_no TEXT NOT NULL,
                    consent INTEGER NOT NULL DEFAULT 0,
                    consent_version TEXT, consent_at TEXT,
                    PRIMARY KEY (exam_id, student_no)
                );
                CREATE TABLE IF NOT EXISTS exams (
                    exam_id TEXT PRIMARY KEY
                );
                CREATE TABLE IF NOT EXISTS research_exports (
                    exam_id TEXT PRIMARY KEY, cutoff TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS exam_archive (
                    exam_id TEXT PRIMARY KEY, name TEXT NOT NULL, language TEXT NOT NULL,
                    started_at TEXT NOT NULL, closed_at TEXT
                );
                CREATE TABLE IF NOT EXISTS retention_receipts (
                    exam_id TEXT PRIMARY KEY, applied_at TEXT NOT NULL, counts TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS variant_assignments (
                    exam_id TEXT NOT NULL, student_no TEXT NOT NULL, questions TEXT NOT NULL,
                    PRIMARY KEY (exam_id, student_no)
                );
                CREATE TABLE IF NOT EXISTS reference_outputs (
                    exam_id TEXT NOT NULL, input_digest TEXT NOT NULL,
                    output TEXT NOT NULL, output_digest TEXT NOT NULL,
                    PRIMARY KEY (exam_id, input_digest)
                );
                CREATE TABLE IF NOT EXISTS exam_clock (
                    exam_id TEXT NOT NULL, student_no TEXT NOT NULL,
                    extra_seconds INTEGER NOT NULL DEFAULT 0, closed_at TEXT, closed_elapsed REAL,
                    PRIMARY KEY (exam_id, student_no)
                );
                CREATE TABLE IF NOT EXISTS roster (
                    exam_id TEXT NOT NULL, student_no TEXT NOT NULL,
                    first_name TEXT NOT NULL, last_name TEXT NOT NULL, code_hash TEXT NOT NULL,
                    PRIMARY KEY (exam_id, student_no)
                );
                CREATE TABLE IF NOT EXISTS student_locks (
                    exam_id TEXT NOT NULL, student_no TEXT NOT NULL, PRIMARY KEY (exam_id, student_no)
                );
                CREATE TABLE IF NOT EXISTS grade_jobs (
                    exam_id TEXT NOT NULL, student_no TEXT NOT NULL,
                    work TEXT NOT NULL, result TEXT,
                    retry_after REAL NOT NULL DEFAULT 0,
                    claimed_at REAL,
                    claim_token TEXT,
                    PRIMARY KEY (exam_id, student_no)
                );
                CREATE TABLE IF NOT EXISTS grading_actions (
                    version INTEGER PRIMARY KEY, exam_id TEXT NOT NULL, request_id TEXT NOT NULL,
                    activity TEXT NOT NULL, actor TEXT NOT NULL, reason TEXT NOT NULL,
                    timestamp TEXT NOT NULL, payload TEXT NOT NULL, UNIQUE (exam_id, request_id)
                );
                CREATE TABLE IF NOT EXISTS grade_revisions (
                    version INTEGER NOT NULL, student_no TEXT NOT NULL, work TEXT NOT NULL,
                    result TEXT NOT NULL, PRIMARY KEY (version, student_no)
                );
                CREATE TABLE IF NOT EXISTS grade_overrides (
                    version INTEGER NOT NULL, student_no TEXT NOT NULL, question_id TEXT NOT NULL,
                    score REAL NOT NULL, PRIMARY KEY (version, student_no, question_id)
                );
                CREATE TABLE IF NOT EXISTS login_sessions (
                    token_hash TEXT PRIMARY KEY, exam_id TEXT NOT NULL, actor TEXT NOT NULL,
                    expires_at REAL NOT NULL
                );
                CREATE UNIQUE INDEX IF NOT EXISTS idx_student_login
                    ON login_sessions (exam_id, actor) WHERE exam_id != '';
                CREATE TABLE IF NOT EXISTS admin_login_failures (
                    ip TEXT PRIMARY KEY, failures INTEGER NOT NULL,
                    updated_at REAL NOT NULL, retry_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS admin_audit (
                    id INTEGER PRIMARY KEY, exam_id TEXT NOT NULL, timestamp TEXT NOT NULL,
                    action TEXT NOT NULL, actor TEXT NOT NULL, target TEXT
                );
            """)
            conn.execute("BEGIN IMMEDIATE")
            if "pending_close" not in _columns(conn, "exam_session"):
                conn.execute("ALTER TABLE exam_session ADD COLUMN pending_close INTEGER NOT NULL DEFAULT 0")
            if "last_running_at" not in _columns(conn, "exam_session"):
                conn.execute("ALTER TABLE exam_session ADD COLUMN last_running_at TEXT")
            if "closed_elapsed" not in _columns(conn, "exam_clock"):
                conn.execute("ALTER TABLE exam_clock ADD COLUMN closed_elapsed REAL")
            if "claimed_at" not in _columns(conn, "grade_jobs"):
                conn.execute("ALTER TABLE grade_jobs ADD COLUMN claimed_at REAL")
                conn.execute("ALTER TABLE grade_jobs ADD COLUMN claim_token TEXT")
            if "consent_version" not in _columns(conn, "participants"):
                conn.execute("ALTER TABLE participants ADD COLUMN consent_version TEXT")
                conn.execute("ALTER TABLE participants ADD COLUMN consent_at TEXT")
            migrate_exam_scope(conn)


def _columns(conn, table):
    return {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}


def check_integrity(conn):
    messages = [row[0] for row in conn.execute("PRAGMA integrity_check")]
    if messages != ["ok"]:
        raise sqlite3.DatabaseError("; ".join(messages))


def backup_database(directory, retain=5):
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    now = datetime.now(timezone.utc)
    destination = directory / now.strftime("timemachine-%Y%m%dT%H%M%S%fZ.db")
    temporary = destination.with_suffix(".partial")
    try:
        with closing(_get_conn()) as source, closing(sqlite3.connect(temporary)) as target:
            source.backup(target, pages=128, sleep=0.05)
            check_integrity(target)
        os.replace(temporary, destination)
    finally:
        temporary.unlink(missing_ok=True)
    for old in sorted(directory.glob("timemachine-*.db"), reverse=True)[max(1, retain):]:
        old.unlink()
    return now.isoformat()


def migrate_exam_scope(conn):
    if "exam_id" not in _columns(conn, "students"):
        conn.execute("ALTER TABLE students RENAME TO students_legacy")
        conn.execute("""CREATE TABLE students (
            exam_id TEXT NOT NULL, student_no TEXT NOT NULL, ip TEXT NOT NULL,
            ad TEXT NOT NULL DEFAULT '', soyad TEXT NOT NULL DEFAULT '', bolum TEXT, sinif TEXT,
            current_q INTEGER DEFAULT 1, last_seen TEXT, joined_at TEXT,
            PRIMARY KEY (exam_id, student_no)
        )""")
        conn.execute("""
            INSERT INTO students
            SELECT exam_session.exam_id, legacy.student_no, legacy.ip, legacy.ad, legacy.soyad,
                   legacy.bolum, legacy.sinif, legacy.current_q, legacy.last_seen, legacy.joined_at
            FROM students_legacy legacy CROSS JOIN exam_session WHERE exam_session.id = 1
        """)
        conn.execute("DROP TABLE students_legacy")
    if "exam_id" not in _columns(conn, "code_snapshots"):
        conn.execute("ALTER TABLE code_snapshots RENAME TO code_snapshots_legacy")
        conn.execute("""CREATE TABLE code_snapshots (
            id INTEGER PRIMARY KEY AUTOINCREMENT, exam_id TEXT NOT NULL, student_no TEXT NOT NULL,
            question_id TEXT NOT NULL, code TEXT NOT NULL, lang TEXT, saved_at TEXT NOT NULL,
            trigger TEXT DEFAULT 'autosave', edited_at REAL, UNIQUE (exam_id, student_no, question_id)
        )""")
        conn.execute("""INSERT INTO code_snapshots
            SELECT legacy.id, exam_session.exam_id, legacy.student_no, legacy.question_id,
                   legacy.code, legacy.lang, legacy.saved_at, legacy.trigger, NULL
            FROM code_snapshots_legacy legacy CROSS JOIN exam_session WHERE exam_session.id = 1
        """)
        conn.execute("DROP TABLE code_snapshots_legacy")

@measure_write
def save_exam_session(
    exam_id: str,
    state: str,
    language,
    exam_data_json,
    started_at,        # datetime | None
    paused_at,         # datetime | None
    total_paused_secs: float,
    new_exam=False,
    submissions=(),
    changed_at=None,
    pending_close=False,
    review_thresholds=None,
):
    """pool_manager'ın exam state'ini DB'ye yazar."""
    now_str = (changed_at or datetime.now(timezone.utc)).isoformat()

    def fmt(dt):
        return dt.isoformat() if dt else None

    with _lock:
        conn = _get_conn()
        with closing(conn), conn:
            if new_exam:
                if conn.execute("SELECT 1 FROM retention_receipts WHERE exam_id=?", (exam_id,)).fetchone():
                    raise ValueError("Use a new exam ID for each sitting")
                count = conn.execute("UPDATE roster SET exam_id = ? WHERE exam_id = ''",
                                     (exam_id,)).rowcount
                if not count:
                    raise ValueError("Import a student roster before starting the exam")
                conn.execute("INSERT INTO exams VALUES (?)", (exam_id,))
                if review_thresholds:
                    conn.execute("INSERT INTO review_settings VALUES (?, ?, ?)", (
                        exam_id, review_thresholds["block_size"], review_thresholds["chars_per_minute"],
                    ))
            if started_at and language:
                definition = json.loads(exam_data_json)
                conn.execute("""
                    INSERT INTO exam_archive VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT(exam_id) DO UPDATE SET closed_at=excluded.closed_at
                """, (exam_id, str(definition.get("name") or exam_id), language, fmt(started_at),
                      now_str if state == "ended" and not pending_close else None))
            conn.execute("""
                INSERT INTO exam_session
                    (id, exam_id, state, language, exam_data_json,
                     started_at, paused_at, total_paused_secs, updated_at, pending_close, last_running_at)
                VALUES (1, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    exam_id           = excluded.exam_id,
                    state             = excluded.state,
                    language          = excluded.language,
                    exam_data_json    = excluded.exam_data_json,
                    started_at        = excluded.started_at,
                    paused_at         = excluded.paused_at,
                    total_paused_secs = excluded.total_paused_secs,
                    updated_at        = excluded.updated_at,
                    pending_close     = excluded.pending_close,
                    last_running_at   = excluded.last_running_at
            """, (
                exam_id, state, language, exam_data_json,
                fmt(started_at), fmt(paused_at), total_paused_secs, now_str, pending_close,
                now_str if state == "running" else None,
            ))
            _insert_draft_grades(conn, exam_id, submissions)


def _insert_draft_grades(conn, exam_id, submissions):
    conn.executemany("""
        INSERT OR IGNORE INTO grade_jobs (exam_id, student_no, work) VALUES (?, ?, ?)
    """, ((exam_id, student, json.dumps(work)) for student, work in submissions))


def queue_draft_grades(exam_id, submissions):
    with _lock, closing(_get_conn()) as conn, conn:
        _insert_draft_grades(conn, exam_id, submissions)


def mark_exam_running(exam_id, timestamp):
    with _lock, closing(_get_conn()) as conn, conn:
        conn.execute("UPDATE exam_session SET last_running_at = ? WHERE id = 1 AND exam_id = ? AND state = 'running'",
                     (timestamp.isoformat(), exam_id))


def load_exam_clock(exam_id):
    with _lock, closing(_get_conn()) as conn:
        return [dict(row) for row in conn.execute("SELECT * FROM exam_clock WHERE exam_id = ?", (exam_id,))]


def extend_exam_clock(exam_id, student, seconds):
    with _lock, closing(_get_conn()) as conn, conn:
        conn.execute("""
            INSERT INTO exam_clock (exam_id, student_no, extra_seconds) VALUES (?, ?, ?)
            ON CONFLICT(exam_id, student_no) DO UPDATE SET extra_seconds = extra_seconds + excluded.extra_seconds
        """, (exam_id, student or "", seconds))
        conn.execute("""
            UPDATE login_sessions SET expires_at = expires_at + ?
            WHERE exam_id = ? AND (? IS NULL OR actor = ?) AND expires_at > ?
        """, (seconds, exam_id, student, student, time.time()))


def save_student_cutoffs(exam_id, cutoffs):
    with _lock, closing(_get_conn()) as conn, conn:
        conn.executemany("""
            INSERT INTO exam_clock (exam_id, student_no, closed_at, closed_elapsed) VALUES (?, ?, ?, ?)
            ON CONFLICT(exam_id, student_no) DO UPDATE SET closed_at = excluded.closed_at,
                closed_elapsed = excluded.closed_elapsed
            WHERE exam_clock.closed_at IS NULL
        """, ((exam_id, student, cutoff.isoformat(), elapsed) for student, (cutoff, elapsed) in cutoffs.items()))


def load_exam_session():
    """
    DB'deki exam_session satırını dict olarak döner.
    state='idle' ve started_at=None ise None döner (taze başlangıç).
    """
    with _lock:
        conn = _get_conn()
        row = conn.execute(
            "SELECT * FROM exam_session WHERE id = 1"
        ).fetchone()
        conn.close()

    if row is None:
        return None
    d = dict(row)
    # state idle + başlamamış → kurtarılacak bir şey yok
    if d["state"] == "idle" and not d["started_at"]:
        return None
    return d


def stage_roster(rows):
    with _lock, closing(_get_conn()) as conn, conn:
        conn.execute("DELETE FROM roster WHERE exam_id = ''")
        conn.executemany("INSERT INTO roster VALUES ('', ?, ?, ?, ?)", rows)


def roster_student(exam_id, student):
    with _lock, closing(_get_conn()) as conn:
        return conn.execute(
            """SELECT first_name, last_name, code_hash, locks.student_no IS NOT NULL AS locked
               FROM roster LEFT JOIN student_locks locks USING (exam_id, student_no)
               WHERE exam_id = ? AND student_no = ?""",
            (exam_id, student),
        ).fetchone()


def change_student_access(exam_id, student, action, new_hash=None):
    with _lock, closing(_get_conn()) as conn, conn:
        if action == "unlock":
            conn.execute("DELETE FROM student_locks WHERE exam_id=? AND student_no=?", (exam_id, student))
            return
        if action == "lock":
            conn.execute("INSERT OR IGNORE INTO student_locks VALUES (?, ?)", (exam_id, student))
        elif action == "reset_code":
            conn.execute("UPDATE roster SET code_hash=? WHERE exam_id=? AND student_no=?",
                         (new_hash, exam_id, student))
        conn.execute("DELETE FROM login_sessions WHERE exam_id=? AND actor=?", (exam_id, student))


def student_progress(exam_id):
    with _lock, closing(_get_conn()) as conn:
        return conn.execute("""
            SELECT r.student_no, r.first_name, r.last_name, s.ip, s.current_q, s.last_seen,
                   l.student_no IS NOT NULL AS locked, j.student_no IS NOT NULL AS submitted,
                   COALESCE(p.runs, 0) AS runs, COALESCE(p.tests, 0) AS tests,
                   COALESCE(p.session_flags, 0) AS session_flags, d.last_save
            FROM roster r
            LEFT JOIN students s USING (exam_id, student_no)
            LEFT JOIN student_locks l USING (exam_id, student_no)
            LEFT JOIN grade_jobs j USING (exam_id, student_no)
            LEFT JOIN (
                SELECT exam_id, student_no, SUM(kind='run') AS runs, SUM(kind='test') AS tests,
                       SUM(kind IN ('ip_change', 'concurrent_login')) AS session_flags
                FROM process_log WHERE exam_id=? GROUP BY student_no
            ) p USING (exam_id, student_no)
            LEFT JOIN (
                SELECT exam_id, student_no, MAX(saved_at) AS last_save FROM code_snapshots
                WHERE exam_id=? GROUP BY student_no
            ) d USING (exam_id, student_no)
            WHERE r.exam_id=? ORDER BY r.student_no
        """, (exam_id, exam_id, exam_id)).fetchall()


def variant_assignment(exam_id, student):
    with _lock, closing(_get_conn()) as conn:
        row = conn.execute("SELECT questions FROM variant_assignments WHERE exam_id=? AND student_no=?",
                           (exam_id, student)).fetchone()
    return json.loads(row["questions"]) if row else None


def save_variant_assignment(exam_id, student, questions):
    with _lock, closing(_get_conn()) as conn, conn:
        conn.execute("INSERT OR IGNORE INTO variant_assignments VALUES (?, ?, ?)",
                     (exam_id, student, json.dumps(questions, allow_nan=False)))
        return json.loads(conn.execute(
            "SELECT questions FROM variant_assignments WHERE exam_id=? AND student_no=?", (exam_id, student),
        ).fetchone()["questions"])


def reference_output(exam_id, input_digest):
    with _lock, closing(_get_conn()) as conn:
        return conn.execute("SELECT output, output_digest FROM reference_outputs WHERE exam_id=? AND input_digest=?",
                            (exam_id, input_digest)).fetchone()


def save_reference_output(exam_id, input_digest, output, output_digest):
    with _lock, closing(_get_conn()) as conn, conn:
        conn.execute("INSERT OR IGNORE INTO reference_outputs VALUES (?, ?, ?, ?)",
                     (exam_id, input_digest, output, output_digest))
        return conn.execute("SELECT output, output_digest FROM reference_outputs WHERE exam_id=? AND input_digest=?",
                            (exam_id, input_digest)).fetchone()


# ── students ──────────────────────────────────────────────────────────────────

def save_student(exam_id, ip: str, student_no: str, ad: str, soyad: str,
                 bolum, sinif,
                 current_q: int = 1, last_seen = None):
    """Öğrenciyi DB'ye ekler veya günceller."""
    joined = datetime.now(timezone.utc).isoformat()
    with _lock:
        conn = _get_conn()
        with conn:
            conn.execute("""
                INSERT INTO students
                    (exam_id, student_no, ip, ad, soyad, bolum, sinif,
                     current_q, last_seen, joined_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(exam_id, student_no) DO UPDATE SET
                    ip         = excluded.ip,
                    ad         = excluded.ad,
                    soyad      = excluded.soyad,
                    bolum      = excluded.bolum,
                    sinif      = excluded.sinif,
                    current_q  = excluded.current_q,
                    last_seen  = excluded.last_seen
            """, (exam_id, student_no, ip, ad, soyad, bolum, sinif,
                  current_q, last_seen, joined))
        conn.close()


def update_student_question(exam_id, student_no: str, question_no: int, last_seen: str):
    """Öğrencinin bulunduğu soruyu ve son görülme zamanını günceller."""
    with _lock:
        conn = _get_conn()
        with conn:
            conn.execute("""
                UPDATE students
                SET current_q = ?, last_seen = ?
                WHERE exam_id = ? AND student_no = ?
            """, (question_no, last_seen, exam_id, student_no))
        conn.close()


def update_student_last_seen(exam_id, student_no: str, last_seen: str, new_ip = None):
    """Öğrencinin son görülme zamanını (ve opsiyonel IP'yi) günceller."""
    with _lock:
        conn = _get_conn()
        with conn:
            if new_ip:
                conn.execute("""
                    UPDATE students SET last_seen = ?, ip = ? WHERE exam_id = ? AND student_no = ?
                """, (last_seen, new_ip, exam_id, student_no))
            else:
                conn.execute("""
                    UPDATE students SET last_seen = ? WHERE exam_id = ? AND student_no = ?
                """, (last_seen, exam_id, student_no))
        conn.close()


def load_all_students(exam_id) -> list[dict]:
    """DB'deki tüm öğrencileri döner."""
    with _lock:
        conn = _get_conn()
        rows = conn.execute("SELECT * FROM students WHERE exam_id = ?", (exam_id,)).fetchall()
        conn.close()
    return [dict(r) for r in rows]


# ── code_snapshots ────────────────────────────────────────────────────────────

@measure_write
def save_snapshots(exam_id, student_no, answers, language, trigger, *, update_latest=True, edited_at=None,
                   edit_events=()):
    with _lock, closing(_get_conn()) as conn:
        with conn:
            conn.execute("INSERT OR IGNORE INTO participants (exam_id, student_no) VALUES (?, ?)",
                         (exam_id, student_no))
            mirrored = _write_snapshots(
                conn, exam_id, student_no, answers, language, trigger, update_latest, edited_at,
            )
            _write_edit_events(conn, exam_id, student_no, edit_events)
        for row in mirrored:
            append_history(exam_id, student_no, row)
    return {row["question_id"]: row["timestamp"] for row in mirrored if row["applies_to_draft"]}


def _write_snapshots(conn, exam_id, student_no, answers, language, trigger, update_latest, edited_at=None):
    now = datetime.now(timezone.utc)
    timestamp = now.isoformat()
    mirrored = []
    for question_id, code in answers.items():
        if update_latest:
            cursor = conn.execute("""
                INSERT INTO code_snapshots
                    (exam_id, student_no, question_id, code, lang, saved_at, trigger, edited_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(exam_id, student_no, question_id) DO UPDATE SET
                    code = excluded.code, lang = excluded.lang,
                    saved_at = excluded.saved_at, trigger = excluded.trigger, edited_at = excluded.edited_at
                WHERE (code_snapshots.edited_at IS NULL OR excluded.edited_at >= code_snapshots.edited_at)
                  AND (code_snapshots.code != excluded.code OR excluded.trigger != 'autosave'
                       OR COALESCE(code_snapshots.edited_at, 0) < excluded.edited_at)
            """, (exam_id, student_no, question_id, code, language, timestamp, trigger,
                  edited_at.get(question_id, now.timestamp()) if edited_at else now.timestamp()))
            if not cursor.rowcount:
                continue
        conn.execute("""
            INSERT INTO process_log (exam_id, student_no, question_id, timestamp, kind, code, language)
            VALUES (?, ?, ?, ?, ?, ?, ?)
        """, (exam_id, student_no, question_id, timestamp, trigger, code, language))
        mirrored.append({"timestamp": timestamp, "question_id": question_id,
                         "code": code, "language": language, "kind": trigger,
                         "applies_to_draft": update_latest})
    return mirrored


def record_event(exam_id, student_no, question_id, kind):
    timestamp = datetime.now(timezone.utc).isoformat()
    with _lock, closing(_get_conn()) as conn, conn:
        conn.execute("""
            INSERT INTO process_log (exam_id, student_no, question_id, timestamp, kind)
            VALUES (?, ?, ?, ?, ?)
        """, (exam_id, student_no, question_id, timestamp, kind))


def _write_edit_events(conn, exam_id, student_no, events):
    if events:
        received = datetime.now(timezone.utc).isoformat()
        conn.executemany("""
            INSERT OR IGNORE INTO edit_events
                (exam_id, student_no, event_id, question_id, occurred_at, received_at,
                 range_offset, range_length, inserted_length, characters, source)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, ((exam_id, student_no, event_id, question_id, timestamp, received,
               offset, length, inserted, characters, source)
              for event_id, question_id, timestamp, offset, length, inserted, characters, source in events))


def edit_history(exam_id, student_no):
    with closing(_get_conn()) as conn:
        return [dict(row) for row in conn.execute("""
            SELECT occurred_at AS timestamp, question_id, range_offset, range_length, inserted_length,
                   characters, source, 'edit' AS kind
            FROM edit_events WHERE exam_id = ? AND student_no = ? ORDER BY occurred_at, rowid
        """, (exam_id, student_no))]


def review_settings(exam_id):
    with closing(_get_conn()) as conn:
        row = conn.execute("SELECT block_size, chars_per_minute FROM review_settings WHERE exam_id = ?",
                           (exam_id,)).fetchone()
    return dict(row) if row else None


def update_review_settings(exam_id, block_size, rate):
    with _lock, closing(_get_conn()) as conn, conn:
        if not conn.execute("SELECT 1 FROM exams WHERE exam_id = ?", (exam_id,)).fetchone():
            return False
        conn.execute("""
            INSERT INTO review_settings VALUES (?, ?, ?)
            ON CONFLICT(exam_id) DO UPDATE SET block_size = excluded.block_size,
                chars_per_minute = excluded.chars_per_minute
        """, (exam_id, block_size, rate))
        return True


def review_roster(exam_id):
    with closing(_get_conn()) as conn:
        return [dict(row) for row in conn.execute("""
            SELECT student_no, first_name, last_name FROM roster WHERE exam_id = ?
            UNION ALL
            SELECT p.student_no, '', '' FROM participants p
            WHERE p.exam_id = ? AND NOT EXISTS (
                SELECT 1 FROM roster r WHERE r.exam_id = p.exam_id AND r.student_no = p.student_no
            ) ORDER BY student_no
        """, (exam_id, exam_id))]


def process_history(exam_id, student_no):
    with _lock, closing(_get_conn()) as conn:
        rows = conn.execute("""
            SELECT timestamp, question_id, kind, code, language
            FROM process_log WHERE exam_id = ? AND student_no = ? ORDER BY id
        """, (exam_id, student_no)).fetchall()
    path = os.path.join(os.path.dirname(DB_PATH), "history", exam_id, student_no + ".jsonl")
    records = []
    # Legacy per-student files may contain frames written before the log table existed.
    try:
        with open(path, "rb") as stream:
            for line in stream:
                try:
                    record = json.loads(line)
                    if (isinstance(record, dict) and "kind" not in record
                            and isinstance(record.get("question_id"), str) and isinstance(record.get("code"), str)):
                        datetime.fromisoformat(record["timestamp"])
                        records.append(record)
                except (ValueError, TypeError, KeyError):
                    continue
    except FileNotFoundError:
        pass
    return records + [dict(row) for row in rows]


def add_participant(exam_id, student_no):
    with _lock, closing(_get_conn()) as conn, conn:
        conn.execute("INSERT OR IGNORE INTO participants (exam_id, student_no) VALUES (?, ?)",
                     (exam_id, student_no))


def set_consent(exam_id, student_no, consent, version):
    with _lock, closing(_get_conn()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        if conn.execute("SELECT 1 FROM research_exports WHERE exam_id=?", (exam_id,)).fetchone():
            return False
        conn.execute("""
            INSERT INTO participants (exam_id, student_no, consent, consent_version, consent_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(exam_id, student_no) DO UPDATE SET
                consent = excluded.consent, consent_version = excluded.consent_version, consent_at = excluded.consent_at
        """, (exam_id, student_no, consent, version, datetime.now(timezone.utc).isoformat()))
        return True


def record_research_export(exam_id):
    with _lock, closing(_get_conn()) as conn, conn:
        conn.execute("INSERT OR IGNORE INTO research_exports VALUES (?, ?)",
                     (exam_id, datetime.now(timezone.utc).isoformat()))


def roster_identifiers(exam_id):
    with _lock, closing(_get_conn()) as conn:
        return conn.execute("""
            SELECT roster.student_no, first_name, last_name, ip FROM roster
            LEFT JOIN students USING (exam_id, student_no) WHERE roster.exam_id=?
        """, (exam_id,)).fetchall()


def participants(exam_id, consenting_only=False):
    with _lock, closing(_get_conn()) as conn:
        rows = conn.execute("""
            SELECT student_no FROM participants
            WHERE exam_id = ? AND (? = 0 OR consent = 1) ORDER BY student_no
        """, (exam_id, consenting_only)).fetchall()
    return [row["student_no"] for row in rows]


def has_consent(exam_id, student_no):
    with _lock, closing(_get_conn()) as conn:
        row = conn.execute("SELECT consent FROM participants WHERE exam_id = ? AND student_no = ?",
                           (exam_id, student_no)).fetchone()
    return bool(row and row["consent"])


@measure_write
def save_submission(exam_id, student_no, work, *, edit_events=()):
    with _lock, closing(_get_conn()) as conn:
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            existing = conn.execute("SELECT 1 FROM grade_jobs WHERE exam_id = ? AND student_no = ?",
                                    (exam_id, student_no)).fetchone()
            if existing:
                return False
            conn.execute("INSERT OR IGNORE INTO participants (exam_id, student_no) VALUES (?, ?)",
                         (exam_id, student_no))
            mirrored = _write_snapshots(
                conn, exam_id, student_no, work["answers"], work["language"], "submit", True,
            )
            _write_edit_events(conn, exam_id, student_no, edit_events)
            drafts = conn.execute("SELECT question_id, code FROM code_snapshots WHERE exam_id = ? AND student_no = ?",
                                  (exam_id, student_no)).fetchall()
            submission = {**work, "answers": {row["question_id"]: row["code"] for row in drafts}}
            conn.execute("INSERT INTO grade_jobs (exam_id, student_no, work) VALUES (?, ?, ?)",
                         (exam_id, student_no, json.dumps(submission)))
        for row in mirrored:
            append_history(exam_id, student_no, row)
    return True


def next_grade():
    now = time.time()
    token = secrets.token_hex(16)
    with _lock, closing(_get_conn()) as conn, conn:
        row = conn.execute("""
            UPDATE grade_jobs SET claimed_at = ?, claim_token = ?
            WHERE rowid = (
                SELECT rowid FROM grade_jobs WHERE result IS NULL AND retry_after <= ?
                    AND (claimed_at IS NULL OR claimed_at <= ?) ORDER BY rowid LIMIT 1
            )
            RETURNING exam_id, student_no, work
        """, (now, token, now, now - GRADE_CLAIM_SECONDS)).fetchone()
    if row is not None:
        return row["exam_id"], row["student_no"], json.loads(row["work"]), token
    return None


def grade_result(exam_id, student_no):
    with _lock, closing(_get_conn()) as conn:
        row = conn.execute("SELECT result FROM grade_jobs WHERE exam_id = ? AND student_no = ?",
                           (exam_id, student_no)).fetchone()
    if row is None:
        return None
    return json.loads(row["result"]) if row["result"] else {}


def renew_grade_claim(exam_id, student_no, token):
    with _lock, closing(_get_conn()) as conn, conn:
        return conn.execute("""
            UPDATE grade_jobs SET claimed_at = ?
            WHERE exam_id = ? AND student_no = ? AND claim_token = ? AND result IS NULL
        """, (time.time(), exam_id, student_no, token)).rowcount == 1


@measure_write
def finish_grade(exam_id, student_no, result, token):
    with _lock, closing(_get_conn()) as conn, conn:
        conn.execute("""
            UPDATE grade_jobs
            SET result = ?, claimed_at = NULL, claim_token = NULL
            WHERE exam_id = ? AND student_no = ? AND claim_token = ? AND result IS NULL
        """, (json.dumps(result), exam_id, student_no, token))


def delay_grade(exam_id, student_no, token):
    with _lock, closing(_get_conn()) as conn, conn:
        conn.execute("""
            UPDATE grade_jobs SET retry_after = ?, claimed_at = NULL, claim_token = NULL
            WHERE exam_id = ? AND student_no = ? AND claim_token = ? AND result IS NULL
        """, (time.time() + 15, exam_id, student_no, token))


def results_for(exam_id):
    with _lock, closing(_get_conn()) as conn:
        rows = conn.execute("SELECT student_no, result FROM grade_jobs WHERE exam_id = ? ORDER BY student_no",
                            (exam_id,)).fetchall()
    return {row["student_no"]: json.loads(row["result"]) if row["result"] else None for row in rows}


def archived_exams():
    with _lock, closing(_get_conn()) as conn:
        rows = conn.execute("""
            SELECT exams.exam_id, COALESCE(a.name, exams.exam_id) AS name, a.language, a.started_at, a.closed_at
            FROM exams LEFT JOIN exam_archive a USING (exam_id) ORDER BY a.started_at DESC, exams.exam_id
        """).fetchall()
    return [dict(row) for row in rows]


def migrate_legacy_results(exam_id, results):
    with _lock, closing(_get_conn()) as conn, conn:
        if conn.execute("SELECT 1 FROM retention_receipts WHERE exam_id=?", (exam_id,)).fetchone():
            return
        if results:
            conn.execute("INSERT OR IGNORE INTO exams VALUES (?)", (exam_id,))
        conn.executemany("""
            INSERT OR IGNORE INTO grade_jobs (exam_id, student_no, work, result) VALUES (?, ?, '{}', ?)
        """, ((exam_id, student, json.dumps(result)) for student, result in results.items()))


def grading_report(exam_id):
    with _lock, closing(_get_conn()) as conn:
        rows = conn.execute("""
            SELECT jobs.student_no, roster.first_name, roster.last_name, jobs.work, jobs.result
            FROM grade_jobs AS jobs LEFT JOIN roster
                ON roster.exam_id = jobs.exam_id AND roster.student_no = jobs.student_no
            WHERE jobs.exam_id = ? ORDER BY jobs.student_no
        """, (exam_id,)).fetchall()
    return [{
        "student_no": row["student_no"], "first_name": row["first_name"], "last_name": row["last_name"],
        "work": json.loads(row["work"]), "result": json.loads(row["result"]) if row["result"] else {},
    } for row in rows]


def grading_backlog():
    with closing(_get_conn()) as conn:
        row = conn.execute("""
            SELECT COUNT(*) AS pending, COUNT(claimed_at) AS claimed
            FROM grade_jobs WHERE result IS NULL
        """).fetchone()
    return dict(row)


def load_student_codes(student_no: str, exam_id=None) -> dict:
    """
    Bir öğrencinin tüm sorulardaki son kodlarını döner.
    Dönüş: { "q1": {"code": "...", "lang": "python", "saved_at": "..."}, ... }
    """
    with _lock:
        conn = _get_conn()
        rows = conn.execute("""
            SELECT question_id, code, lang, saved_at, edited_at
            FROM code_snapshots
            WHERE student_no = ? AND exam_id = COALESCE(?, (SELECT exam_id FROM exam_session WHERE id = 1))
        """, (student_no, exam_id)).fetchall()
        conn.close()

    return {
        row["question_id"]: {
            "code":     row["code"],
            "lang":     row["lang"],
            "saved_at": row["saved_at"],
            "edited_at": row["edited_at"],
        }
        for row in rows
    }


def load_all_snapshots() -> list[dict]:
    """Tüm snapshot'ları döner (admin export / debug için)."""
    with _lock:
        conn = _get_conn()
        rows = conn.execute("SELECT * FROM code_snapshots").fetchall()
        conn.close()
    return [dict(r) for r in rows]


def get_db_stats() -> dict:
    """
    Admin paneli için TimeMachine istatistiklerini döner.
    Dönüş:
        has_session   — kurtarılabilir oturum var mı
        session_state — idle | running | paused | ended
        exam_id       — kaydedilmiş sınav ID
        started_at    — başlangıç zamanı
        updated_at    — son güncelleme zamanı
        student_count — DB'deki öğrenci sayısı
        snapshot_count— toplam kod snapshot sayısı
        db_path       — DB dosya yolu
    """
    with _lock:
        conn = _get_conn()
        row = conn.execute("SELECT * FROM exam_session WHERE id = 1").fetchone()
        current = row["exam_id"] if row and row["state"] != "idle" else None
        student_count = conn.execute("SELECT COUNT(*) FROM students WHERE exam_id = ?", (current,)).fetchone()[0]
        snapshot_count = conn.execute("SELECT COUNT(*) FROM code_snapshots WHERE exam_id = ?", (current,)).fetchone()[0]
        conn.close()

    if row is None:
        return {
            "has_session": False,
            "session_state": "idle",
            "exam_id": None,
            "started_at": None,
            "updated_at": None,
            "student_count": student_count,
            "snapshot_count": snapshot_count,
            "db_path": DB_PATH,
        }

    d = dict(row)
    has_session = d["state"] not in ("idle",) or bool(d.get("started_at"))
    return {
        "has_session":    has_session,
        "session_state":  d["state"],
        "exam_id":        d["exam_id"],
        "started_at":     d.get("started_at"),
        "updated_at":     d.get("updated_at"),
        "student_count":  student_count,
        "snapshot_count": snapshot_count,
        "db_path":        DB_PATH,
    }


def reset_db():
    """
    Etkin oturumu kapatır. Arşiv kayıtlarını korur.
    """
    with _lock:
        conn = _get_conn()
        with conn:
            conn.executescript("""
                DELETE FROM roster WHERE exam_id = '';
                UPDATE exam_session SET
                    state = 'idle',
                    language = NULL,
                    exam_data_json = NULL,
                    started_at = NULL,
                    paused_at = NULL,
                    total_paused_secs = 0.0,
                    updated_at = '',
                    pending_close = 0,
                    last_running_at = NULL
                WHERE id = 1;
            """)
        conn.close()

def clear_history():
    """
    grader/history klasöründeki tüm JSONL dosyalarını siler.
    Yeni sınav başlatılırken eski geçmişin temizlenmesi için kullanılır.
    """
    import shutil
    with _lock, closing(_get_conn()) as conn, conn:
        conn.execute("DELETE FROM process_log")
        conn.execute("DELETE FROM edit_events")
        conn.execute("DELETE FROM review_settings")
        conn.execute("DELETE FROM participants")
        conn.execute("DELETE FROM research_exports")
        conn.execute("DELETE FROM roster")
        conn.execute("DELETE FROM student_locks")
        conn.execute("DELETE FROM grade_jobs")
        conn.execute("DELETE FROM grade_overrides")
        conn.execute("DELETE FROM grade_revisions")
        conn.execute("DELETE FROM grading_actions")
        conn.execute("DELETE FROM exam_archive")
        conn.execute("DELETE FROM variant_assignments")
        conn.execute("DELETE FROM reference_outputs")
        conn.execute("DELETE FROM code_snapshots")
        conn.execute("DELETE FROM students")
        conn.execute("DELETE FROM exams")
        conn.execute("DELETE FROM exam_clock")
        conn.execute("DELETE FROM login_sessions WHERE exam_id != ''")
        conn.execute("DELETE FROM admin_audit")
    history_base = os.path.join(os.path.dirname(DB_PATH), "history")
    if os.path.exists(history_base):
        shutil.rmtree(history_base)
        os.makedirs(history_base, exist_ok=True)


def append_history(exam_id, student_no, record):
    directory = os.path.join(os.path.dirname(DB_PATH), "history", exam_id)
    try:
        os.makedirs(directory, exist_ok=True)
        with open(os.path.join(directory, student_no + ".jsonl"), "a", encoding="utf-8") as stream:
            stream.write(json.dumps(record, ensure_ascii=False) + "\n")
    except OSError:
        logging.exception("Could not mirror snapshot to JSONL")
