"""Exam lifecycle and the durable grading queue."""

import atexit
import json
import logging
import os
import random
import secrets
import sqlite3
import threading
import time
from datetime import datetime, timezone

from . import timemachine as tm
from .driver_generator import generate_starter_code
from .grader_transport import configured_sandbox
from .variants import (InvalidQuestion, duration_seconds, questions_for, validate_exam,
                       validate_question, validate_question_metadata)


class ExamManager:
    def __init__(self):
        self.lock = threading.RLock()
        self.sandbox = configured_sandbox()
        # Leave at least 16 of the Compose worker's 64 threads for exam and autosave requests.
        previews = int(os.getenv("EXAMIDE_PREVIEW_SLOTS", "48"))
        self.preview_slots = threading.BoundedSemaphore(max(1, min(previews, 48)))
        self.students = {}
        self.exam_state = "idle"
        self.exam_data = {}
        self.active_language = None
        self.exam_started_at = None
        self.exam_paused_at = None
        self.exam_ended_at = None
        self.exam_total_paused_secs = 0.0
        self.stop = threading.Event()
        self.worker = None

    def initialize(self):
        with self.lock:
            tm.init_db()
            self.restore()

    def launch_workers(self):
        with self.lock:
            if self.worker is None:
                self.sandbox.start()
                self.worker = threading.Thread(target=self.process_grades, daemon=True)
                self.worker.start()
                atexit.register(self.shutdown)

    @property
    def exam_id(self):
        return self.exam_data.get("exam_id", "exam_001")

    def restore(self):
        with self.lock:
            saved = tm.load_exam_session() or {}
            self.exam_state = saved.get("state", "idle")
            self.exam_data = json.loads(saved.get("exam_data_json") or "{}")
            self.active_language = saved.get("language")
            started = saved.get("started_at")
            paused = saved.get("paused_at")
            ended = saved.get("updated_at") if self.exam_state == "ended" else None
            self.exam_started_at = datetime.fromisoformat(started) if started else None
            self.exam_paused_at = datetime.fromisoformat(paused) if paused else None
            self.exam_ended_at = datetime.fromisoformat(ended) if ended else None
            self.exam_total_paused_secs = saved.get("total_paused_secs", 0)
            self.students = {row["student_no"]: {
                "no": row["student_no"], "ad": row["ad"], "soyad": row["soyad"],
                "bolum": row["bolum"], "sinif": row["sinif"], "ip": row["ip"],
                "question": row["current_q"], "timestamp": row["last_seen"],
            } for row in tm.load_all_students()}

    def add_student(self, student_id, data, ip=None):
        with self.lock:
            tm.save_student(ip or "", student_id, data["ad"], data["soyad"], data["bolum"],
                            data["sinif"], data.get("question", 1), data["timestamp"])
            self.students[student_id] = {**data, "no": student_id, "ip": ip}

    def touch_student(self, student_id, ip):
        with self.lock:
            if student_id not in self.students:
                return
            self.refresh_state()
            current = self.students[student_id]
            now = datetime.now(timezone.utc)
            last = current.get("timestamp")
            recent = last and (now - datetime.fromisoformat(last)).total_seconds() < 10
            if not recent or current["ip"] != ip:
                tm.update_student_last_seen(student_id, now.isoformat(), ip)
                current.update(timestamp=now.isoformat(), ip=ip)
            if self.exam_state in {"running", "paused"} and current.get("participant_in") != self.exam_id:
                tm.add_participant(self.exam_id, student_id)
                current["participant_in"] = self.exam_id

    def get_all_students(self):
        with self.lock:
            return {student: data.copy() for student, data in self.students.items()}

    def visit_question(self, student, question):
        with self.lock:
            data = self.students.get(student)
            if data and data["question"] != question:
                tm.update_student_question(student, question, data["timestamp"])
                data["question"] = question

    def start_exam(self, exam, language):
        exam = {**exam, "language": language, "exam_id": exam.get("exam_id", "exam_001")}
        validate_exam(exam, language)
        exam["_variant_seed"] = secrets.token_hex(32)
        with self.lock:
            if self.exam_state in {"running", "paused"}:
                raise ValueError("An exam is already active")
            if self.exam_state == "ended" and self.exam_id == exam["exam_id"]:
                raise ValueError("Use a new exam ID for each sitting")
            now = datetime.now(timezone.utc)
            try:
                tm.save_exam_session(exam["exam_id"], "running", language, json.dumps(exam),
                                     now, None, 0, new_exam=True, changed_at=now)
            except sqlite3.IntegrityError as exc:
                raise ValueError("Use a new exam ID for each sitting") from exc
            self.exam_state = "running"
            self.exam_data = exam
            self.active_language = language
            self.exam_started_at = now
            self.exam_paused_at = None
            self.exam_ended_at = None
            self.exam_total_paused_secs = 0
            self.students.clear()

    def set_exam_state(self, state):
        with self.lock:
            allowed = {"running": {"paused", "ended"}, "paused": {"running", "ended"}}
            if state not in allowed.get(self.exam_state, ()):
                raise ValueError("Invalid exam transition")
            now = datetime.now(timezone.utc)
            paused_at = self.exam_paused_at
            total_paused = self.exam_total_paused_secs
            if state == "paused":
                paused_at = now
            elif paused_at:
                total_paused += (now - paused_at).total_seconds()
                paused_at = None
            submissions = []
            if state == "ended":
                for student in tm.participants(self.exam_id):
                    if tm.grade_result(self.exam_id, student) is None:
                        snapshots = tm.load_student_codes(student)
                        submissions.append((student, self.grade_work(
                            student, {key: value["code"] for key, value in snapshots.items()}
                        )))
            tm.save_exam_session(
                self.exam_id, state, self.active_language, json.dumps(self.exam_data),
                self.exam_started_at, paused_at, total_paused, submissions=submissions,
                changed_at=now,
            )
            self.exam_state = state
            self.exam_paused_at = paused_at
            self.exam_ended_at = now if state == "ended" else None
            self.exam_total_paused_secs = total_paused

    def elapsed_seconds(self):
        if not self.exam_started_at:
            return 0
        stop_at = self.exam_ended_at or self.exam_paused_at or datetime.now(timezone.utc)
        elapsed = (stop_at - self.exam_started_at).total_seconds() - self.exam_total_paused_secs
        try:
            return min(duration_seconds(self.exam_data["time"]), max(0, elapsed))
        except (ValueError, KeyError):
            return 0

    def remaining_seconds(self):
        if not self.exam_started_at:
            return -1
        if self.exam_state == "ended":
            return 0
        try:
            total = duration_seconds(self.exam_data["time"])
        except (ValueError, KeyError):
            return -1
        return max(0, total - self.elapsed_seconds())

    def refresh_state(self):
        with self.lock:
            if self.exam_state == "running" and self.remaining_seconds() == 0:
                self.set_exam_state("ended")

    def student_questions(self, student):
        seed = self.exam_data.get("_variant_seed", self.exam_id)
        try:
            return questions_for(self.exam_data, student, seed)
        except (ValueError, KeyError) as exc:
            raise InvalidQuestion("A question variant could not be resolved") from exc

    def get_exam_status(self, student=None):
        with self.lock:
            self.refresh_state()
            exam = self.exam_data
            source = self.student_questions(student) if student else exam.get("questions", {})
            order = list(source)
            if student and exam.get("shuffle_questions"):
                random.Random(f'{exam.get("_variant_seed", self.exam_id)}:{student}').shuffle(order)
            questions = {}
            fields = ("title", "description", "function_name", "parameters", "return_type",
                      "run-time-limit", "points", "starter_code", "starter-code")
            for key, question in source.items():
                tests = question.get("test-cases", [])
                questions[key] = {field: question[field] for field in fields if field in question}
                questions[key].update({"test-cases": tests[:2], "total_tests": len(tests),
                                       "memory-limit": 128})
                questions[key].setdefault("run-time-limit", 10)
                name = question.get("function_name")
                if student and name:
                    try:
                        validate_question_metadata(key, question, self.active_language)
                    except InvalidQuestion:
                        continue
                    starter = question.get("starter-code", question.get("starter_code"))
                    if isinstance(starter, dict):
                        starter = starter.get(self.active_language)
                    if starter is None:
                        starter = generate_starter_code(self.active_language, name,
                                                        question.get("parameters", []),
                                                        question.get("return_type", ""))
                    questions[key].pop("starter-code", None)
                    questions[key]["starter_code"] = starter
            meta = {key: exam[key] for key in ("name", "description", "time") if key in exam}
            if exam:
                meta.update(exam_id=self.exam_id, language=self.active_language)
            research = bool(exam.get("research_opt_in") and len(os.getenv("EXAMIDE_RESEARCH_KEY", "")) >= 32)
            remaining = self.remaining_seconds()
            return {
                "state": self.exam_state, "remaining_seconds": remaining,
                "elapsed_seconds": self.elapsed_seconds(),
                "started_at": self.exam_started_at.isoformat() if self.exam_started_at else None,
                "exam": meta, "questions": questions, "question_order": order,
                "resources": {key: item["title"] for key, item in exam.get("resources", {}).items()},
                "research_opt_in": research,
                "research_consent": bool(research and student and tm.has_consent(self.exam_id, student)),
                "submitted": student is not None and tm.grade_result(self.exam_id, student) is not None,
            }

    def grade_work(self, student, answers):
        work = {
            "answers": answers, "language": self.active_language,
            "submitted_at": datetime.now(timezone.utc).isoformat(),
        }
        try:
            work["questions"] = self.student_questions(student)
        except InvalidQuestion as error:
            work["configuration_error"] = str(error)
        return work

    def queue_submission(self, student, answers):
        return tm.save_submission(self.exam_id, student, self.grade_work(student, answers))

    def grade_submission(self, student, work):
        started = time.perf_counter()
        try:
            if "configuration_error" in work:
                raise InvalidQuestion(work["configuration_error"])
            for key, question in work["questions"].items():
                validate_question(key, question, work["language"])
        except InvalidQuestion as error:
            return {
                "student_id": student, "submitted_at": work["submitted_at"], "grading": "needs_review",
                "grading_error": str(error),
                "questions": [{"question_id": key, "code": code} for key, code in work["answers"].items()],
            }
        questions = []
        for key, question in work["questions"].items():
            question_id = f"q{key}"
            code = work["answers"].get(question_id, "")
            cases = question.get("test-cases", [])
            if code.strip():
                tests = self.sandbox.grade(code, work["language"], question, cases, final=True)
            else:
                tests = [{"passed": False, "status": "unanswered"} for _ in cases]
            passed = sum(test["passed"] for test in tests)
            points = question.get("points", 0)
            questions.append({
                "question_id": question_id, "code": code, "tests": tests, "max_points": points,
                "score": round(points * passed / len(tests), 4) if tests else 0,
            })
        return {
            "student_id": student, "submitted_at": work["submitted_at"], "questions": questions,
            "graded_at": datetime.now(timezone.utc).isoformat(),
            "grading_seconds": round(time.perf_counter() - started, 3),
            "total_tests": sum(len(q["tests"]) for q in questions),
            "passed_tests": sum(test["passed"] for q in questions for test in q["tests"]),
            "score": round(sum(q["score"] for q in questions), 4),
            "max_points": sum(q["max_points"] for q in questions),
        }

    def process_grades(self):
        while not self.stop.is_set():
            try:
                self.refresh_state()
                job = tm.next_grade()
                if job is None:
                    self.stop.wait(0.5)
                    continue
                exam, student, work = job
                try:
                    result = self.grade_submission(student, work)
                    tm.finish_grade(exam, student, result)
                except Exception:
                    logging.exception("Grading failed for a queued submission")
                    tm.delay_grade(exam, student)
            except Exception:
                logging.exception("Exam background worker failed")
                self.stop.wait(2)

    def shutdown(self):
        self.stop.set()
        self.sandbox.close()


pool_manager = ExamManager()
