import sqlite3

from flask import Blueprint, current_app, jsonify, request, session

from .. import timemachine as tm
from ..execution_pool import pool_manager as exam
from ..sandbox import LANGUAGES, SandboxUnavailable
from ..variants import InvalidQuestion, question_key, valid_id

client_bp = Blueprint("client_bp", __name__)
CODE_LIMIT = 64 * 1024
EVENTS = {"focus_lost", "focus_returned", "copy", "cut", "paste"}


@client_bp.errorhandler(InvalidQuestion)
def invalid_variant(_error):
    return jsonify(error="A question variant requires instructor review"), 409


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
            return jsonify(error="Student login required"), 401
    if request.method == "POST" and not isinstance(request.get_json(silent=True), dict):
        return jsonify(error="A JSON object is required"), 400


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
def exam_status():
    student = student_id()
    if student:
        with exam.lock:
            if session.get("exam_id") != exam.exam_id:
                return jsonify(error="Exam changed"), 401
            exam.touch_student(student, request.remote_addr)
            if request.args.get("exam_id") == exam.exam_id:
                key = question_key(request.args.get("question_id"), exam.exam_data.get("questions", {}))
                if key is not None:
                    exam.visit_question(student, key)
            return jsonify(exam.get_exam_status(student))
    return jsonify(exam.get_exam_status())


@client_bp.post("/run")
def run_code():
    data = request.get_json()
    student = student_id()
    code = data.get("code")
    stdin = data.get("stdin_input", "")
    with exam.lock:
        if not permit_edit(student, data) and not session.get("is_admin"):
            return jsonify(error="Exam is inactive or submitted"), 403
        language = exam.active_language or data.get("language", "python")
        question = question_key(data.get("question_id", "q1"), exam.exam_data.get("questions", {}))
        if (not isinstance(code, str) or not code or len(code.encode()) > CODE_LIMIT
                or not isinstance(stdin, str) or len(stdin.encode()) > CODE_LIMIT or language not in LANGUAGES):
            return jsonify(error="Invalid execution request"), 400
        if student and question is not None:
            tm.save_snapshots(exam.exam_id, student, {"q" + question: code}, language, "run")
    if not exam.preview_slots.acquire(blocking=False):
        return jsonify(error="Execution queue is busy. Please retry."), 503
    try:
        return jsonify(exam.sandbox.run_code(code, language, stdin))
    except Exception:
        return jsonify(stdout="", stderr="Execution service unavailable", exit_code=-1), 503
    finally:
        exam.preview_slots.release()


@client_bp.post("/test")
def test_code():
    data = request.get_json()
    student = student_id()
    with exam.lock:
        if not permit_edit(student, data):
            return jsonify(error="Exam is inactive or submitted"), 403
        questions = exam.student_questions(student)
        key = question_key(data.get("question_id"), questions)
        if key is None:
            return jsonify(error="Question not found"), 404
        try:
            answers = answer_map([data], questions)
        except ValueError as exc:
            return jsonify(error=str(exc)), 400
        language = exam.active_language
        if student:
            tm.save_snapshots(exam.exam_id, student, answers, language, "test",
                              update_latest=data.get("already_saved") is not True)
        question = questions[key]
        cases = question.get("test-cases", [])
    if not exam.preview_slots.acquire(blocking=False):
        return jsonify(error="Execution queue is busy. Please retry."), 503
    try:
        results = exam.sandbox.grade(answers["q" + key], language, question, cases[:2])
    except SandboxUnavailable:
        return jsonify(error="Grading service unavailable"), 503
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
        return jsonify(error="Student login required"), 403
    data = request.get_json()
    with exam.lock:
        if not permit_edit(student, data):
            return jsonify(error="Exam is inactive or submitted"), 403
        try:
            answers = answer_map(data.get("answers", [data]), exam.exam_data["questions"])
        except ValueError as exc:
            return jsonify(error=str(exc)), 400
        tm.save_snapshots(exam.exam_id, student, answers, exam.active_language, "autosave")
        return jsonify(status="saved")


@client_bp.get("/my_codes")
def my_codes():
    with exam.lock:
        if student_id() and session.get("exam_id") != exam.exam_id:
            return jsonify(error="Exam changed"), 401
        if request.args.get("exam_id", exam.exam_id) != exam.exam_id:
            return jsonify(error="Exam changed"), 409
        return jsonify(tm.load_student_codes(student_id()))


@client_bp.post("/submit")
def submit():
    student = student_id()
    if not student:
        return jsonify(error="Student login required"), 403
    data = request.get_json()
    with exam.lock:
        exam.refresh_state()
        if session.get("exam_id") != exam.exam_id:
            return jsonify(error="Exam changed"), 401
        exam_id = data.get("exam_id", exam.exam_id)
        if not valid_id(exam_id):
            return jsonify(error="Invalid exam"), 400
        result = tm.grade_result(exam_id, student)
        if result is not None:
            complete = result and result.get("grading") != "needs_review"
            return jsonify(message="Submitted successfully", grading="complete" if complete else "pending")
        if exam_id != exam.exam_id or exam.exam_state != "running":
            return jsonify(error="Exam has closed"), 403
        try:
            answers = answer_map(data.get("questions"), exam.exam_data["questions"])
        except ValueError as exc:
            return jsonify(error=str(exc)), 400
        try:
            queued = exam.queue_submission(student, answers)
        except sqlite3.Error:
            current_app.logger.exception("Could not save the submission")
            return jsonify(error="Could not save the submission. Please retry."), 503
        return jsonify(message="Submitted successfully", grading="pending"), 202 if queued else 200


@client_bp.post("/process_event")
def process_event():
    student = student_id()
    data = request.get_json()
    kind = data.get("kind")
    if not student or not isinstance(kind, str) or kind not in EVENTS:
        return jsonify(error="Invalid process event"), 400
    with exam.lock:
        if not permit_edit(student, data):
            return jsonify(error="Exam is inactive or submitted"), 403
        key = question_key(data.get("question_id"), exam.exam_data["questions"])
        tm.record_event(exam.exam_id, student, "q" + key if key else None, kind)
    return "", 204


@client_bp.get("/resource/<resource_id>")
def resource(resource_id):
    student = student_id()
    with exam.lock:
        if not student or not permit_edit(student, request.args):
            return jsonify(error="Exam is inactive or submitted"), 403
        resource = exam.exam_data.get("resources", {}).get(resource_id)
        if resource is None:
            return jsonify(error="Reference not found"), 404
        tm.record_event(exam.exam_id, student, resource_id, "reference")
        return jsonify(title=resource["title"], text=resource["text"])


@client_bp.post("/research_consent")
def research_consent():
    student = student_id()
    data = request.get_json()
    with exam.lock:
        if (not student or session.get("exam_id") != exam.exam_id
                or not exam.get_exam_status(student)["research_opt_in"]
                or data.get("exam_id") != exam.exam_id or type(data.get("consent")) is not bool):
            return jsonify(error="Invalid or unavailable consent form"), 400
        tm.set_consent(exam.exam_id, student, data["consent"])
    return "", 204
