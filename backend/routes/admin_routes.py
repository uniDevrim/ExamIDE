import csv
import io
import json
import os
import re
import secrets
from datetime import datetime, timezone
from pathlib import Path

from flask import Blueprint, Response, g, jsonify, redirect, render_template, request, send_file, session, url_for

from .. import timemachine as tm
from .. import login_store
from ..execution_pool import pool_manager as exam
from ..grade_admin import adjustment_history, apply_adjustments, change_grade, historical_grade, reopen_submission
from ..grade_export import workbook
from ..process_review import exam_thresholds, progsnap_export, review_flags, review_summary
from ..sandbox import SandboxUnavailable
from ..similarity import compare_lines, matching_pairs, submitted_answers
from ..variants import valid_id, validate_exam
from .auth_routes import code_hash, session_hash, valid_student_no

template_dir = str(Path(__file__).resolve().parents[2] / "frontend_admin")
admin_bp = Blueprint("admin_bp", __name__, template_folder=template_dir,
                     static_folder=template_dir, static_url_path="/static_admin")
AUDITED_ACTIONS = {
    "start_exam": "start", "transition": None, "timemachine_reset": "reset",
    "export_progsnap2": "export_research", "export_grades": "export_grades",
    "revoke_student_session": "revoke_student_session", "revoke_admin_session": "revoke_admin_session",
    "extend_exam_time": "extend_time",
    "review_thresholds": "review_thresholds",
    "student_action": None,
}


@admin_bp.before_request
def check_admin():
    if not session.get("is_admin"):
        if request.endpoint == "admin_bp.admin_dashboard":
            return redirect(url_for("auth.admin_login"))
        return jsonify(error="Unauthorized"), 403
    if request.method in {"POST", "PUT", "DELETE", "PATCH"}:
        expected = session.get("csrf_token", "")
        received = request.headers.get("X-CSRF-Token", "")
        cookie = request.cookies.get("csrf_token", "")
        if (not expected or not secrets.compare_digest(expected.encode(), received.encode())
                or not secrets.compare_digest(expected.encode(), cookie.encode())):
            return jsonify(error="CSRF verification failed"), 403
    g.audit_exam = (request.view_args or {}).get("exam_id", exam.exam_id)


@admin_bp.after_request
def set_csrf_cookie(response):
    if session.get("is_admin") and "csrf_token" in session:
        response.set_cookie("csrf_token", session["csrf_token"], samesite="Lax",
                            secure=request.is_secure)
    return response


@admin_bp.after_request
def audit_action(response):
    endpoint = (request.endpoint or "").removeprefix("admin_bp.")
    if (endpoint in AUDITED_ACTIONS and getattr(g, "audit_exam", None) is not None
            and request.method != "HEAD" and 200 <= response.status_code < 300):
        action = AUDITED_ACTIONS[endpoint] or request.path.rsplit("/", 1)[-1].removesuffix("_exam")
        exam_id = response.json["exam_id"] if endpoint == "start_exam" else g.audit_exam
        login_store.audit_action(exam_id, action, session_hash()[:12], getattr(g, "audit_target", None))
    return response


@admin_bp.get("/dashboard")
def admin_dashboard():
    return render_template("admin.html")


@admin_bp.get("/metrics")
def metrics():
    try:
        execution = exam.sandbox.metrics()
    except SandboxUnavailable:
        return jsonify(error="Grader metrics unavailable"), 503
    return jsonify(execution=execution, grading=tm.grading_backlog(),
                   previews=exam.preview_queue.metrics(), database=tm.write_metrics())


@admin_bp.get("/exam/<exam_id>/audit")
def exam_audit(exam_id):
    if not valid_id(exam_id):
        return jsonify(error="Invalid exam identifier"), 400
    return jsonify(login_store.audit_history(exam_id))


@admin_bp.get("/sessions")
def sessions():
    current = session_hash()
    return jsonify([{**item, "current": item["id"] == current} for item in login_store.admin_logins()])


@admin_bp.delete("/sessions/<identifier>")
def revoke_admin_session(identifier):
    if not re.fullmatch(r"[0-9a-f]{64}", identifier):
        return jsonify(error="Invalid session identifier"), 400
    if not login_store.revoke_login(identifier):
        return jsonify(error="Session not found"), 404
    g.audit_target = identifier[:12]
    return "", 204


