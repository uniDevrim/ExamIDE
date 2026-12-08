import sqlite3
from datetime import datetime, timezone

from flask import Blueprint, current_app, jsonify, request, session

from .. import timemachine as tm
from ..execution_pool import pool_manager as exam
from ..sandbox import DEFAULT_RUN_MEMORY, LANGUAGES, SandboxUnavailable
from ..variants import InvalidQuestion, public_cases, question_key, valid_id

client_bp = Blueprint("client_bp", __name__)
CODE_LIMIT = 64 * 1024
EVENTS = {"focus_lost", "focus_returned", "copy", "cut", "paste"}


@client_bp.errorhandler(InvalidQuestion)
def invalid_variant(_error):
    return client_error("variant_unavailable", "Soru öğretim elemanı tarafından incelenmelidir.", 409)


def client_error(code, message, status):
    return jsonify(error=message, code=code), status


def login_required(status=401):
    return client_error("student_login_required", "Öğrenci girişi gerekli.", status)


def exam_changed(status=401):
    return client_error("exam_changed", "Sınav oturumu değişti.", status)


def editing_closed():
    return client_error("editing_closed", "Sınav etkin değil veya cevaplarınız teslim edildi.", 403)


def invalid_answers():
    return client_error("invalid_answers", "Soru veya cevap bilgileri geçersiz.", 400)


def execution_busy():
    response, status = client_error("execution_busy", "Çalıştırma sırası dolu. Tekrar deneyin.", 503)
    response.headers["Retry-After"] = "2"
    return response, status


def student_id():
    return session.get("user", {}).get("no")


@client_bp.before_request
def check_student():
    if not session.get("is_admin"):
        student = student_id()
        with exam.lock:
            known = student in exam.students and session.get("exam_id") == exam.exam_id
        if not known:
            session.clear()
            return login_required()
    if request.method == "POST" and not isinstance(request.get_json(silent=True), dict):
        return client_error("invalid_json", "Geçerli bir JSON nesnesi gerekli.", 400)


def answer_map(items, questions):
    if not isinstance(items, list) or len(items) > len(questions):
        raise ValueError("Invalid answers")
    answers = {}
    for item in items:
        if not isinstance(item, dict):
            raise ValueError("Invalid answer")
        key = question_key(item.get("question_id"), questions)
        code = item.get("code")
        if key is None or not isinstance(code, str) or len(code.encode()) > CODE_LIMIT:
            raise ValueError("Invalid question or code")
        canonical = "q" + key
        if canonical in answers:
            raise ValueError("Duplicate answer")
        answers[canonical] = code
    return answers


def permit_edit(student, data):
    exam.refresh_state()
    return (exam.exam_state == "running" and data.get("exam_id", exam.exam_id) == exam.exam_id
            and (not student or session.get("exam_id") == exam.exam_id)
            and (not student or tm.grade_result(exam.exam_id, student) is None))


@client_bp.get("/exam/status")
@client_bp.get("/exam/heartbeat")
def exam_status():
    student = student_id()
    if student:
        with exam.lock:
            if session.get("exam_id") != exam.exam_id:
                return exam_changed()
            exam.touch_student(student, request.remote_addr)
            if request.args.get("exam_id") == exam.exam_id:
                key = question_key(request.args.get("question_id"), exam.exam_data.get("questions", {}))
                if key is not None:
                    exam.visit_question(student, key)
            details = request.path.endswith("/status") or request.args.get("exam_id") != exam.exam_id
            return jsonify(exam.get_exam_status(student, details=details))
    return jsonify(exam.get_exam_status())


@client_bp.post("/run")
def run_code():
    data = request.get_json()
    student = student_id()
    code = data.get("code")
    stdin = data.get("stdin_input", "")
    with exam.lock:
        if not permit_edit(student, data) and not session.get("is_admin"):
            return editing_closed()
        language = exam.active_language or data.get("language", "python")
        questions = exam.exam_data.get("questions", {})
        question = question_key(data.get("question_id", "q1"), questions)
        profile = questions.get(question, {})
        if (not isinstance(code, str) or not code or len(code.encode()) > CODE_LIMIT
                or not isinstance(stdin, str) or len(stdin.encode()) > CODE_LIMIT
                or not isinstance(language, str) or language not in LANGUAGES):
            return client_error("invalid_execution", "Çalıştırma isteği geçersiz.", 400)
        if student and question is not None and data.get("already_saved") is not True:
            tm.save_snapshots(exam.exam_id, student, {"q" + question: code}, language, "run")
    if not exam.preview_slots.acquire(blocking=False):
        return execution_busy()
    try:
        return jsonify(exam.sandbox.run_code(
            code, language, stdin, timeout=profile.get("run-time-limit", 10),
            memory_mib=profile.get("memory-limit", DEFAULT_RUN_MEMORY),
        ))
    except Exception:
        return client_error("execution_unavailable", "Çalıştırma hizmetine ulaşılamıyor.", 503)
    finally:
        exam.preview_slots.release()


