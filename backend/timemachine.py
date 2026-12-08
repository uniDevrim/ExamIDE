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
from contextlib import closing
from datetime import datetime, timezone

DB_PATH = os.getenv("EXAMIDE_DB_PATH", os.path.join("grader", "timemachine.db"))

_lock = threading.Lock()


def _get_conn() -> sqlite3.Connection:
    mode = os.getenv("EXAMIDE_SQLITE_SYNC", "FULL").upper()
    if mode not in {"NORMAL", "FULL"}:
        raise ValueError("EXAMIDE_SQLITE_SYNC must be NORMAL or FULL")
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute(f"PRAGMA synchronous={mode}")
    return conn


def init_db():
    """Uygulama başlangıcında tabloları oluşturur (varsa dokunmaz)."""
    os.makedirs(os.path.dirname(os.path.abspath(DB_PATH)), exist_ok=True)
    with _lock:
        conn = _get_conn()
        conn.execute("PRAGMA journal_mode=WAL")
        with conn:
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
                    updated_at            TEXT    NOT NULL DEFAULT ''
                );

                INSERT OR IGNORE INTO exam_session (id, updated_at)
                VALUES (1, '');

                CREATE TABLE IF NOT EXISTS students (
                    student_no    TEXT    PRIMARY KEY,
                    ip            TEXT    NOT NULL,
                    ad            TEXT    NOT NULL DEFAULT '',
                    soyad         TEXT    NOT NULL DEFAULT '',
                    bolum         TEXT,
                    sinif         TEXT,
                    current_q     INTEGER DEFAULT 1,
                    last_seen     TEXT,
                    joined_at     TEXT
                );


                CREATE UNIQUE INDEX IF NOT EXISTS idx_student_no
                    ON students (student_no);

                CREATE TABLE IF NOT EXISTS code_snapshots (
                    id            INTEGER PRIMARY KEY AUTOINCREMENT,
                    student_no    TEXT    NOT NULL,
                    question_id   TEXT    NOT NULL,
                    code          TEXT    NOT NULL,
                    lang          TEXT,
                    saved_at      TEXT    NOT NULL,
                    trigger       TEXT    DEFAULT 'autosave'
                );

                CREATE UNIQUE INDEX IF NOT EXISTS idx_snapshot_uniq
                    ON code_snapshots (student_no, question_id);

                CREATE TABLE IF NOT EXISTS process_log (
                    id INTEGER PRIMARY KEY,
                    exam_id TEXT NOT NULL, student_no TEXT NOT NULL,
                    question_id TEXT, timestamp TEXT NOT NULL,
                    kind TEXT NOT NULL, code TEXT, language TEXT
                );
                CREATE INDEX IF NOT EXISTS idx_process_student
                    ON process_log (exam_id, student_no, id);

                CREATE TABLE IF NOT EXISTS participants (
                    exam_id TEXT NOT NULL, student_no TEXT NOT NULL,
                    consent INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (exam_id, student_no)
                );
                CREATE TABLE IF NOT EXISTS exams (
                    exam_id TEXT PRIMARY KEY
                );
                CREATE TABLE IF NOT EXISTS roster (
                    exam_id TEXT NOT NULL, student_no TEXT NOT NULL,
                    first_name TEXT NOT NULL, last_name TEXT NOT NULL, code_hash TEXT NOT NULL,
                    PRIMARY KEY (exam_id, student_no)
                );
                CREATE TABLE IF NOT EXISTS grade_jobs (
                    exam_id TEXT NOT NULL, student_no TEXT NOT NULL,
                    work TEXT NOT NULL, result TEXT,
                    retry_after REAL NOT NULL DEFAULT 0,
                    PRIMARY KEY (exam_id, student_no)
                );
            """)
        conn.close()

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
):
    """pool_manager'ın exam state'ini DB'ye yazar."""
    now_str = (changed_at or datetime.now(timezone.utc)).isoformat()

    def fmt(dt):
        return dt.isoformat() if dt else None

    with _lock:
        conn = _get_conn()
        with closing(conn), conn:
            if new_exam:
                count = conn.execute("UPDATE roster SET exam_id = ? WHERE exam_id = ''",
                                     (exam_id,)).rowcount
                if not count:
                    raise ValueError("Import a student roster before starting the exam")
                conn.execute("INSERT INTO exams VALUES (?)", (exam_id,))
                conn.execute("DELETE FROM code_snapshots")
                conn.execute("DELETE FROM students")
            conn.execute("""
                INSERT INTO exam_session
                    (id, exam_id, state, language, exam_data_json,
                     started_at, paused_at, total_paused_secs, updated_at)
                VALUES (1, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    exam_id           = excluded.exam_id,
                    state             = excluded.state,
                    language          = excluded.language,
                    exam_data_json    = excluded.exam_data_json,
                    started_at        = excluded.started_at,
                    paused_at         = excluded.paused_at,
                    total_paused_secs = excluded.total_paused_secs,
                    updated_at        = excluded.updated_at
            """, (
                exam_id, state, language, exam_data_json,
                fmt(started_at), fmt(paused_at), total_paused_secs, now_str
            ))
            conn.executemany("""
                INSERT OR IGNORE INTO grade_jobs (exam_id, student_no, work) VALUES (?, ?, ?)
            """, ((exam_id, student, json.dumps(work)) for student, work in submissions))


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
            "SELECT first_name, last_name, code_hash FROM roster WHERE exam_id = ? AND student_no = ?",
            (exam_id, student),
        ).fetchone()