@admin_bp.delete("/student/<student_no>/session")
def revoke_student_session(student_no):
    if not valid_student_no(student_no):
        return jsonify(error="Invalid student identifier"), 400
    with exam.lock:
        if not login_store.revoke_student_login(exam.exam_id, student_no):
            return jsonify(error="Session not found"), 404
    g.audit_target = student_no
    return "", 204


@admin_bp.get("/students")
def students():
    with exam.lock:
        if exam.exam_state == "idle":
            return jsonify({})
        rows = tm.student_progress(exam.exam_id)
    now = datetime.now(timezone.utc)
    return jsonify({row["student_no"]: {
        "student_id": row["student_no"], "full_name": f'{row["first_name"]} {row["last_name"]}',
        "ip": row["ip"], "current_question": row["current_q"], "last_seen": row["last_seen"],
        "online": bool(row["last_seen"] and (now - datetime.fromisoformat(row["last_seen"])).total_seconds() < 15),
        "last_save_age": int((now - datetime.fromisoformat(row["last_save"])).total_seconds()) if row["last_save"] else None,
        "submitted": bool(row["submitted"]), "locked": bool(row["locked"]),
        "runs": row["runs"], "tests": row["tests"], "session_flags": row["session_flags"],
    } for row in rows})


@admin_bp.post("/exam/<exam_id>/student/<student_no>/<action>")
def student_action(exam_id, student_no, action):
    if not valid_student_no(student_no) or action not in {"force_submit", "reopen", "lock", "unlock", "reset_code"}:
        return jsonify(error="Öğrenci işlemi geçersiz."), 400
    with exam.lock:
        exam.refresh_state()
        if exam_id != exam.exam_id or exam.exam_state not in {"running", "paused"}:
            return jsonify(error="Etkin sınav değişti veya kapandı."), 409
        if not tm.roster_student(exam_id, student_no):
            return jsonify(error="Öğrenci listede bulunamadı."), 404
        if action == "reopen":
            if exam.student_state(student_no) == "ended":
                return jsonify(error="Öğrencinin sınav süresi doldu."), 409
            data = request.get_json(silent=True) or {}
            reason = data.get("reason") if isinstance(data, dict) else None
            if not isinstance(reason, str) or not 1 <= len(reason.strip()) <= 500:
                return jsonify(error="Teslimi açmak için gerekçe gerekli."), 400
            if not reopen_submission(exam_id, student_no, session_hash()[:12], reason.strip()):
                return jsonify(error="Açılacak teslim bulunamadı."), 409
        elif action == "force_submit":
            answers = {key: value["code"] for key, value in exam.student_codes(student_no).items()}
            exam.queue_submission(student_no, answers)
        else:
            code = secrets.token_hex(16) if action == "reset_code" else None
            tm.change_student_access(exam_id, student_no, action, code_hash(code) if code else None)
            if code:
                g.audit_target = student_no
                return jsonify(access_code=code)
        g.audit_target = student_no
        return "", 204


@admin_bp.post("/start_exam")
def start_exam():
    payload = request.get_json()
    if not isinstance(payload, dict) or not isinstance(payload.get("exam_data"), dict):
        return jsonify(error="An exam JSON file is required"), 400
    data = payload["exam_data"]
    if data.get("exam_id") in (None, ""):
        data["exam_id"] = "exam_" + secrets.token_hex(8)
    language = str(payload.get("language", data.get("language", ""))).lower().strip()
    try:
        exam_id = data.get("exam_id", "exam_001")
        questions = data.get("questions")
        if valid_id(exam_id) and isinstance(questions, dict):
            root = Path(tm.DB_PATH).parent / "test_cases" / exam_id
            for key, question in questions.items():
                file = root / f"q{key}.json"
                if valid_id(key) and isinstance(question, dict) and not question.get("test-cases") and file.is_file():
                    question["test-cases"] = json.loads(file.read_text(encoding="utf-8"))["tests"]
        exam.start_exam(data, language)
    except (ValueError, OverflowError, KeyError, TypeError) as exc:
        return jsonify(error=str(exc)), 400
    except SandboxUnavailable:
        return jsonify(error="Referans çözüm için çalıştırma hizmetine ulaşılamıyor."), 503
    return jsonify(status="Exam started", mode=language, exam_id=exam.exam_id)