@client_bp.post("/test")
def test_code():
    data = request.get_json()
    student = student_id()
    if not student:
        return login_required(403)
    with exam.lock:
        if not permit_edit(student, data):
            return editing_closed()
        questions = exam.student_questions(student)
        key = question_key(data.get("question_id"), questions)
        if key is None:
            return client_error("question_not_found", "Soru bulunamadı.", 404)
        try:
            answers = answer_map([data], questions)
        except ValueError:
            return invalid_answers()
        language = exam.active_language
        if student:
            tm.save_snapshots(exam.exam_id, student, answers, language, "test",
                              update_latest=data.get("already_saved") is not True)
        question = questions[key]
        cases = question.get("test-cases", [])
    if not exam.preview_slots.acquire(blocking=False):
        return execution_busy()
    try:
        results = exam.sandbox.grade(answers["q" + key], language, question, public_cases(cases))
    except SandboxUnavailable:
        return client_error("execution_unavailable", "Değerlendirme hizmetine ulaşılamıyor.", 503)
    finally:
        exam.preview_slots.release()
    return jsonify(
        results=results, passed_count=sum(result["passed"] for result in results),
        visible_count=len(results), hidden_count=len(cases) - len(results), total_count=len(cases),
    )


@client_bp.post("/save_code")
def save_code():
    student = student_id()
    if not student:
        return login_required(403)
    data = request.get_json()
    with exam.lock:
        running = permit_edit(student, data)
        cutoff = exam.exam_paused_at or (exam.exam_ended_at if exam.pending_close else None)
        now = datetime.now(timezone.utc).timestamp()
        if not running and (not cutoff or data.get("exam_id") != exam.exam_id
                            or session.get("exam_id") != exam.exam_id
                            or now >= cutoff.timestamp() + exam.save_grace
                            or tm.grade_result(exam.exam_id, student) is not None):
            return editing_closed()
        items = data.get("answers", [data])
        try:
            questions = exam.exam_data["questions"]
            answers = answer_map(items, questions)
        except ValueError:
            return invalid_answers()
        edited_at = {}
        for item in items:
            stamp = item.get("edited_at")
            if running and stamp is None:
                continue
            if type(stamp) not in (float, int) or not 0 <= stamp <= now + 60:
                return client_error("invalid_edit_time", "Düzenleme zamanı geçersiz.", 400)
            if not running and stamp > cutoff.timestamp():
                return editing_closed()
            edited_at["q" + question_key(item["question_id"], questions)] = min(stamp, now)
        tm.save_snapshots(exam.exam_id, student, answers, exam.active_language, "autosave", edited_at=edited_at)
        return jsonify(status="saved")


@client_bp.get("/my_codes")
def my_codes():
    with exam.lock:
        if student_id() and session.get("exam_id") != exam.exam_id:
            return exam_changed()
        if request.args.get("exam_id", exam.exam_id) != exam.exam_id:
            return exam_changed(409)
        return jsonify(tm.load_student_codes(student_id(), exam.exam_id))


@client_bp.post("/submit")
def submit():
    student = student_id()
    if not student:
        return login_required(403)
    data = request.get_json()
    with exam.lock:
        exam.refresh_state()
        if session.get("exam_id") != exam.exam_id:
            return exam_changed()
        exam_id = data.get("exam_id", exam.exam_id)
        if not valid_id(exam_id):
            return client_error("invalid_exam", "Sınav bilgisi geçersiz.", 400)
        result = tm.grade_result(exam_id, student)
        if result is not None:
            complete = result and result.get("grading") != "needs_review"
            return jsonify(message="Cevaplarınız teslim edildi.", grading="complete" if complete else "pending")
        if exam_id != exam.exam_id or exam.exam_state != "running":
            return editing_closed()
        try:
            answers = answer_map(data.get("questions"), exam.exam_data["questions"])
        except ValueError:
            return invalid_answers()
        try:
            queued = exam.queue_submission(student, answers)
        except sqlite3.Error:
            current_app.logger.exception("Could not save the submission")
            return client_error("submission_failed", "Teslim kaydedilemedi. Tekrar deneyin.", 503)
        return jsonify(message="Cevaplarınız teslim edildi.", grading="pending"), 202 if queued else 200


@client_bp.post("/process_event")
def process_event():
    student = student_id()
    data = request.get_json()
    kind = data.get("kind")
    if not student or not isinstance(kind, str) or kind not in EVENTS:
        return client_error("invalid_event", "Olay bilgisi geçersiz.", 400)
    with exam.lock:
        if not permit_edit(student, data):
            return editing_closed()
        key = question_key(data.get("question_id"), exam.exam_data["questions"])
        tm.record_event(exam.exam_id, student, "q" + key if key else None, kind)
    return "", 204


@client_bp.get("/resource/<resource_id>")
def resource(resource_id):
    student = student_id()
    with exam.lock:
        if not student or not permit_edit(student, request.args):
            return editing_closed()
        resource = exam.exam_data.get("resources", {}).get(resource_id)
        if resource is None:
            return client_error("resource_not_found", "Kaynak bulunamadı.", 404)
        tm.record_event(exam.exam_id, student, resource_id, "reference")
        return jsonify(title=resource["title"], text=resource["text"])


@client_bp.post("/research_consent")
def research_consent():
    student = student_id()
    data = request.get_json()
    with exam.lock:
        if (not student or session.get("exam_id") != exam.exam_id
                or not exam.get_exam_status(student, details=False)["research_opt_in"]
                or data.get("exam_id") != exam.exam_id or type(data.get("consent")) is not bool):
            return client_error("consent_unavailable", "Araştırma tercih formu geçersiz veya kullanılamıyor.", 400)
        tm.set_consent(exam.exam_id, student, data["consent"], exam.exam_data.get("consent_version", "1"))
    return "", 204
