"""Merge newer JSONL drafts into an offline copy of the active SQLite database."""

import argparse
import json
import sqlite3
from contextlib import closing
from datetime import datetime
from pathlib import Path

from .routes.auth_routes import valid_student_no
from .timemachine import _columns, migrate_exam_scope
from .variants import assigned_keys, valid_id


def instant(value):
    timestamp = datetime.fromisoformat(value)
    if timestamp.tzinfo is None:
        raise ValueError("Timestamp needs a timezone")
    return timestamp


def newest_drafts(file, questions, language):
    newest = {}
    skipped = 0
    with file.open("rb") as stream:
        for line in stream:
            try:
                row = json.loads(line)
                kind = row.get("kind", "autosave")
                applies = row.get("applies_to_draft", kind in {"autosave", "submit"})
                if applies is not True:
                    continue
                question = row["question_id"]
                code = row["code"]
                timestamp = instant(row["timestamp"])
                if (question not in questions or not isinstance(code, str)
                        or len(code.encode()) > 64 * 1024 or row.get("language", language) != language):
                    raise ValueError("Invalid draft")
                if question not in newest or timestamp >= newest[question][0]:
                    newest[question] = (timestamp, code)
            except (AttributeError, KeyError, TypeError, ValueError):
                skipped += 1
    return newest, skipped


def recover(database, history, exam_id, apply=False):
    if not valid_id(exam_id):
        raise ValueError("Invalid exam ID")
    directory = history / exam_id
    if not directory.is_dir():
        raise ValueError("No JSONL directory for the selected exam")
    uri = database.resolve().as_uri() + ("?mode=rw" if apply else "?mode=ro")
    restored = ignored = malformed = 0
    with closing(sqlite3.connect(uri, uri=True)) as conn, conn:
        if apply:
            conn.execute("BEGIN IMMEDIATE")
            migrate_exam_scope(conn)
        current = conn.execute("""
            SELECT state, language, exam_data_json, started_at FROM exam_session WHERE id = 1 AND exam_id = ?
        """, (exam_id,)).fetchone()
        if current is None or current[0] not in {"running", "paused"}:
            raise ValueError("The backup must contain this exam in running or paused state")
        _, language, definition, started_at = current
        definition = json.loads(definition)
        started = instant(started_at)
        scoped = "exam_id" in _columns(conn, "students")
        scope = " AND exam_id = ?" if scoped else ""
        exam_parameter = (exam_id,) if scoped else ()
        for file in sorted(directory.glob("*.jsonl")):
            student = file.stem
            if not valid_student_no(student) or file.is_symlink():
                ignored += 1
                continue
            known = conn.execute(f"""
                SELECT EXISTS(SELECT 1 FROM students WHERE student_no = ?{scope})
                    OR EXISTS(SELECT 1 FROM roster WHERE student_no = ? AND exam_id = ?)
            """, (student, *exam_parameter, student, exam_id)).fetchone()[0]
            finalized = conn.execute("SELECT 1 FROM grade_jobs WHERE exam_id = ? AND student_no = ?",
                                     (exam_id, student)).fetchone()
            if not known or finalized:
                ignored += 1
                continue
            assignment = None
            if _columns(conn, "variant_assignments"):
                assignment = conn.execute("SELECT questions FROM variant_assignments WHERE exam_id=? AND student_no=?",
                                          (exam_id, student)).fetchone()
            keys = json.loads(assignment[0]) if assignment else assigned_keys(
                definition, student, definition.get("_variant_seed", exam_id),
            )
            drafts, skipped = newest_drafts(file, {"q" + key for key in keys}, language)
            malformed += skipped
            for question, (timestamp, code) in drafts.items():
                existing = conn.execute(
                    f"SELECT saved_at FROM code_snapshots WHERE student_no = ? AND question_id = ?{scope}",
                    (student, question, *exam_parameter),
                ).fetchone()
                if timestamp < started or (existing and timestamp <= instant(existing[0])):
                    continue
                restored += 1
                if apply:
                    saved_at = timestamp.isoformat()
                    conn.execute("""
                        INSERT INTO code_snapshots (exam_id, student_no, question_id, code, lang, saved_at, trigger, edited_at)
                        VALUES (?, ?, ?, ?, ?, ?, 'recovery', ?)
                        ON CONFLICT(exam_id, student_no, question_id) DO UPDATE SET
                            code = excluded.code, lang = excluded.lang, saved_at = excluded.saved_at,
                            trigger = excluded.trigger, edited_at = excluded.edited_at
                    """, (exam_id, student, question, code, language, saved_at, timestamp.timestamp()))
                    conn.execute("INSERT OR IGNORE INTO participants (exam_id, student_no) VALUES (?, ?)",
                                 (exam_id, student))
                    conn.execute("""
                        INSERT INTO process_log (exam_id, student_no, question_id, timestamp, kind, code, language)
                        VALUES (?, ?, ?, ?, 'recovery', ?, ?)
                    """, (exam_id, student, question, saved_at, code, language))
    return {"exam_id": exam_id, "drafts": restored, "ignored_files": ignored,
            "malformed_records": malformed, "applied": apply}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", type=Path, required=True)
    parser.add_argument("--history", type=Path, required=True)
    parser.add_argument("--exam-id", required=True)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    try:
        print(json.dumps(recover(args.database, args.history, args.exam_id, args.apply)))
    except (OSError, ValueError, sqlite3.Error) as error:
        parser.exit(1, f"Recovery failed: {error}\n")


if __name__ == "__main__":
    main()
