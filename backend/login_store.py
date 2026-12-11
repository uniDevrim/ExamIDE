"""SQLite-backed login sessions, administrator backoff, and action audit."""

import math
import time
from contextlib import closing
from datetime import datetime, timezone

from .timemachine import _get_conn


def open_login(token_hash, exam_id, actor, lifetime, *, ip_changed=False):
    now = time.time()
    with closing(_get_conn()) as conn, conn:
        conn.execute("DELETE FROM login_sessions WHERE expires_at <= ?", (now,))
        if exam_id:
            replaced = conn.execute("DELETE FROM login_sessions WHERE exam_id = ? AND actor = ?",
                                    (exam_id, actor)).rowcount
            timestamp = datetime.now(timezone.utc).isoformat()
            events = [kind for kind, present in (("concurrent_login", replaced), ("ip_change", ip_changed)) if present]
            conn.executemany("""
                INSERT INTO process_log (exam_id, student_no, timestamp, kind) VALUES (?, ?, ?, ?)
            """, ((exam_id, actor, timestamp, kind) for kind in events))
        conn.execute("INSERT INTO login_sessions VALUES (?, ?, ?, ?)", (token_hash, exam_id, actor, now + lifetime))


def login_valid(token_hash, exam_id, actor):
    with closing(_get_conn()) as conn:
        return conn.execute("""
            SELECT 1 FROM login_sessions WHERE token_hash = ? AND exam_id = ? AND actor = ? AND expires_at > ?
        """, (token_hash, exam_id, actor, time.time())).fetchone() is not None


def revoke_login(token_hash):
    with closing(_get_conn()) as conn, conn:
        return conn.execute("DELETE FROM login_sessions WHERE token_hash = ?", (token_hash,)).rowcount == 1


def revoke_student_login(exam_id, student):
    with closing(_get_conn()) as conn, conn:
        return conn.execute("DELETE FROM login_sessions WHERE exam_id = ? AND actor = ?",
                            (exam_id, student)).rowcount == 1


def admin_logins():
    with closing(_get_conn()) as conn:
        return [dict(row) for row in conn.execute("""
            SELECT token_hash AS id, expires_at FROM login_sessions
            WHERE exam_id = '' AND expires_at > ? ORDER BY expires_at DESC
        """, (time.time(),))]


def admin_login_retry(ip):
    with closing(_get_conn()) as conn:
        row = conn.execute("SELECT retry_at FROM admin_login_failures WHERE ip = ?", (ip,)).fetchone()
    return max(0, math.ceil(row["retry_at"] - time.time())) if row else 0


def admin_login_attempt(ip, *, success):
    now = time.time()
    with closing(_get_conn()) as conn, conn:
        conn.execute("DELETE FROM admin_login_failures WHERE updated_at <= ?", (now - 300,))
        if success:
            conn.execute("DELETE FROM admin_login_failures WHERE ip = ?", (ip,))
            return
        row = conn.execute("SELECT failures FROM admin_login_failures WHERE ip = ?", (ip,)).fetchone()
        failures = min(10, row["failures"] + 1) if row else 1
        wait = min(60, 2 ** (failures - 4)) if failures >= 5 else 0
        conn.execute("""
            INSERT INTO admin_login_failures VALUES (?, ?, ?, ?)
            ON CONFLICT(ip) DO UPDATE SET failures = excluded.failures,
                updated_at = excluded.updated_at, retry_at = excluded.retry_at
        """, (ip, failures, now, now + wait))


def audit_action(exam_id, action, actor, target=None):
    with closing(_get_conn()) as conn, conn:
        conn.execute("""
            INSERT INTO admin_audit (exam_id, timestamp, action, actor, target) VALUES (?, ?, ?, ?, ?)
        """, (exam_id, datetime.now(timezone.utc).isoformat(), action, actor, target))


def audit_history(exam_id):
    with closing(_get_conn()) as conn:
        return [dict(row) for row in conn.execute("""
            SELECT timestamp, action, actor, target FROM admin_audit
            WHERE exam_id = ? ORDER BY id DESC LIMIT 200
        """, (exam_id,))]