# ── students ──────────────────────────────────────────────────────────────────

def save_student(ip: str, student_no: str, ad: str, soyad: str,
                 bolum, sinif,
                 current_q: int = 1, last_seen = None):
    """Öğrenciyi DB'ye ekler veya günceller."""
    joined = datetime.now(timezone.utc).isoformat()
    with _lock:
        conn = _get_conn()
        with conn:
            conn.execute("""
                INSERT INTO students
                    (student_no, ip, ad, soyad, bolum, sinif,
                     current_q, last_seen, joined_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(student_no) DO UPDATE SET
                    ip         = excluded.ip,
                    ad         = excluded.ad,
                    soyad      = excluded.soyad,
                    bolum      = excluded.bolum,
                    sinif      = excluded.sinif,
                    current_q  = excluded.current_q,
                    last_seen  = excluded.last_seen
            """, (student_no, ip, ad, soyad, bolum, sinif,
                  current_q, last_seen, joined))
        conn.close()


def update_student_question(student_no: str, question_no: int, last_seen: str):
    """Öğrencinin bulunduğu soruyu ve son görülme zamanını günceller."""
    with _lock:
        conn = _get_conn()
        with conn:
            conn.execute("""
                UPDATE students
                SET current_q = ?, last_seen = ?
                WHERE student_no = ?
            """, (question_no, last_seen, student_no))
        conn.close()


def update_student_last_seen(student_no: str, last_seen: str, new_ip = None):
    """Öğrencinin son görülme zamanını (ve opsiyonel IP'yi) günceller."""
    with _lock:
        conn = _get_conn()
        with conn:
            if new_ip:
                conn.execute("""
                    UPDATE students SET last_seen = ?, ip = ? WHERE student_no = ?
                """, (last_seen, new_ip, student_no))
            else:
                conn.execute("""
                    UPDATE students SET last_seen = ? WHERE student_no = ?
                """, (last_seen, student_no))
        conn.close()


def load_all_students() -> list[dict]:
    """DB'deki tüm öğrencileri döner."""
    with _lock:
        conn = _get_conn()
        rows = conn.execute("SELECT * FROM students").fetchall()
        conn.close()
    return [dict(r) for r in rows]


# ── code_snapshots ────────────────────────────────────────────────────────────

def save_snapshots(exam_id, student_no, answers, language, trigger, *, update_latest=True):
    with _lock, closing(_get_conn()) as conn:
        with conn:
            conn.execute("INSERT OR IGNORE INTO participants (exam_id, student_no) VALUES (?, ?)",
                         (exam_id, student_no))
            mirrored = _write_snapshots(conn, exam_id, student_no, answers, language, trigger, update_latest)
        for row in mirrored:
            append_history(exam_id, student_no, row)


def _write_snapshots(conn, exam_id, student_no, answers, language, trigger, update_latest):
    timestamp = datetime.now(timezone.utc).isoformat()
    mirrored = []
    for question_id, code in answers.items():
        if update_latest:
            cursor = conn.execute("""
                INSERT INTO code_snapshots (student_no, question_id, code, lang, saved_at, trigger)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(student_no, question_id) DO UPDATE SET
                    code = excluded.code, lang = excluded.lang,
                    saved_at = excluded.saved_at, trigger = excluded.trigger
                WHERE code_snapshots.code != excluded.code OR excluded.trigger != 'autosave'
            """, (student_no, question_id, code, language, timestamp, trigger))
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


