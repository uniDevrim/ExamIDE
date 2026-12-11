import sqlite3
from datetime import datetime, timezone

from flask import Blueprint, current_app, jsonify, request, session

from .. import login_store
from .. import timemachine as tm
from ..execution_pool import pool_manager as exam
from ..reference import resolve_cases
from ..sandbox import DEFAULT_RUN_MEMORY, LANGUAGES
from ..telemetry import request_id
from ..variants import InvalidQuestion, public_cases, question_key, valid_id
from .auth_routes import session_hash, student_session_valid

client_bp = Blueprint("client_bp", __name__)
CODE_LIMIT = 64 * 1024
EVENTS = {"focus_lost", "focus_returned", "copy", "cut", "paste", "drop", "contextmenu",
          "fullscreen_enter", "fullscreen_exit", "window_small", "idle"}
EDIT_SOURCES = ("input", "type", "undo", "redo", "suggestion", "format", "auto")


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


def preview_response(result):
    payload, status = result
    response = jsonify(payload)
    if status in (202, 503):
        response.headers["Retry-After"] = "2" if status == 503 else "1"
    return response, status


def submit_preview(operation):
    if not exam.preview_queue.has_pending() and exam.preview_slots.acquire(blocking=False):
        try:
            return preview_response(operation())
        finally:
            exam.preview_slots.release()
    if request.headers.get("Prefer") == "respond-async":
        deferred = exam.preview_queue.submit(session_hash(), operation)
        if deferred:
            ticket, position = deferred
            return preview_response(({
                "status": "queued", "queue_position": position, "ticket": ticket,
            }, 202))
    return execution_busy()


def preview_operation(student, execute):
    # Flask request globals are unavailable to the queue worker.
    exam_id, owner = exam.exam_id, session_hash()
    trace = request_id.get()

    def operation():
        token = request_id.set(trace)
        try:
            with exam.lock:
                exam.refresh_state()
                if student and (exam_id != exam.exam_id or exam.student_state(student) != "running"
                                or not login_store.login_valid(owner, exam_id, student)
                                or tm.grade_result(exam_id, student) is not None):
                    return {"error": "Sınav etkin değil veya cevaplarınız teslim edildi.", "code": "editing_closed"}, 403
                if not student and not login_store.login_valid(owner, "", "admin"):
                    return {"error": "Oturum artık geçerli değil.", "code": "session_expired"}, 401
            return execute(), 200
        except InvalidQuestion:
            return {"error": "Soru öğretim elemanı tarafından incelenmelidir.", "code": "variant_unavailable"}, 409
        except Exception:
            return {"error": "Çalıştırma hizmetine ulaşılamıyor.", "code": "execution_unavailable"}, 503
        finally:
            request_id.reset(token)

    return operation


@client_bp.get("/preview/<ticket>")
def poll_preview(ticket):
    result = exam.preview_queue.poll(session_hash(), ticket)
    if result is None:
        return client_error("preview_not_found", "Çalıştırma isteği bulunamadı.", 404)
    return preview_response(result)


def student_id():
    return session.get("user", {}).get("no")


@client_bp.before_request
def check_student():
    if not session.get("is_admin"):
        student = student_id()
        with exam.lock:
            known = student in exam.students and student_session_valid(exam.exam_id, student)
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


def preview_edit_time(data, key):
    stamp = data.get("edited_at")
    now = datetime.now(timezone.utc).timestamp()
    if stamp is None:
        return None
    if type(stamp) not in (int, float) or not 0 <= stamp <= now + 60:
        raise ValueError("Invalid edit time")
    return {"q" + key: min(stamp, now)}


def edit_events(items, questions, earliest, latest):
    if not isinstance(items, list):
        return []
    result = []
    for item in items[:128]:
        if not isinstance(item, dict) or not valid_id(item.get("id")):
            continue
        question = question_key(item.get("question_id"), questions)
        stamp = item.get("timestamp")
        source = item.get("source")
        counts = [item.get(field) for field in ("range_offset", "range_length", "inserted_length", "characters")]
        if (question is None or type(stamp) not in (int, float) or not earliest <= stamp <= latest
                or source not in EDIT_SOURCES or any(type(count) is not int or not 0 <= count <= CODE_LIMIT
                                                     for count in counts)):
            continue
        if counts[3] <= counts[2]:
            result.append((item["id"], "q" + question, datetime.fromtimestamp(stamp, timezone.utc).isoformat(),
                           *counts, source))
    return result


def permit_edit(student, data):
    exam.refresh_state()
    return (exam.student_state(student) == "running" and data.get("exam_id", exam.exam_id) == exam.exam_id
            and (not student or student_session_valid(exam.exam_id, student))
            and (not student or tm.grade_result(exam.exam_id, student) is None))


