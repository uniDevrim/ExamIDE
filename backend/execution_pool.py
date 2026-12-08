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
from datetime import datetime, timedelta, timezone

from . import timemachine as tm
from .driver_generator import generate_starter_code
from .grader_transport import configured_sandbox
from .preview_queue import PreviewQueue
from .process_review import default_thresholds
from .reference import needs_reference, resolve_cases
from .sandbox import DEFAULT_RUN_MEMORY
from .variants import (InvalidQuestion, duration_seconds, public_cases, questions_for, validate_exam,
                       validate_question, validate_question_metadata)

CLOCK_CHECKPOINT_SECONDS = 2


class ExamManager:
    def __init__(self):
        self.lock = threading.RLock()
        self.sandbox = configured_sandbox()
        # Leave at least 16 of the Compose worker's 64 threads for exam and autosave requests.
        previews = int(os.getenv("EXAMIDE_PREVIEW_SLOTS", "48"))
        self.preview_slots = threading.BoundedSemaphore(max(1, min(previews, 48)))
        self.preview_queue = PreviewQueue(self.preview_slots)
        self.students = {}
        self.exam_state = "idle"
        self.exam_data = {}
        self.active_language = None
        self.exam_started_at = None
        self.exam_paused_at = None
        self.exam_ended_at = None
        self.exam_total_paused_secs = 0.0
        self.extra_seconds = {}
        self.student_cutoffs = {}
        self.student_final_elapsed = {}
        self.queued_cutoffs = set()
        self.last_running_at = None
        self.auto_pause_on_restart = os.getenv("EXAMIDE_AUTO_PAUSE_ON_RESTART") == "1"
        self.pending_close = False
        self.save_grace = max(0, min(60, int(os.getenv("EXAMIDE_SAVE_GRACE_SECONDS", "15"))))
        self.question_cache = {}
        self.status_question_cache = {}
        self.stop = threading.Event()
        self.workers = []
        self.backup_directory = os.getenv("EXAMIDE_BACKUP_DIR", "")
        self.last_backup_at = None

    def initialize(self):
        with self.lock:
            tm.init_db()
            self.restore()
            if self.auto_pause_on_restart and self.exam_state == "running" and self.remaining_seconds() >= 0:
                checkpoint = self.last_running_at or datetime.now(timezone.utc)
                if checkpoint and checkpoint < self.deadline():
                    self.capture_student_cutoffs(checkpoint)
                    self.set_exam_state("paused", changed_at=checkpoint)

    def launch_workers(self):
        with self.lock:
            if not self.workers:
                self.sandbox.start()
                capacity = max(1, int(os.getenv("EXAMIDE_EXECUTION_SLOTS", "4")))
                count = max(1, min(capacity, int(os.getenv("EXAMIDE_GRADING_WORKERS", str(capacity)))))
                for _ in range(count):
                    worker = threading.Thread(target=self.process_grades, daemon=True)
                    self.workers.append(worker)
                    worker.start()
                if self.backup_directory:
                    thread = threading.Thread(target=self.backup_during_exam, daemon=True)
                    self.workers.append(thread)
                    thread.start()
                atexit.register(self.shutdown)

    def backup_during_exam(self):
        while not self.stop.wait(60):
            with self.lock:
                active = self.exam_state in {"running", "paused"} or self.pending_close
            if active:
                try:
                    self.last_backup_at = tm.backup_database(self.backup_directory)
                except (sqlite3.Error, OSError):
                    logging.exception("Could not back up the exam database")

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
            self.pending_close = bool(saved.get("pending_close"))
            self.last_running_at = datetime.fromisoformat(saved["last_running_at"]) if saved.get("last_running_at") else None
            clock_rows = tm.load_exam_clock(self.exam_id) if saved else []
            self.extra_seconds = {row["student_no"]: row["extra_seconds"] for row in clock_rows if row["extra_seconds"]}
            self.student_cutoffs = {row["student_no"]: datetime.fromisoformat(row["closed_at"])
                                    for row in clock_rows if row["closed_at"]}
            self.student_final_elapsed = {row["student_no"]: row["closed_elapsed"]
                                          for row in clock_rows if row["closed_elapsed"] is not None}
            self.queued_cutoffs.clear()
            self.question_cache.clear()
            self.status_question_cache.clear()
            self.students = {row["student_no"]: {
                "no": row["student_no"], "ad": row["ad"], "soyad": row["soyad"],
                "bolum": row["bolum"], "sinif": row["sinif"], "ip": row["ip"],
                "question": row["current_q"], "timestamp": row["last_seen"],
            } for row in tm.load_all_students(self.exam_id)} if saved else {}

    def add_student(self, student_id, data, ip=None):
        with self.lock:
            tm.save_student(self.exam_id, ip or "", student_id, data["ad"], data["soyad"], data["bolum"],
                            data["sinif"], data.get("question", 1), data["timestamp"])
            self.students[student_id] = {**data, "no": student_id, "ip": ip}
            if self.exam_state in {"running", "paused"}:
                tm.add_participant(self.exam_id, student_id)
                self.students[student_id]["participant_in"] = self.exam_id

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
                if current["ip"] != ip and self.exam_state in {"running", "paused"}:
                    tm.record_event(self.exam_id, student_id, None, "ip_change")
                tm.update_student_last_seen(self.exam_id, student_id, now.isoformat(), ip)
                current.update(timestamp=now.isoformat(), ip=ip)
            if self.exam_state in {"running", "paused"} and current.get("participant_in") != self.exam_id:
                tm.add_participant(self.exam_id, student_id)
                current["participant_in"] = self.exam_id

    def visit_question(self, student, question):
        with self.lock:
            data = self.students.get(student)
            if data and data["question"] != question:
                tm.update_student_question(self.exam_id, student, question, data["timestamp"])
                data["question"] = question

    def start_exam(self, exam, language):
        exam = {**exam, "language": language, "exam_id": exam.get("exam_id", "exam_001")}
        validate_exam(exam, language)
        self.check_references(exam, language)
        exam["_variant_seed"] = secrets.token_hex(32)
        with self.lock:
            self.refresh_state()
            if self.pending_close:
                raise ValueError("Önceki sınavın son kayıtları alınıyor. Birkaç saniye sonra tekrar deneyin.")
            if self.exam_state in {"running", "paused"}:
                raise ValueError("An exam is already active")
            if self.exam_state == "ended" and self.exam_id == exam["exam_id"]:
                raise ValueError("Use a new exam ID for each sitting")
            now = datetime.now(timezone.utc)
            try:
                tm.save_exam_session(exam["exam_id"], "running", language, json.dumps(exam),
                                     now, None, 0, new_exam=True, changed_at=now,
                                     review_thresholds=default_thresholds())
            except sqlite3.IntegrityError as exc:
                raise ValueError("Use a new exam ID for each sitting") from exc
            self.exam_state = "running"
            self.exam_data = exam
            self.active_language = language
            self.exam_started_at = now
            self.exam_paused_at = None
            self.exam_ended_at = None
            self.exam_total_paused_secs = 0
            self.extra_seconds.clear()
            self.student_cutoffs.clear()
            self.student_final_elapsed.clear()
            self.queued_cutoffs.clear()
            self.last_running_at = now
            self.students.clear()
            self.question_cache.clear()
            self.status_question_cache.clear()

    def check_references(self, exam, language, only=None):
        # Dry-run one generated input per authored reference before starting the clock.
        sample = {"questions": {key: {field: value for field, value in question.items()
                                      if field not in {"hidden_case_count", "shuffle_tests"}}
                                for key, question in exam["questions"].items()}}
        for key, question in questions_for(sample, "dry-run", exam.get("exam_id", "exam_001")).items():
            if only is not None and key != only:
                continue
            if "reference_solution" in question:
                cases = question.get("test-cases", [])
                case = next((case for case in cases if needs_reference(case)), next(iter(cases), None))
                if case is not None:
                    resolve_cases(self.sandbox, exam.get("exam_id", "exam_001"), key, language, question,
                                  [{"input": case["input"]}])

    def set_exam_state(self, state, *, changed_at=None):
        with self.lock:
            allowed = {"running": {"paused", "ended"}, "paused": {"running", "ended"}}
            if state not in allowed.get(self.exam_state, ()):
                raise ValueError("Invalid exam transition")
            now = changed_at or datetime.now(timezone.utc)
            paused_at = self.exam_paused_at
            total_paused = self.exam_total_paused_secs
            pending_close = state == "ended"
            if state == "paused":
                paused_at = now
            elif paused_at:
                if pending_close:
                    now = paused_at
                else:
                    total_paused += (now - paused_at).total_seconds()
                paused_at = None
            tm.save_exam_session(
                self.exam_id, state, self.active_language, json.dumps(self.exam_data),
                self.exam_started_at, paused_at, total_paused, changed_at=now,
                pending_close=pending_close,
            )
            self.exam_state = state
            self.exam_paused_at = paused_at
            self.exam_ended_at = now if state == "ended" else None
            self.exam_total_paused_secs = total_paused
            self.pending_close = pending_close
            self.last_running_at = now if state == "running" else None
            self.finalize_close(datetime.now(timezone.utc))

    def extend_time(self, exam_id, student, seconds):
        with self.lock:
            self.refresh_state()
            if exam_id != self.exam_id or self.exam_state not in {"running", "paused"}:
                raise ValueError("Etkin sınav oturumu değişti veya kapandı.")
            if student is not None:
                if not tm.roster_student(exam_id, student):
                    raise LookupError("Öğrenci sınav listesinde bulunamadı.")
                if self.student_state(student) == "ended" or tm.grade_result(exam_id, student) is not None:
                    raise ValueError("Öğrencinin süresi doldu veya cevapları teslim edildi.")
            key = student or ""
            totals = {**self.extra_seconds, key: self.extra_seconds.get(key, 0) + seconds}
            latest_budget = duration_seconds(self.exam_data["time"]) + totals.get("", 0) + max(
                (amount for target, amount in totals.items() if target), default=0,
            )
            if latest_budget > 86400:
                raise ValueError("Toplam sınav süresi 24 saati aşamaz.")
            tm.extend_exam_clock(self.exam_id, student, seconds)
            self.extra_seconds = totals
            return totals[key]

    def budget(self, student=None):
        if student is None:
            individual = max((seconds for target, seconds in self.extra_seconds.items() if target), default=0)
        else:
            individual = self.extra_seconds.get(student, 0) if student else 0
        return duration_seconds(self.exam_data["time"]) + self.extra_seconds.get("", 0) + individual

    def student_state(self, student):
        if student is not None and self.exam_state in {"running", "paused"} and (
            student in self.student_cutoffs or self.remaining_seconds(student) == 0
        ):
            return "ended"
        return self.exam_state

    def save_cutoff(self, student):
        if student in self.student_cutoffs:
            return self.student_cutoffs[student]
        cutoff = self.exam_paused_at or (self.exam_ended_at if self.pending_close else None)
        return min(cutoff, self.deadline(student)) if cutoff and self.remaining_seconds(student) >= 0 else cutoff

    def capture_student_cutoffs(self, now):
        if not any(target for target in self.extra_seconds):
            return
        standard_deadline = self.deadline("")
        if now < standard_deadline:
            return
        latest = self.deadline()
        cutoffs = {}
        for student in self.students:
            if student not in self.student_cutoffs:
                deadline = standard_deadline + timedelta(seconds=self.extra_seconds.get(student, 0))
                if deadline < latest and deadline <= now:
                    cutoffs[student] = (deadline, self.budget(student))
        if cutoffs:
            tm.save_student_cutoffs(self.exam_id, cutoffs)
            for student, (deadline, elapsed) in cutoffs.items():
                self.student_cutoffs[student] = deadline
                self.student_final_elapsed[student] = elapsed

    def draft_submissions(self, students):
        submissions = []
        for student in students:
            if tm.grade_result(self.exam_id, student) is None:
                snapshots = self.student_codes(student)
                submissions.append((student, self.grade_work(
                    student, {key: value["code"] for key, value in snapshots.items()},
                )))
        return submissions

    def finalize_student_cutoffs(self, now):
        ready = {student for student, cutoff in self.student_cutoffs.items()
                 if student not in self.queued_cutoffs and now >= cutoff + timedelta(seconds=self.save_grace)}
        if ready:
            tm.queue_draft_grades(self.exam_id, self.draft_submissions(sorted(ready)))
            self.queued_cutoffs.update(ready)

    def finalize_close(self, now):
        if not self.pending_close or now < self.exam_ended_at + timedelta(seconds=self.save_grace):
            return
        submissions = self.draft_submissions(tm.participants(self.exam_id))
        tm.save_exam_session(
            self.exam_id, "ended", self.active_language, json.dumps(self.exam_data),
            self.exam_started_at, None, self.exam_total_paused_secs, submissions=submissions,
            changed_at=self.exam_ended_at,
        )
        self.pending_close = False

    def elapsed_seconds(self, student=None):
        if student in self.student_final_elapsed:
            return self.student_final_elapsed[student]
        if not self.exam_started_at:
            return 0
        stop_at = self.student_cutoffs.get(student) or self.exam_ended_at or self.exam_paused_at or datetime.now(timezone.utc)
        elapsed = (stop_at - self.exam_started_at).total_seconds() - self.exam_total_paused_secs
        try:
            return min(self.budget(student), max(0, elapsed))
        except (ValueError, KeyError):
            return 0

    def remaining_seconds(self, student=None):
        if not self.exam_started_at:
            return -1
        if self.exam_state == "ended" or student in self.student_cutoffs:
            return 0
        try:
            total = self.budget(student)
        except (ValueError, KeyError):
            return -1
        return max(0, total - self.elapsed_seconds(student))

    def deadline(self, student=None):
        return self.exam_started_at + timedelta(
            seconds=self.budget(student) + self.exam_total_paused_secs,
        )

    def refresh_state(self):
        with self.lock:
            now = datetime.now(timezone.utc)
            if self.exam_state == "running" and self.remaining_seconds() >= 0:
                self.capture_student_cutoffs(now)
                deadline = self.deadline()
                if now >= deadline:
                    self.set_exam_state("ended", changed_at=deadline)
                elif self.auto_pause_on_restart and (
                    not self.last_running_at or (now - self.last_running_at).total_seconds() >= CLOCK_CHECKPOINT_SECONDS
                ):
                    tm.mark_exam_running(self.exam_id, now)
                    self.last_running_at = now
            self.finalize_student_cutoffs(now)
            self.finalize_close(now)

    def student_questions(self, student):
        if student in self.question_cache:
            return self.question_cache[student]
        seed = self.exam_data.get("_variant_seed", self.exam_id)
        try:
            questions = tm.variant_assignment(self.exam_id, student)
            if questions is None:
                questions = questions_for(self.exam_data, student, seed)
                if self.exam_state != "idle":
                    if self.exam_data.get("shuffle_questions"):
                        order = list(questions)
                        random.Random(f"{seed}:{student}").shuffle(order)
                        questions = {key: questions[key] for key in order}
                    questions = tm.save_variant_assignment(self.exam_id, student, questions)
        except (ValueError, KeyError, TypeError) as exc:
            raise InvalidQuestion("A question variant could not be resolved") from exc
        self.question_cache[student] = questions
        return questions

    def student_question_keys(self, student):
        if self.exam_data.get("question_pools"):
            return self.student_questions(student)
        return self.exam_data.get("questions", {})

    def student_codes(self, student):
        codes = tm.load_student_codes(student, self.exam_id)
        if self.exam_data.get("question_pools"):
            assigned = {"q" + key for key in self.student_question_keys(student)}
            return {key: code for key, code in codes.items() if key in assigned}
        return codes

    def status_questions(self, student):
        if student in self.status_question_cache:
            return self.status_question_cache[student]
        exam = self.exam_data
        source = self.student_questions(student) if student else exam.get("questions", {})
        order = list(source)
        questions = {}
        fields = ("title", "description", "function_name", "parameters", "return_type", "difficulty",
                  "run-time-limit", "points", "starter_code", "starter-code")
        for key, question in source.items():
            tests = question.get("test-cases", [])
            questions[key] = {field: question[field] for field in fields if field in question}
            examples = [{field: case[field] for field in ("input", "expected", "output", "visible") if field in case}
                        for case in public_cases(tests)]
            questions[key].update({"test-cases": examples, "total_tests": len(tests),
                                   "memory-limit": question.get("memory-limit", DEFAULT_RUN_MEMORY)})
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
        details = {"questions": questions, "question_order": order}
        self.status_question_cache[student] = details
        return details

    def get_exam_status(self, student=None, *, details=True):
        with self.lock:
            self.refresh_state()
            exam = self.exam_data
            meta = {key: exam[key] for key in ("name", "description", "time") if key in exam}
            if exam:
                meta.update(exam_id=self.exam_id, language=self.active_language)
            research = bool(exam.get("research_opt_in") and len(os.getenv("EXAMIDE_RESEARCH_KEY", "")) >= 32)
            remaining = self.remaining_seconds(student)
            state = self.student_state(student)
            save_cutoff = self.save_cutoff(student)
            submitted = student is not None and tm.grade_result(self.exam_id, student) is not None
            now = datetime.now(timezone.utc)
            return {
                "state": state, "remaining_seconds": remaining,
                "elapsed_seconds": self.elapsed_seconds(student),
                "started_at": self.exam_started_at.isoformat() if self.exam_started_at else None,
                "exam": meta,
                "server_time": now.timestamp(),
                "deadline": self.deadline(student).timestamp() if state == "running" and remaining >= 0 else None,
                "pending_close": self.pending_close if student is None else bool(
                    state == "ended" and not submitted and save_cutoff
                    and now < save_cutoff + timedelta(seconds=self.save_grace)
                ),
                "extra_seconds": self.extra_seconds.get("", 0) + self.extra_seconds.get(student, 0),
                **(self.status_questions(student) if details else {}),
                "resources": {key: item["title"] for key, item in exam.get("resources", {}).items()},
                "research_opt_in": research,
                "integrity_disclosure": exam.get("integrity_disclosure"),
                "research_disclosure": exam.get("research_disclosure") if research else None,
                "research_consent": bool(research and student and tm.has_consent(self.exam_id, student)),
                "submitted": submitted,
            }

    def grade_work(self, student, answers):
        work = {
            "answers": answers, "language": self.active_language, "exam_id": self.exam_id,
            "submitted_at": datetime.now(timezone.utc).isoformat(),
        }
        try:
            work["questions"] = self.student_questions(student)
        except InvalidQuestion as error:
            work["configuration_error"] = str(error)
        return work

    def queue_submission(self, student, answers, *, edit_events=()):
        return tm.save_submission(self.exam_id, student, self.grade_work(student, answers), edit_events=edit_events)

    def grade_submission(self, student, work):
        started = time.perf_counter()
        grading_started_at = datetime.now(timezone.utc).isoformat()
        try:
            if "configuration_error" in work:
                raise InvalidQuestion(work["configuration_error"])
            for key, question in work["questions"].items():
                validate_question(key, question, work["language"])
            cases_by_question = {
                key: resolve_cases(self.sandbox, work.get("exam_id", ""), key, work["language"], question,
                                   question.get("test-cases", []))
                for key, question in work["questions"].items()
            }
        except InvalidQuestion as error:
            return {
                "student_id": student, "submitted_at": work["submitted_at"], "grading": "needs_review",
                "grading_started_at": grading_started_at, "graded_at": datetime.now(timezone.utc).isoformat(),
                "grading_seconds": round(time.perf_counter() - started, 3),
                "grading_error": str(error),
                "questions": [{"question_id": key, "code": code} for key, code in work["answers"].items()],
            }
        questions = []
        for key, question in work["questions"].items():
            question_id = f"q{key}"
            code = work["answers"].get(question_id, "")
            cases = cases_by_question[key]
            scoring = question.get("scoring", "proportional")
            if scoring == "manual":
                tests = []
            elif code.strip():
                tests = self.sandbox.grade(code, work["language"], question, cases, final=True)
            else:
                tests = [{"passed": False, "status": "unanswered"} for _ in cases]
            for index, (case, verdict) in enumerate(zip(cases, tests)):
                verdict["case_index"] = case.get("_case_index", index)
            points = question.get("points", 0)
            total_weight = sum(case.get("weight", 1) for case in cases)
            passed_weight = sum(case.get("weight", 1) for case, test in zip(cases, tests) if test["passed"])
            score = None
            if scoring == "all_or_nothing":
                score = points if tests and all(test["passed"] for test in tests) else 0
            elif scoring != "manual":
                score = round(points * passed_weight / total_weight, 4) if total_weight else 0
            questions.append({
                "question_id": question_id, "code": code, "tests": tests, "max_points": points,
                "score": score,
            })
        result = {
            "student_id": student, "submitted_at": work["submitted_at"], "questions": questions,
            "grading_started_at": grading_started_at,
            "graded_at": datetime.now(timezone.utc).isoformat(),
            "grading_seconds": round(time.perf_counter() - started, 3),
            "grading_version": work.get("grading_version", 0),
            "total_tests": sum(len(q["tests"]) for q in questions),
            "passed_tests": sum(test["passed"] for q in questions for test in q["tests"]),
            "max_points": sum(q["max_points"] for q in questions),
        }
        if any(q["score"] is None for q in questions):
            result.update(grading="needs_review", grading_error="Elle puanlanacak sorular var.")
        else:
            result["score"] = round(sum(q["score"] for q in questions), 4)
        return result

    def process_grades(self):
        while not self.stop.is_set():
            try:
                self.refresh_state()
                job = tm.next_grade()
                if job is None:
                    self.stop.wait(0.5)
                    continue
                exam, student, work, token = job
                completed = threading.Event()

                def renew_claim():
                    while not completed.wait(tm.GRADE_CLAIM_SECONDS / 4):
                        try:
                            if not tm.renew_grade_claim(exam, student, token):
                                break
                        except sqlite3.Error:
                            logging.exception("Could not renew a grading lease")

                renewal = threading.Thread(target=renew_claim, daemon=True)
                renewal.start()
                try:
                    result = self.grade_submission(student, work)
                    tm.finish_grade(exam, student, result, token)
                except Exception:
                    logging.exception("Grading failed for a queued submission")
                    tm.delay_grade(exam, student, token)
                finally:
                    completed.set()
                    renewal.join()
            except Exception:
                logging.exception("Exam background worker failed")
                self.stop.wait(2)

    def shutdown(self):
        self.stop.set()
        self.sandbox.close()


pool_manager = ExamManager()