@admin_bp.post("/reference_check")
def reference_check():
    payload = request.get_json()
    if not isinstance(payload, dict) or not isinstance(payload.get("exam_data"), dict):
        return jsonify(error="Sınav JSON dosyası gerekli."), 400
    data = payload["exam_data"].copy()
    data["exam_id"] = data.get("exam_id") or "exam_001"
    language = str(data.get("language", "")).lower().strip()
    key = payload.get("question_id")
    try:
        validate_exam(data, language)
        if not valid_id(key) or "reference_solution" not in data["questions"].get(key, {}):
            return jsonify(error="Referans çözüm içeren bir soru seçin."), 400
        exam.check_references(data, language, only=key)
    except (ValueError, OverflowError, KeyError, TypeError) as exc:
        return jsonify(error=str(exc)), 400
    except SandboxUnavailable:
        return jsonify(error="Referans çözüm için çalıştırma hizmetine ulaşılamıyor."), 503
    return "", 204


@admin_bp.post("/roster")
def import_roster():
    upload = request.files.get("roster")
    if upload is None:
        return jsonify(error="Select a roster CSV"), 400
    try:
        source = io.StringIO(upload.read().decode("utf-8-sig"), newline="")
        reader = csv.reader(source, strict=True)
        if next(reader, None) != ["student_no", "first_name", "last_name"]:
            raise ValueError("Use the columns student_no,first_name,last_name")
        roster = {}
        for row in reader:
            if len(row) != 3:
                raise ValueError("Each roster row needs three columns")
            student, first, last = (field.strip() for field in row)
            if (not valid_student_no(student) or not 1 <= len(first) <= 50
                    or not 1 <= len(last) <= 50 or student in roster
                    or not first.isprintable() or not last.isprintable()):
                raise ValueError("Invalid or duplicate roster entry")
            roster[student] = first, last
        if not 1 <= len(roster) <= 1000:
            raise ValueError("Import between 1 and 1000 students")
    except (ValueError, csv.Error) as error:
        return jsonify(error=str(error)), 400
    codes = {student: secrets.token_hex(16) for student in roster}
    with exam.lock:
        if exam.exam_state in {"running", "paused"}:
            return jsonify(error="Close the active exam before importing the next roster"), 409
        tm.stage_roster((student, first, last, code_hash(codes[student]))
                        for student, (first, last) in roster.items())
    output = io.StringIO(newline="")
    writer = csv.writer(output)
    writer.writerow(("student_no", "access_code"))
    writer.writerows(codes.items())
    return Response(output.getvalue(), mimetype="text/csv",
                    headers={"Content-Disposition": 'attachment; filename="access-codes.csv"'})


@admin_bp.post("/pause_exam")
@admin_bp.post("/resume_exam")
@admin_bp.post("/end_exam")
def transition():
    state = {"pause_exam": "paused", "resume_exam": "running", "end_exam": "ended"}[
        request.path.rsplit("/", 1)[-1]
    ]
    try:
        with exam.lock:
            exam.refresh_state()
            exam.set_exam_state(state)
    except ValueError as exc:
        return jsonify(error=str(exc)), 409
    return jsonify(status=state)


@admin_bp.post("/exam/<exam_id>/extend_time")
def extend_exam_time(exam_id):
    data = request.get_json(silent=True)
    if not valid_id(exam_id) or not isinstance(data, dict):
        return jsonify(error="Geçersiz süre uzatma isteği."), 400
    student, minutes = data.get("student_no"), data.get("minutes")
    if (type(minutes) is not int or not 1 <= minutes <= 240
            or (student is not None and (not isinstance(student, str) or not valid_student_no(student)))):
        return jsonify(error="1–240 dakika arasında tam sayı ve geçerli bir öğrenci numarası girin."), 400
    try:
        extra = exam.extend_time(exam_id, student, minutes * 60)
    except LookupError as exc:
        return jsonify(error=str(exc)), 404
    except ValueError as exc:
        return jsonify(error=str(exc)), 409
    g.audit_target = student or "all"
    return jsonify(extra_seconds=extra, added_seconds=minutes * 60, student_no=student)


@admin_bp.get("/exam/status")
def admin_exam_status():
    return jsonify({
        **exam.get_exam_status(),
        "execution_strategy": exam.sandbox.strategy,
        "sqlite_sync": os.getenv("EXAMIDE_SQLITE_SYNC", "FULL").upper(),
    })