@client_bp.get("/exam/status")
@client_bp.get("/exam/heartbeat")
def exam_status():
    student = student_id()
    if student:
        with exam.lock:
            if not student_session_valid(exam.exam_id, student):
                return exam_changed()
            exam.touch_student(student, request.remote_addr)
            if request.args.get("exam_id") == exam.exam_id:
                key = question_key(request.args.get("question_id"), exam.student_question_keys(student))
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
        questions = exam.student_question_keys(student) if student else exam.exam_data.get("questions", {})
        identifier = data.get("question_id")
        if identifier is None and questions:
            identifier = "q" + next(iter(questions))
        question = question_key(identifier, questions)
        if student and question is None:
            return client_error("question_not_found", "Soru bulunamadı.", 404)
        profile = questions.get(question, {})
        if (not isinstance(code, str) or not code or len(code.encode()) > CODE_LIMIT
                or not isinstance(stdin, str) or len(stdin.encode()) > CODE_LIMIT
                or not isinstance(language, str) or language not in LANGUAGES):
            return client_error("invalid_execution", "Çalıştırma isteği geçersiz.", 400)
        if student:
            try:
                edited_at = preview_edit_time(data, question)
            except ValueError:
                return client_error("invalid_edit_time", "Düzenleme zamanı geçersiz.", 400)
            tm.save_snapshots(exam.exam_id, student, {"q" + question: code}, language, "run",
                              update_latest=data.get("already_saved") is not True, edited_at=edited_at)
        operation = preview_operation(student, lambda: exam.sandbox.run_code(
            code, language, stdin, timeout=profile.get("run-time-limit", 10),
            memory_mib=profile.get("memory-limit", DEFAULT_RUN_MEMORY),
        ))
    return submit_preview(operation)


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
        try:
            edited_at = preview_edit_time(data, key)
        except ValueError:
            return client_error("invalid_edit_time", "Düzenleme zamanı geçersiz.", 400)
        exam_id = exam.exam_id
        tm.save_snapshots(exam_id, student, answers, language, "test",
                          update_latest=data.get("already_saved") is not True, edited_at=edited_at)
        question = questions[key]
        cases = question.get("test-cases", [])

        def execute():
            visible = resolve_cases(exam.sandbox, exam_id, key, language, question, public_cases(cases))
            results = exam.sandbox.grade(answers["q" + key], language, question, visible)
            return {
                "results": results, "passed_count": sum(result["passed"] for result in results),
                "visible_count": len(results), "hidden_count": len(cases) - len(results), "total_count": len(cases),
            }

        operation = preview_operation(student, execute)
    return submit_preview(operation)


@client_bp.post("/save_code")
def save_code():
    student = student_id()
    if not student:
        return login_required(403)
    data = request.get_json()
    with exam.lock:
        running = permit_edit(student, data)
        cutoff = exam.save_cutoff(student)
        now = datetime.now(timezone.utc).timestamp()
        if not running and (not cutoff or data.get("exam_id") != exam.exam_id
                            or not student_session_valid(exam.exam_id, student)
                            or now >= cutoff.timestamp() + exam.save_grace
                            or tm.grade_result(exam.exam_id, student) is not None):
            return editing_closed()
        items = data.get("answers", [data])
        try:
            questions = exam.student_question_keys(student)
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
        events = edit_events(data.get("edit_events"), questions, exam.exam_started_at.timestamp() - 2,
                            now + 2 if running else cutoff.timestamp())
        saved_at = tm.save_snapshots(exam.exam_id, student, answers, exam.active_language, "autosave",
                                     edited_at=edited_at, edit_events=events)
        return jsonify(status="saved", saved_at=saved_at)


@client_bp.get("/my_codes")
def my_codes():
    with exam.lock:
        if student_id() and not student_session_valid(exam.exam_id, student_id()):
            return exam_changed()
        if request.args.get("exam_id", exam.exam_id) != exam.exam_id:
            return exam_changed(409)
        return jsonify(exam.student_codes(student_id()))


@client_bp.post("/submit")
def submit():
    student = student_id()
    if not student:
        return login_required(403)
    data = request.get_json()
    with exam.lock:
        exam.refresh_state()
        if not student_session_valid(exam.exam_id, student):
            return exam_changed()
        exam_id = data.get("exam_id", exam.exam_id)
        if not valid_id(exam_id):
            return client_error("invalid_exam", "Sınav bilgisi geçersiz.", 400)
        result = tm.grade_result(exam_id, student)
        if result is not None:
            complete = result and result.get("grading") != "needs_review"
            return jsonify(message="Cevaplarınız teslim edildi.", grading="complete" if complete else "pending")
        if exam_id != exam.exam_id or exam.student_state(student) != "running":
            return editing_closed()
        try:
            questions = exam.student_question_keys(student)
            answers = answer_map(data.get("questions"), questions)
        except ValueError:
            return invalid_answers()
        try:
            events = edit_events(data.get("edit_events"), questions,
                                exam.exam_started_at.timestamp() - 2, datetime.now(timezone.utc).timestamp() + 2)
            queued = exam.queue_submission(student, answers, edit_events=events)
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
        identifier = data.get("question_id")
        key = question_key(identifier, exam.student_question_keys(student))
        if identifier is not None and key is None:
            return client_error("question_not_found", "Soru bulunamadı.", 404)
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
        if (not student_session_valid(exam.exam_id, student)
                or not exam.get_exam_status(student, details=False)["research_opt_in"]
                or data.get("exam_id") != exam.exam_id or type(data.get("consent")) is not bool):
            return client_error("consent_unavailable", "Araştırma tercih formu geçersiz veya kullanılamıyor.", 400)
        if not tm.set_consent(exam.exam_id, student, data["consent"], exam.exam_data.get("consent_version", "1")):
            return client_error("consent_cutoff", "Araştırma verisinin dışa aktarım süresi doldu.", 409)
    return "", 204