def set_consent(exam_id, student_no, consent):
    with _lock, closing(_get_conn()) as conn, conn:
        conn.execute("""
            INSERT INTO participants VALUES (?, ?, ?)
            ON CONFLICT(exam_id, student_no) DO UPDATE SET consent = excluded.consent
        """, (exam_id, student_no, consent))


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


def save_submission(exam_id, student_no, work):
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
            drafts = conn.execute("SELECT question_id, code FROM code_snapshots WHERE student_no = ?",
                                  (student_no,)).fetchall()
            submission = {**work, "answers": {row["question_id"]: row["code"] for row in drafts}}
            conn.execute("INSERT INTO grade_jobs (exam_id, student_no, work) VALUES (?, ?, ?)",
                         (exam_id, student_no, json.dumps(submission)))
        for row in mirrored:
            append_history(exam_id, student_no, row)
    return True


def next_grade():
    import time
    with _lock, closing(_get_conn()) as conn:
        row = conn.execute("""
            SELECT exam_id, student_no, work FROM grade_jobs
            WHERE result IS NULL AND retry_after <= ? ORDER BY rowid LIMIT 1
        """, (time.time(),)).fetchone()
    if row is not None:
        return row["exam_id"], row["student_no"], json.loads(row["work"])
    return None


def grade_result(exam_id, student_no):
    with _lock, closing(_get_conn()) as conn:
        row = conn.execute("SELECT result FROM grade_jobs WHERE exam_id = ? AND student_no = ?",
                           (exam_id, student_no)).fetchone()
    if row is None:
        return None
    return json.loads(row["result"]) if row["result"] else {}


def finish_grade(exam_id, student_no, result):
    with _lock, closing(_get_conn()) as conn, conn:
        conn.execute("""
            UPDATE grade_jobs
            SET result = ?, work = CASE WHEN ? THEN work ELSE '{}' END
            WHERE exam_id = ? AND student_no = ?
        """, (json.dumps(result), result.get("grading") == "needs_review", exam_id, student_no))


def delay_grade(exam_id, student_no):
    import time
    with _lock, closing(_get_conn()) as conn, conn:
        conn.execute("UPDATE grade_jobs SET retry_after = ? WHERE exam_id = ? AND student_no = ?",
                     (time.time() + 15, exam_id, student_no))


def results_for(exam_id):
    with _lock, closing(_get_conn()) as conn:
        rows = conn.execute("SELECT student_no, result FROM grade_jobs WHERE exam_id = ? ORDER BY student_no",
                            (exam_id,)).fetchall()
    return {row["student_no"]: json.loads(row["result"]) if row["result"] else None for row in rows}


def load_student_codes(student_no: str) -> dict:
    """
    Bir öğrencinin tüm sorulardaki son kodlarını döner.
    Dönüş: { "q1": {"code": "...", "lang": "python", "saved_at": "..."}, ... }
    """
    with _lock:
        conn = _get_conn()
        rows = conn.execute("""
            SELECT question_id, code, lang, saved_at
            FROM code_snapshots
            WHERE student_no = ?
        """, (student_no,)).fetchall()
        conn.close()

    return {
        row["question_id"]: {
            "code":     row["code"],
            "lang":     row["lang"],
            "saved_at": row["saved_at"],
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
        student_count   = conn.execute("SELECT COUNT(*) FROM students").fetchone()[0]
        snapshot_count  = conn.execute("SELECT COUNT(*) FROM code_snapshots").fetchone()[0]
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
    Tüm tabloları temizler (sınav arşivlendikten sonra sıfırlama için).
    DB dosyasını silmez, sadece içini boşaltır.
    """
    with _lock:
        conn = _get_conn()
        with conn:
            conn.executescript("""
                DELETE FROM code_snapshots;
                DELETE FROM students;
                DELETE FROM roster WHERE exam_id = '';
                UPDATE exam_session SET
                    state = 'idle',
                    language = NULL,
                    exam_data_json = NULL,
                    started_at = NULL,
                    paused_at = NULL,
                    total_paused_secs = 0.0,
                    updated_at = ''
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
        conn.execute("DELETE FROM participants")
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