@admin_bp.get("/playback/<exam_id>/<student_no>")
@admin_bp.get("/playback/<exam_id>/<student_no>/<question_id>")
def playback(exam_id, student_no, question_id=None):
    if not valid_id(exam_id) or not valid_id(student_no):
        return jsonify(error="Invalid playback identifiers"), 400
    records = tm.process_history(exam_id, student_no)
    assignment = tm.variant_assignment(exam_id, student_no)
    allowed = None if assignment is None else {"q" + key for key in assignment}
    grouped = {}
    for record in records:
        if record.get("code") is not None and (allowed is None or record["question_id"] in allowed):
            grouped.setdefault(record["question_id"], []).append({
                "timestamp": record["timestamp"], "code": record["code"],
            })
    if question_id is not None:
        return jsonify(frames=grouped.get(question_id, []))
    thresholds = exam_thresholds(exam_id)
    return jsonify(questions=grouped, thresholds=thresholds,
                   flags=review_flags(records, tm.edit_history(exam_id, student_no), thresholds))


@admin_bp.get("/exam/<exam_id>/review")
def exam_review(exam_id):
    if not valid_id(exam_id):
        return jsonify(error="Geçersiz sınav kimliği."), 400
    thresholds = exam_thresholds(exam_id)
    return jsonify(thresholds=thresholds, students=review_summary(exam_id, thresholds))


@admin_bp.post("/exam/<exam_id>/review/thresholds")
def review_thresholds(exam_id):
    data = request.get_json(silent=True)
    if not valid_id(exam_id) or not isinstance(data, dict):
        return jsonify(error="Geçersiz inceleme ayarı."), 400
    block_size, rate = data.get("block_size"), data.get("chars_per_minute")
    if (type(block_size) is not int or not 20 <= block_size <= 5000
            or type(rate) is not int or not 60 <= rate <= 20000):
        return jsonify(error="Ekleme için 20–5000, dakikadaki karakter sayısı için 60–20000 girin."), 400
    if not tm.update_review_settings(exam_id, block_size, rate):
        return jsonify(error="Sınav bulunamadı."), 404
    g.audit_target = f"{block_size}/{rate}"
    return jsonify(block_size=block_size, chars_per_minute=rate)


@admin_bp.get("/exam/<exam_id>/similarity")
def exam_similarity(exam_id):
    question = request.args.get("question")
    if not valid_id(exam_id) or (question is not None and not valid_id(question)):
        return jsonify(error="Geçersiz sınav veya soru kimliği."), 400
    with exam.lock:
        exam.refresh_state()
        if exam_id == exam.exam_id and (exam.exam_state != "ended" or exam.pending_close):
            return jsonify(error="Benzerlik incelemesi son kayıtlar alındıktan sonra açılır."), 409
    questions = submitted_answers(tm.grading_report(exam_id))
    if question is None:
        return jsonify(questions=sorted(questions))
    if question not in questions:
        return jsonify(error="Bu soru için teslim edilmiş kod bulunamadı."), 404
    left, right = request.args.get("left"), request.args.get("right")
    answers = questions[question]
    if left is None and right is None:
        return jsonify(pairs=matching_pairs(answers))
    offset = request.args.get("offset", "0")
    if (left == right or left not in answers or right not in answers or len(offset) > 6
            or not offset.isascii() or not offset.isdecimal()):
        return jsonify(error="Geçersiz benzerlik karşılaştırması."), 400
    if answers[left][0] != answers[right][0]:
        return jsonify(error="Bu cevaplar farklı dillerde yazılmış."), 400
    return jsonify(compare_lines(answers[left][1], answers[right][1], int(offset)))


@admin_bp.post("/exam/<exam_id>/tests")
def upload_tests(exam_id):
    data = request.get_json()
    if not isinstance(data, dict):
        return jsonify(error="Invalid test definition"), 400
    question_id, tests = data.get("question_id"), data.get("tests")
    if not valid_id(exam_id) or not valid_id(question_id) or not isinstance(tests, list) or not tests:
        return jsonify(error="Invalid test definition"), 400
    if any(not isinstance(case, dict) or "input" not in case or not ({"output", "expected"} & case.keys())
           for case in tests):
        return jsonify(error="Each test needs input and an expected result"), 400
    with exam.lock:
        if exam_id == exam.exam_id and exam.exam_state != "idle":
            return jsonify(error="Test cases are locked after the exam starts"), 409
        root = Path(tm.DB_PATH).parent / "test_cases" / exam_id
        root.mkdir(parents=True, exist_ok=True)
        filename = root / f"{question_id}.json"
        temp = filename.with_suffix(".tmp")
        temp.write_text(json.dumps({"tests": tests}), encoding="utf-8")
        temp.replace(filename)
    return jsonify(status="saved", exam_id=exam_id, question_id=question_id, test_count=len(tests))


