"""Preview or purge a closed sitting and its local SQLite backup copies."""

import argparse
import json
import shutil
import sqlite3
import sys
from contextlib import closing
from datetime import date, datetime, timezone
from pathlib import Path

from . import timemachine as tm
from .grade_admin import adjustment_history, apply_adjustments
from .variants import valid_id

TABLES = (
    "code_snapshots", "process_log", "edit_events", "review_settings", "participants", "research_exports",
    "roster", "students", "student_locks", "exam_clock", "login_sessions", "admin_audit",
    "variant_assignments", "reference_outputs", "grade_jobs", "grade_overrides", "grade_revisions",
    "grading_actions", "exam_archive",
)


def _retained_results(exam_id):
    histories = adjustment_history(exam_id)
    retained = {}
    for student, result in tm.results_for(exam_id).items():
        if not result:
            continue
        grade = apply_adjustments(result, [item for item in histories if item["student_no"] == student])
        if "score" in grade:
            retained[student] = {key: grade[key] for key in (
                "student_id", "score", "max_points", "submitted_at", "graded_at",
            ) if key in grade}
            retained[student]["questions"] = [
                {key: question[key] for key in ("question_id", "score", "max_points") if key in question}
                for question in grade.get("questions", [])
            ]
    return retained


def _database(path, exam_id, kept, apply, receipt=None):
    with closing(sqlite3.connect(path, timeout=30)) as conn:
        tm.check_integrity(conn)
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_schema WHERE type='table'")}
        counts = {}
        if apply:
            conn.execute("PRAGMA secure_delete=ON")
        with conn:
            if apply:
                conn.execute("BEGIN IMMEDIATE")
            for table in TABLES:
                if table not in tables or "exam_id" not in tm._columns(conn, table) and table not in {
                    "grade_overrides", "grade_revisions",
                }:
                    continue
                where = "version IN (SELECT version FROM grading_actions WHERE exam_id=?)" if table in {
                    "grade_overrides", "grade_revisions",
                } else "exam_id=?"
                counts[table] = conn.execute(f"SELECT COUNT(*) FROM {table} WHERE {where}", (exam_id,)).fetchone()[0]
                if apply and counts[table]:
                    conn.execute(f"DELETE FROM {table} WHERE {where}", (exam_id,))
            if apply and "exam_session" in tables:
                conn.execute("""
                    UPDATE exam_session SET exam_id='exam_001', state='idle', language=NULL, exam_data_json=NULL,
                        started_at=NULL, paused_at=NULL, total_paused_secs=0.0, updated_at='', pending_close=0,
                        last_running_at=NULL WHERE exam_id=?
                """, (exam_id,))
            if apply and receipt is not None:
                conn.executemany("""
                    INSERT INTO grade_jobs (exam_id, student_no, work, result) VALUES (?, ?, '{}', ?)
                """, ((exam_id, student, json.dumps(grade)) for student, grade in kept.items()))
                conn.execute("INSERT INTO retention_receipts VALUES (?, ?, ?)",
                             (exam_id, datetime.now(timezone.utc).isoformat(), json.dumps(receipt)))
        if apply:
            conn.execute("VACUUM")
            busy, *_ = conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
            if busy:
                raise RuntimeError(f"SQLite yedeği kullanımda: {path}")
            tm.check_integrity(conn)
    return counts


def _six_months_after(day):
    from calendar import monthrange

    years, month = divmod(day.month + 5, 12)
    year, month = day.year + years, month + 1
    return date(year, month, min(day.day, monthrange(year, month)[1]))


def purge(exam_id, final_report, *, keep_grades=False, backup_dir=None, apply=False):
    if not valid_id(exam_id):
        raise ValueError("Geçersiz oturum kimliği.")
    if not Path(tm.DB_PATH).is_file():
        raise ValueError("Veritabanı bulunamadı.")
    with closing(tm._get_conn()) as conn:
        archived = conn.execute("SELECT closed_at FROM exam_archive WHERE exam_id=?", (exam_id,)).fetchone()
        existing = conn.execute("SELECT counts FROM retention_receipts WHERE exam_id=?", (exam_id,)).fetchone()
        if existing:
            return json.loads(existing["counts"])
        if not archived or not archived["closed_at"]:
            raise ValueError("Kapatılmış, arşivlenmiş bir oturum seçin.")
        if final_report < datetime.fromisoformat(archived["closed_at"]).date():
            raise ValueError("Son rapor tarihi sınav kapanışından önce olamaz.")
        if conn.execute("SELECT 1 FROM grade_jobs WHERE exam_id=? AND result IS NULL", (exam_id,)).fetchone():
            raise ValueError("Oturumda bekleyen değerlendirmeler var.")
    cutoff = _six_months_after(final_report)
    eligible = datetime.now(timezone.utc).date() >= cutoff
    if apply and not eligible:
        raise ValueError(f"Bu oturum {cutoff.isoformat()} tarihinde silinebilir.")
    root = Path(tm.DB_PATH).resolve().parent
    scope = {}
    for name in ("history", "test_cases", "submissions"):
        candidate = root / name / exam_id
        if candidate.exists():
            if not candidate.is_dir() or candidate.is_symlink() or candidate.resolve() != candidate:
                raise ValueError(f"Oturum dizini doğrulanamadı: {candidate}")
            scope[name] = candidate
    backups = [] if backup_dir is None else sorted(Path(backup_dir).glob("timemachine-*.db"))
    if backup_dir is not None and not Path(backup_dir).is_dir():
        raise ValueError("Yedek dizini bulunamadı.")
    backups = [path for path in backups if path.resolve() != Path(tm.DB_PATH).resolve()]
    if any(path.is_symlink() or path.resolve().parent != Path(backup_dir).resolve() for path in backups):
        raise ValueError("Yedek dosyalarının konumu doğrulanamadı.")
    kept = _retained_results(exam_id) if keep_grades else {}
    receipt = {
        "exam_id": exam_id, "eligible": eligible, "eligible_on": cutoff.isoformat(), "applied": apply,
        "records": _database(tm.DB_PATH, exam_id, kept, False),
        "files": {name: sum(path.is_file() for path in directory.rglob("*")) for name, directory in scope.items()},
        "backups": {path.name: _database(path, exam_id, {}, False) for path in backups},
        "retained_grades": len(kept),
    }
    if apply:
        for path in backups:
            if any(receipt["backups"][path.name].values()):
                _database(path, exam_id, {}, True)
        for directory in scope.values():
            shutil.rmtree(directory)
        _database(tm.DB_PATH, exam_id, kept, True, receipt)
    return receipt


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--exam-id", required=True)
    parser.add_argument("--final-report", type=date.fromisoformat, required=True)
    parser.add_argument("--backup-dir", type=Path)
    parser.add_argument("--keep-grades", action="store_true")
    parser.add_argument("--apply", action="store_true")
    options = parser.parse_args()
    try:
        print(json.dumps(purge(options.exam_id, options.final_report, keep_grades=options.keep_grades,
                               backup_dir=options.backup_dir, apply=options.apply), ensure_ascii=False, indent=2))
    except (ValueError, OSError, RuntimeError, sqlite3.Error) as exc:
        print(str(exc), file=sys.stderr)
        raise SystemExit(1) from exc


if __name__ == "__main__":
    main()
