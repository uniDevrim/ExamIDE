"""Versioned corrections and effective grades for instructor use."""

import json
import secrets
from contextlib import closing
from datetime import datetime, timezone

from . import timemachine as tm
from .variants import validate_question


def change_grade(exam_id, request_id, actor, reason, activity, payload):
    encoded = json.dumps(payload, sort_keys=True, allow_nan=False)
    with tm._lock, closing(tm._get_conn()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        previous = conn.execute("""
            SELECT version, activity, reason, payload FROM grading_actions WHERE exam_id=? AND request_id=?
        """, (exam_id, request_id)).fetchone()
        if previous:
            if (previous["activity"], previous["reason"], previous["payload"]) != (activity, reason, encoded):
                raise ValueError("İstek kimliği başka bir değişiklikte kullanıldı.")
            return previous["version"]
        version = conn.execute("""
            INSERT INTO grading_actions (exam_id, request_id, activity, actor, reason, timestamp, payload)
            VALUES (?, ?, ?, ?, ?, ?, ?)
        """, (exam_id, request_id, activity, actor, reason, datetime.now(timezone.utc).isoformat(), encoded)).lastrowid
        rows = conn.execute("SELECT * FROM grade_jobs WHERE exam_id=? ORDER BY student_no", (exam_id,)).fetchall()
        if activity == "override":
            _override(conn, version, rows, payload)
        else:
            _regrade(conn, version, rows, payload)
        return version


def _override(conn, version, rows, payload):
    for row in rows:
        if row["student_no"] != payload["student_no"] or row["result"] is None:
            continue
        result = json.loads(row["result"])
        for question in result.get("questions", []):
            if question["question_id"] == payload["question_id"] and "max_points" in question:
                if not 0 <= payload["score"] <= question["max_points"]:
                    raise ValueError("Puan, sorunun puan aralığında olmalıdır.")
                conn.execute("INSERT INTO grade_overrides VALUES (?, ?, ?, ?)", (
                    version, row["student_no"], payload["question_id"], payload["score"],
                ))
                return
    raise ValueError("Puanı değiştirilebilecek bir soru sonucu bulunamadı.")


def _regrade(conn, version, rows, payload):
    selected = set(payload.get("students", []))
    key, case_index = payload["question_id"], payload["case_index"]
    updated = set()
    for row in rows:
        student = row["student_no"]
        if selected and student not in selected:
            continue
        work = json.loads(row["work"])
        question = work.get("questions", {}).get(key)
        if question is None:
            continue
        for index, case in enumerate(question.get("test-cases", [])):
            if case.get("_case_index", index) != case_index:
                continue
            if row["result"] is None:
                raise ValueError("Seçilen teslimin önceki değerlendirmesi henüz tamamlanmadı.")
            case.update(payload["correction"])
            if "expected" in payload["correction"]:
                case.pop("output", None)
            validate_question(key, question, work["language"])
            conn.execute("INSERT INTO grade_revisions VALUES (?, ?, ?, ?)",
                         (version, student, row["work"], row["result"]))
            work["grading_version"] = version
            conn.execute("""
                UPDATE grade_jobs SET work=?, result=NULL, retry_after=0, claimed_at=NULL, claim_token=NULL
                WHERE exam_id=? AND student_no=?
            """, (json.dumps(work, allow_nan=False), row["exam_id"], student))
            updated.add(student)
            break
    if not updated or (selected and selected != updated):
        raise ValueError("Seçilen teslimlerin tümünde düzeltilecek test bulunamadı.")


def adjustment_history(exam_id, student=None):
    with tm._lock, closing(tm._get_conn()) as conn:
        rows = conn.execute("""
            SELECT a.version, a.activity, a.actor, a.reason, a.timestamp, r.student_no,
                   NULL AS question_id, NULL AS score
            FROM grading_actions a JOIN grade_revisions r USING (version) WHERE a.exam_id=?
            UNION ALL
            SELECT a.version, a.activity, a.actor, a.reason, a.timestamp, o.student_no,
                   o.question_id, o.score
            FROM grading_actions a JOIN grade_overrides o USING (version) WHERE a.exam_id=?
            ORDER BY version
        """, (exam_id, exam_id)).fetchall()
    return [dict(row) for row in rows if student is None or row["student_no"] == student]


def historical_grade(exam_id, student, version):
    with tm._lock, closing(tm._get_conn()) as conn:
        row = conn.execute("""
            SELECT r.result FROM grade_revisions r JOIN grading_actions a USING (version)
            WHERE a.exam_id=? AND r.student_no=? AND r.version=?
        """, (exam_id, student, version)).fetchone()
    return json.loads(row["result"]) if row else None


def reopen_submission(exam_id, student, actor, reason):
    with tm._lock, closing(tm._get_conn()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT work, result FROM grade_jobs WHERE exam_id=? AND student_no=?",
                           (exam_id, student)).fetchone()
        if row is None:
            return False
        version = conn.execute("""
            INSERT INTO grading_actions (exam_id, request_id, activity, actor, reason, timestamp, payload)
            VALUES (?, ?, 'reopen', ?, ?, ?, '{}')
        """, (exam_id, secrets.token_hex(16), actor, reason, datetime.now(timezone.utc).isoformat())).lastrowid
        conn.execute("INSERT INTO grade_revisions VALUES (?, ?, ?, ?)",
                     (version, student, row["work"], row["result"] or "{}"))
        conn.execute("DELETE FROM grade_jobs WHERE exam_id=? AND student_no=?", (exam_id, student))
        return True


def apply_adjustments(result, history):
    if not history:
        return result
    result = {**result, "adjustments": history}
    overrides = {row["question_id"]: row["score"] for row in history if row["activity"] == "override"}
    questions = result.get("questions", [])
    if not overrides or not questions or any("score" not in q for q in questions):
        return result
    questions = [{**q, "score": overrides.get(q["question_id"], q["score"])} for q in questions]
    result["questions"] = questions
    if all(q["score"] is not None for q in questions):
        result["score"] = round(sum(q["score"] for q in questions), 4)
        result.pop("grading", None)
        result.pop("grading_error", None)
    return result