@admin_bp.get("/exam/<exam_id>/results")
def get_results(exam_id):
    if not valid_id(exam_id):
        return jsonify(error="Invalid exam identifier"), 400
    import_legacy_results(exam_id)
    results = {student: result or {"student_id": student, "grading": "pending"}
               for student, result in tm.results_for(exam_id).items()}
    history = adjustment_history(exam_id)
    return jsonify([apply_adjustments(result, [row for row in history if row["student_no"] == student])
                    for student, result in results.items()])


def import_legacy_results(exam_id):
    root = Path(tm.DB_PATH).parent / "submissions" / exam_id
    results = {}
    for file in root.glob("*.json"):
        if valid_id(file.stem):
            try:
                result = json.loads(file.read_text(encoding="utf-8"))
                if isinstance(result, dict):
                    results[file.stem] = {**result, "student_id": file.stem}
            except (ValueError, OSError):
                continue
    tm.migrate_legacy_results(exam_id, results)


@admin_bp.get("/exams")
def list_exams():
    for directory in (Path(tm.DB_PATH).parent / "submissions").glob("*"):
        if directory.is_dir() and valid_id(directory.name):
            import_legacy_results(directory.name)
    return jsonify(tm.archived_exams())


@admin_bp.post("/exam/<exam_id>/grade_adjustment")
def grade_adjustment(exam_id):
    data = request.get_json(silent=True)
    if not valid_id(exam_id) or not isinstance(data, dict):
        return jsonify(error="Not değişikliği geçersiz."), 400
    reason = data.get("reason")
    request_id = data.get("request_id")
    activity = data.get("activity")
    key = data.get("question_id")
    if not valid_id(request_id) or not valid_id(key) or not isinstance(reason, str) or not 1 <= len(reason.strip()) <= 500:
        return jsonify(error="Soru, istek kimliği ve gerekçe gerekli."), 400
    if activity == "override":
        student = data.get("student_no")
        score = data.get("score")
        if not isinstance(student, str) or not valid_student_no(student) or type(score) not in (int, float) or not 0 <= score <= 10000:
            return jsonify(error="Öğrenci numarası veya puan geçersiz."), 400
        payload = {"student_no": student, "question_id": key, "score": score}
    elif activity == "regrade":
        students = data.get("students", [])
        index = data.get("case_index")
        correction = data.get("correction")
        if (not isinstance(students, list) or any(not isinstance(s, str) or not valid_student_no(s) for s in students)
                or type(index) is not int or not 0 <= index < 50 or not isinstance(correction, dict)
                or not correction or correction.keys() - {"input", "expected"}):
            return jsonify(error="Düzeltme veya öğrenci seçimi geçersiz."), 400
        payload = {"students": sorted(set(students)), "question_id": key, "case_index": index, "correction": correction}
    else:
        return jsonify(error="Not işlemi geçersiz."), 400
    try:
        with exam.lock:
            exam.refresh_state()
            if exam_id == exam.exam_id and (exam.exam_state != "ended" or exam.pending_close):
                return jsonify(error="Not düzenlemek için sınavı kapatın."), 409
            version = change_grade(exam_id, request_id, session_hash()[:12], reason.strip(), activity, payload)
    except (ValueError, OverflowError, RecursionError) as error:
        return jsonify(error=str(error)), 400
    return jsonify(version=version)


@admin_bp.get("/exam/<exam_id>/grade_history/<student>/<int:version>")
def grade_history(exam_id, student, version):
    if not valid_id(exam_id) or not valid_student_no(student) or version > 2**63 - 1:
        return jsonify(error="Geçersiz oturum veya öğrenci."), 400
    result = historical_grade(exam_id, student, version)
    return (jsonify(result), 200) if result else (jsonify(error="Önceki not bulunamadı."), 404)


def grade_rows(exam_id):
    import_legacy_results(exam_id)
    report = tm.grading_report(exam_id)
    thresholds = exam_thresholds(exam_id)
    questions = sorted({
        key for row in report
        for key in ({"q" + key for key in row["work"].get("questions", {})}
                    | {question["question_id"] for question in row["result"].get("questions", [])})
    })
    yield ["student_no", "ad", "soyad", *questions, "total", "submitted_at", "graded_at", "flags_count", "adjustments"]
    history = adjustment_history(exam_id)
    for row in report:
        student = row["student_no"]
        changes = [item for item in history if item["student_no"] == student]
        result = apply_adjustments(row["result"], changes)
        scores = {q["question_id"]: q.get("score") for q in result.get("questions", [])}
        flags = review_flags(tm.process_history(exam_id, student), tm.edit_history(exam_id, student), thresholds)
        yield [
            student, row["first_name"] or "", row["last_name"] or "",
            *(scores.get(q) for q in questions), result.get("score"),
            result.get("submitted_at", row["work"].get("submitted_at")), result.get("graded_at"), len(flags),
            json.dumps(changes, ensure_ascii=False) if changes else "",
        ]


@admin_bp.get("/exam/<exam_id>/grades.csv")
@admin_bp.get("/exam/<exam_id>/grades.xlsx")
def export_grades(exam_id):
    if not valid_id(exam_id):
        return jsonify(error="Invalid exam identifier"), 400
    if request.path.endswith(".xlsx"):
        return send_file(workbook(grade_rows(exam_id)), download_name=f"{exam_id}-grades.xlsx", as_attachment=True,
                         mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
    output = io.StringIO(newline="")
    csv.writer(output).writerows([
        "'" + cell if isinstance(cell, str) and cell.lstrip().startswith(("=", "+", "-", "@")) else cell
        for cell in row
    ] for row in grade_rows(exam_id))
    return send_file(io.BytesIO(output.getvalue().encode("utf-8-sig")),
                     download_name=f"{exam_id}-grades.csv", mimetype="text/csv", as_attachment=True)


@admin_bp.get("/exam/<exam_id>/grading")
def grading_summary(exam_id):
    if not valid_id(exam_id):
        return jsonify(error="Invalid exam identifier"), 400
    report = tm.grading_report(exam_id)
    results = [row["result"] for row in report if row["result"]]
    graded = [datetime.fromisoformat(result["graded_at"]) for result in results if result.get("graded_at")]
    started = [datetime.fromisoformat(result["grading_started_at"])
               for result in results if result.get("grading_started_at")]
    return jsonify(
        pending=len(report) - len(results), finished=len(results),
        grading_seconds=sum(result.get("grading_seconds", 0) for result in results),
        elapsed_seconds=(max(graded) - min(started)).total_seconds() if graded and started else None,
    )


@admin_bp.get("/exam/<exam_id>/progsnap2")
def export_progsnap2(exam_id):
    secret = os.getenv("EXAMIDE_RESEARCH_KEY", "")
    if not valid_id(exam_id) or len(secret) < 32:
        return jsonify(error="Research export unavailable"), 404
    with exam.lock:
        exam.refresh_state()
        if exam_id == exam.exam_id and (exam.exam_state != "ended" or exam.pending_close):
            return jsonify(error="Export is available after the exam closes"), 409
        if not tm.participants(exam_id, consenting_only=True):
            return jsonify(error="No consenting participants"), 404
        archive = progsnap_export(exam_id, secret, sequential=request.args.get("subject_ids") == "sequential")
        tm.record_research_export(exam_id)
    return send_file(archive, download_name=f"{exam_id}-progsnap2.zip", as_attachment=True)


@admin_bp.get("/timemachine/status")
def timemachine_status():
    return jsonify(**tm.get_db_stats(), last_backup_at=exam.last_backup_at)


@admin_bp.post("/timemachine/restore")
def timemachine_restore():
    exam.restore()
    return jsonify(status="restored")


@admin_bp.get("/student/<student_no>/live_code")
def student_live_code(student_no):
    if not valid_id(student_no):
        return jsonify(error="Invalid student identifier"), 400
    with exam.lock:
        if request.args.get("exam_id", exam.exam_id) != exam.exam_id or exam.exam_state == "idle":
            return jsonify(error="Exam changed"), 409
        return jsonify(tm.load_student_codes(student_no))


@admin_bp.post("/timemachine/reset")
@admin_bp.post("/timemachine/full_reset")
def timemachine_reset():
    full = request.path.endswith("/full_reset")
    with exam.lock:
        exam.refresh_state()
        if exam.exam_state in {"running", "paused"} or exam.pending_close:
            return jsonify(error="Close the active exam before resetting"), 409
        tm.reset_db()
        if full:
            tm.clear_history()
        exam.restore()
    return jsonify(status="full_reset" if full else "reset")
