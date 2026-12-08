import csv
import io
import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch
from zipfile import ZipFile

from backend import create_app, timemachine as tm
from backend.execution_pool import ExamManager, pool_manager
from backend.process_review import pseudonym, review_flags
from backend.sandbox import OutputLimitExceeded, Sandbox, SandboxUnavailable, compare_output, container_config, parse_results
from backend.variants import questions_for


EXAM = {
    "exam_id": "proposal_test",
    "time": 30,
    "name": "Synthetic exam",
    "shuffle_questions": True,
    "research_opt_in": True,
    "questions": {
        "1": {
            "description": "Add ${offset}.", "function_name": "add_offset", "points": 40,
            "variables": {"offset": [2, 9]},
            "test-cases": [
                {"input": [1], "expected": "${result}", "variables": {"result": {"add": [1, "offset"]}}},
                {"input": ["${offset}"], "expected": "${offset}"},
                {"input": [3], "expected": "PRIVATE_EXPECTED_529"},
            ],
        },
        "2": {"points": 60, "test-cases": [{"input": "hello", "expected": "hello"}]},
    },
}


def unsafe_variant_exam():
    exam = deepcopy(EXAM)
    exam["questions"]["1"]["variables"] = {"offset": [1, 1_000_000]}
    exam["questions"]["1"]["test-cases"] = [{
        "input": ["${offset}"], "expected": "${result}",
        "variables": {"result": {"multiply": ["offset", 1357]}},
    }]
    return exam


class ExamFlow(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.database = Path(directory) / "exam.db"
        self.enterContext(patch.object(tm, "DB_PATH", str(self.database)))
        self.enterContext(patch.dict("os.environ", {"EXAMIDE_RESEARCH_KEY": "x" * 32}))
        self.app = create_app(start_workers=False)
        self.app.config.update(TESTING=True, ADMIN_LOGIN_TOKEN="synthetic-token")
        self.admin = self.app.test_client()
        self.admin.get("/login?token=synthetic-token", follow_redirects=True)
        self.csrf = {"X-CSRF-Token": self.admin.get_cookie("csrf_token").value}
        self.student = self.app.test_client()
        self.student.post("/login", data={
            "ogrenci_no": "12345", "ad": "Synthetic", "soyad": "Student", "bolum": "CS", "sinif": "1",
        })

    def admin_post(self, path, payload=None):
        return self.admin.post("/api/admin/" + path, json=payload, headers=self.csrf)

    def start(self):
        response = self.admin_post("start_exam", {"exam_data": EXAM, "language": "python"})
        self.assertEqual(response.status_code, 200, response.get_json())

    def save(self, answers):
        return self.student.post("/api/client/save_code", json={
            "exam_id": EXAM["exam_id"],
            "answers": [{"question_id": key, "code": code} for key, code in answers.items()],
        })

    def test_acl_and_csrf(self):
        self.assertEqual(self.student.get("/api/admin/students").status_code, 403)
        self.assertEqual(self.admin.post("/api/admin/start_exam", json={}).status_code, 403)
        self.assertEqual(self.student.post("/api/client/save_code", json=[]).status_code, 400)

    def test_exam_rejects_malformed_question_fields_before_start(self):
        for field, value in (
            ("parameters", {"n": "int"}), ("parameters", [{"name": "invalid name", "type": "int"}]),
            ("parameters", [{"name": "values", "type": "int["}]),
            ("return_type", ["int"]), ("starter_code", {"cpp": 7}), ("starter-code", False),
        ):
            with self.subTest(field=field, value=value):
                definition = deepcopy(EXAM)
                definition["questions"]["1"][field] = value
                response = self.admin_post("start_exam", {"exam_data": definition, "language": "cpp"})
                self.assertEqual(response.status_code, 400)
                self.assertIn("Question 1", response.json["error"])
                self.assertIn(field, response.json["error"])
                self.assertEqual(pool_manager.exam_state, "idle")

    def test_server_supplies_starter_and_preserves_explicit_override(self):
        definition = deepcopy(EXAM)
        definition["questions"]["1"].update(
            parameters=[{"name": "values", "type": "int[]"}], return_type="string",
        )
        definition["questions"]["2"]["starter-code"] = {"cpp": ""}
        response = self.admin_post("start_exam", {"exam_data": definition, "language": "cpp"})
        self.assertEqual(response.status_code, 200)
        questions = self.student.get("/api/client/exam/status").json["questions"]
        self.assertIn("std::string add_offset(std::vector<int> values)", questions["1"]["starter_code"])
        self.assertEqual(questions["2"]["starter-code"]["cpp"], "")

    def test_status_polls_do_not_revalidate_or_expose_private_tests(self):
        self.start()
        with patch("backend.variants.json", wraps=json) as variant_json:
            for _ in range(3):
                status = self.student.get("/api/client/exam/status")
                self.assertEqual(status.status_code, 200)
                question = status.json["questions"]["1"]
                self.assertEqual(len(question["test-cases"]), 2)
                self.assertEqual(question["total_tests"], 3)
                self.assertNotIn("PRIVATE_EXPECTED_529", status.get_data(as_text=True))
                self.assertIn("def add_offset", question["starter_code"])
            self.assertFalse(any(call.kwargs.get("allow_nan") is False
                                 for call in variant_json.dumps.call_args_list))

    def test_cpp_import_rejects_bad_declarations_but_accepts_template_commas(self):
        for malformed in ("int, string", "std::vector<>", "std::vector<int,>", "int?", "int[2]"):
            with self.subTest(malformed=malformed):
                definition = deepcopy(EXAM)
                question = definition["questions"]["1"]
                question["return_type"] = malformed
                response = self.admin_post("start_exam", {"exam_data": definition, "language": "cpp"})
                self.assertEqual(response.status_code, 400)
                self.assertIn("Question 1: invalid return_type", response.json["error"])
        question["return_type"] = "int"
        question["parameters"] = [{"name": "values", "type": "int, string"}]
        response = self.admin_post("start_exam", {"exam_data": definition, "language": "cpp"})
        self.assertEqual(response.status_code, 400)
        self.assertIn("parameters.type", response.json["error"])
        question["parameters"][0]["type"] = "std::pair<int, std::vector<int>>"
        response = self.admin_post("start_exam", {"exam_data": definition, "language": "cpp"})
        self.assertEqual(response.status_code, 200)

    def test_exam_rejects_variant_that_passes_only_for_some_draws(self):
        definition = unsafe_variant_exam()
        questions_for(definition, "validation", "validation")
        response = self.admin.post("/api/admin/start_exam", data=json.dumps({"exam_data": definition, "language": "python"}),
                                   content_type="application/json", headers=self.csrf)
        self.assertEqual(response.status_code, 400)
        self.assertIn("Question 1", response.json["error"])
        self.assertIn("out-of-range", response.json["error"])
        self.assertEqual(pool_manager.exam_state, "idle")

    def test_legacy_variant_error_does_not_block_ending_or_discard_drafts(self):
        definition = {**unsafe_variant_exam(), "_variant_seed": "4"}
        exam_id = definition["exam_id"]
        tm.save_exam_session(exam_id, "running", "python", json.dumps(definition),
                             datetime.now(timezone.utc), None, 0, new_exam=True)
        pool_manager.restore()
        self.assertEqual(self.save({"q1": "keep my answer"}).status_code, 200)
        self.assertEqual(self.student.get("/api/client/exam/status").status_code, 409)
        self.assertEqual(self.admin_post("end_exam").status_code, 200)
        self.assertEqual(tm.load_exam_session()["state"], "ended")
        queued_exam, student, work = tm.next_grade()
        self.assertEqual(queued_exam, exam_id)
        result = pool_manager.grade_submission(student, work)
        self.assertEqual(result["grading"], "needs_review")
        self.assertEqual(result["questions"], [{"question_id": "q1", "code": "keep my answer"}])

    def test_invalid_legacy_grade_is_retained_for_review(self):
        self.start()
        exam, student = EXAM["exam_id"], "12345"
        work = pool_manager.grade_work(student, {"q1": "student draft"})
        work["questions"]["1"] = {**work["questions"]["1"], "parameters": {"n": "int"}}
        tm.save_submission(exam, student, work)
        with patch.object(pool_manager.sandbox, "grade") as grade:
            result = pool_manager.grade_submission(student, work)
            grade.assert_not_called()
        tm.finish_grade(exam, student, result)
        self.assertEqual(tm.grade_result(exam, student)["grading"], "needs_review")
        self.assertIn("Question 1", result["grading_error"])
        self.assertEqual(result["questions"][0]["code"], "student draft")
        self.assertIsNone(tm.next_grade())
        with closing(sqlite3.connect(self.database)) as conn:
            stored = conn.execute("SELECT work FROM grade_jobs").fetchone()[0]
        self.assertEqual(json.loads(stored)["answers"], {"q1": "student draft"})

    def test_temporary_runner_failure_leaves_the_same_job_retryable(self):
        self.start()
        exam_id, student = EXAM["exam_id"], "12345"
        pool_manager.queue_submission(student, {"q1": "student draft"})
        manager = ExamManager()
        manager.restore()
        delay = tm.delay_grade

        def delay_then_stop(exam, student_no):
            delay(exam, student_no)
            manager.stop.set()

        with (patch.object(manager.sandbox, "grade", side_effect=SandboxUnavailable("unavailable")),
              patch.object(tm, "delay_grade", side_effect=delay_then_stop), self.assertLogs(level="ERROR")):
            manager.process_grades()
        self.assertEqual(tm.grade_result(exam_id, student), {})
        self.assertIsNone(tm.next_grade())
        with closing(sqlite3.connect(self.database)) as conn, conn:
            conn.execute("UPDATE grade_jobs SET retry_after = 0")
        self.assertEqual(tm.next_grade()[2]["answers"], {"q1": "student draft"})

    def test_recovery_keeps_deletion_pause_and_variant(self):
        self.start()
        initial = self.student.get("/api/client/exam/status").get_json()
        self.assertNotIn("PRIVATE_EXPECTED", json.dumps(initial))
        self.assertEqual(self.save({"q1": "old", "q2": "second"}).status_code, 200)
        self.assertEqual(self.save({"q1": ""}).status_code, 200)
        response = self.admin_post("pause_exam")
        self.assertEqual(response.status_code, 200)
        remaining = pool_manager.remaining_seconds()
        create_app(start_workers=False)
        restored = self.student.get("/api/client/exam/status").get_json()
        self.assertEqual(restored["state"], "paused")
        self.assertEqual(restored["remaining_seconds"], remaining)
        self.assertEqual(restored["question_order"], initial["question_order"])
        self.assertEqual(restored["questions"], initial["questions"])
        self.assertEqual(self.student.get("/api/client/my_codes").json["q1"]["code"], "")
        self.assertEqual(self.save({"q1": "blocked"}).status_code, 403)
        self.assertEqual(self.admin_post("resume_exam").status_code, 200)
        with closing(sqlite3.connect(self.database)) as con:
            self.assertEqual(con.execute("PRAGMA journal_mode").fetchone()[0], "wal")
        with patch.dict("os.environ", {"EXAMIDE_SQLITE_SYNC": "NORMAL"}):
            with closing(tm._get_conn()) as conn:
                self.assertEqual(conn.execute("PRAGMA synchronous").fetchone()[0], 1)

    def test_public_preview_and_idempotent_private_grading(self):
        self.start()
        grade = self.enterContext(patch.object(pool_manager.sandbox, "grade", return_value=[
            {"passed": True, "expected": "PRIVATE_EXPECTED_529"},
        ]))
        response = self.student.post("/api/client/test", json={"code": "pass", "question_id": "q1"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(grade.call_args.args[3]), 2)
        self.assertNotIn("PRIVATE_EXPECTED", json.dumps(grade.call_args.args[3]))
        payload = {"exam_id": EXAM["exam_id"], "language": "cpp", "student_id": "other",
                   "questions": [{"question_id": "q1", "code": "original"}]}
        self.assertEqual(self.student.post("/api/client/submit", json=payload).status_code, 202)
        payload["questions"][0]["code"] = "replacement"
        self.assertEqual(self.student.post("/api/client/submit", json=payload).status_code, 200)
        exam_id, student, work = tm.next_grade()
        self.assertEqual((exam_id, student, work["language"]), (EXAM["exam_id"], "12345", "python"))
        self.assertEqual(work["answers"]["q1"], "original")
        tm.finish_grade(exam_id, student, pool_manager.grade_submission(student, work))
        response = self.student.post("/api/client/submit", json=payload)
        self.assertEqual(response.json, {"message": "Submitted successfully", "grading": "complete"})
        results = self.admin.get(f"/api/admin/exam/{exam_id}/results").json
        self.assertEqual(results[0]["score"], 40)
        self.assertEqual(self.save({"q1": "late"}).status_code, 403)

    def test_submission_rolls_back_drafts_and_history_then_retries_once(self):
        self.start()
        self.assertEqual(self.save({"q1": "previous", "q2": "other draft"}).status_code, 200)
        with closing(sqlite3.connect(self.database)) as conn:
            conn.execute("""
                CREATE TRIGGER reject_test_grade BEFORE INSERT ON grade_jobs
                BEGIN SELECT RAISE(ABORT, 'test failure'); END
            """)
        payload = {"exam_id": EXAM["exam_id"], "questions": [{"question_id": "q1", "code": "final"}]}
        with self.assertLogs(self.app.logger.name, level="ERROR"):
            failed = self.student.post("/api/client/submit", json=payload)
        self.assertEqual(failed.status_code, 503)
        self.assertIsNone(tm.grade_result(EXAM["exam_id"], "12345"))
        self.assertEqual(tm.load_student_codes("12345")["q1"]["code"], "previous")
        self.assertEqual([r["kind"] for r in tm.process_history(EXAM["exam_id"], "12345")],
                         ["autosave", "autosave"])
        with closing(sqlite3.connect(self.database)) as conn:
            conn.execute("DROP TRIGGER reject_test_grade")
        self.assertEqual(self.student.post("/api/client/submit", json=payload).status_code, 202)
        payload["questions"][0]["code"] = "ignored"
        self.assertEqual(self.student.post("/api/client/submit", json=payload).status_code, 200)
        self.assertEqual(tm.next_grade()[2]["answers"], {"q1": "final", "q2": "other draft"})
        self.assertEqual([r["kind"] for r in tm.process_history(EXAM["exam_id"], "12345")],
                         ["autosave", "autosave", "submit"])

    def test_end_freezes_disconnected_student_and_exports_only_consenting(self):
        self.start()
        self.save({"q1": "consented source"})
        self.student.post("/api/client/research_consent", json={"exam_id": EXAM["exam_id"], "consent": True})
        tm.add_participant(EXAM["exam_id"], "98765")
        tm.save_snapshots(EXAM["exam_id"], "98765", {"q1": "leave out"}, "python", "autosave")
        self.assertEqual(self.admin_post("end_exam").status_code, 200)
        restarted = ExamManager()
        restarted.initialize()
        self.assertEqual(restarted.exam_state, "ended")
        self.assertEqual(tm.results_for(EXAM["exam_id"]), {"12345": None, "98765": None})
        result = self.admin.get("/api/admin/exam/proposal_test/progsnap2")
        self.assertEqual(result.status_code, 200)
        with ZipFile(io.BytesIO(result.data)) as archive:
            events = list(csv.DictReader(io.StringIO(archive.read("MainTable.csv").decode())))
            self.assertEqual(len(events), 1)
            self.assertEqual(events[0]["EditType"], "GenericEdit")
            self.assertEqual(events[0]["SubjectID"], pseudonym("x" * 32, EXAM["exam_id"], "12345"))
            path = f'CodeStates/{events[0]["CodeStateID"]}/submission.py'
            self.assertEqual(archive.read(path), b"consented source")
            self.assertNotIn("12345", events[0].values())

    def test_persisted_deadline_ends_exam(self):
        self.start()
        pool_manager.exam_started_at -= timedelta(hours=1)
        self.assertEqual(self.student.get("/api/client/exam/status").json["state"], "ended")

    def test_elapsed_time_stays_frozen_after_pause_early_close_and_restart(self):
        class Clock(datetime):
            instant = datetime(2026, 1, 1, tzinfo=timezone.utc)

            @classmethod
            def now(cls, tz=None):
                return cls.instant.astimezone(tz) if tz else cls.instant.replace(tzinfo=None)

        with patch("backend.execution_pool.datetime", Clock):
            self.start()
            Clock.instant += timedelta(seconds=83)
            self.assertEqual(self.admin_post("pause_exam").status_code, 200)
            Clock.instant += timedelta(seconds=45)
            pool_manager.restore()
            self.assertEqual(pool_manager.get_exam_status()["elapsed_seconds"], 83)
            self.assertEqual(self.admin_post("end_exam").status_code, 200)
            Clock.instant += timedelta(seconds=90)
            pool_manager.restore()
            status = pool_manager.get_exam_status()
            self.assertEqual((status["elapsed_seconds"], status["remaining_seconds"]), (83, 0))

    def test_second_sitting_can_start_without_full_reset(self):
        self.start()
        self.save({"q1": "first sitting"})
        self.assertEqual(self.admin_post("end_exam").status_code, 200)
        second = {**EXAM, "exam_id": "second"}
        self.assertEqual(self.admin_post("start_exam", {"exam_data": second, "language": "python"}).status_code, 200)
        self.assertEqual(self.student.get("/api/client/my_codes").json, {})
        self.assertEqual(pool_manager.get_exam_status()["exam"]["exam_id"], "second")
        self.assertIsNotNone(tm.grade_result(EXAM["exam_id"], "12345"))
        stale = self.admin.get("/api/admin/student/12345/live_code", query_string={"exam_id": EXAM["exam_id"]})
        self.assertEqual(stale.status_code, 409)
        self.assertEqual(self.admin_post("timemachine/full_reset").status_code, 409)
        self.assertEqual(self.admin_post("end_exam").status_code, 200)
        self.assertEqual(self.admin_post("timemachine/full_reset").json, {"status": "full_reset"})

    def test_full_reset_requires_fresh_login_before_the_next_sitting(self):
        self.start()
        self.assertEqual(self.admin_post("end_exam").status_code, 200)
        self.assertEqual(self.admin_post("timemachine/full_reset").status_code, 200)
        second = {**EXAM, "exam_id": "after_reset"}
        self.assertEqual(self.admin_post("start_exam", {"exam_data": second, "language": "python"}).status_code, 200)
        payload = {"exam_id": "after_reset", "questions": [{"question_id": "q1", "code": "answer"}]}
        self.assertEqual(self.student.post("/api/client/submit", json=payload).status_code, 401)
        self.assertEqual(self.student.get("/api/client/exam/status").status_code, 401)
        self.assertIsNone(tm.grade_result("after_reset", "12345"))
        self.assertEqual(self.student.post("/login", data={
            "ogrenci_no": "12345", "ad": "Synthetic", "soyad": "Student", "bolum": "CS", "sinif": "1",
        }).status_code, 302)
        self.assertIn("12345", self.admin.get("/api/admin/students").json)
        self.assertEqual(self.student.post("/api/client/submit", json=payload).status_code, 202)
        self.assertTrue(self.student.get("/api/client/exam/status").json["submitted"])

    def test_delayed_preview_does_not_replace_newer_saved_code(self):
        self.start()
        self.save({"q1": "newer edit"})
        with patch.object(pool_manager.sandbox, "grade", return_value=[]):
            response = self.student.post("/api/client/test", json={
                "code": "previous edit", "question_id": "q1", "already_saved": True,
            })
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.student.get("/api/client/my_codes").json["q1"]["code"], "newer edit")


class GraderBoundary(unittest.TestCase):
    def test_container_profiles(self):
        for phase, memory in (("run", "128m"), ("compile", "512m")):
            setup = container_config(phase)
            with self.subTest(phase=phase):
                self.assertEqual(setup["mem_limit"], memory)
                self.assertEqual(setup["memswap_limit"], memory)
                self.assertTrue(setup["read_only"])
                self.assertTrue(setup["auto_remove"])
                self.assertEqual(setup["user"], "10001:10001")
                self.assertEqual(setup["network_mode"], "none")
                self.assertEqual(setup["cap_drop"], ["ALL"])
                self.assertIn("no-new-privileges:true", setup["security_opt"])
                self.assertEqual(setup["pids_limit"], 64)
                self.assertEqual(setup["cpu_quota"], setup["cpu_period"])
                self.assertIn("noexec", setup["tmpfs"]["/tmp"])
                self.assertNotIn("volumes", setup)

    def test_grading_separates_inputs_from_expected_values(self):
        sandbox = Sandbox()
        sandbox.strategy = "warm-batch"

        def execute(language, source, inputs, **options):
            data, nonce = inputs[0]
            self.assertEqual(json.loads(data), [{"input": [3]}])
            self.assertNotIn("private-answer", source)
            result = json.dumps([{"index": 0, "status": "success", "output": "private-answer"}])
            return [(0, (nonce + "\n" + result).encode(), b"", "run")]

        with patch.object(sandbox, "execute", side_effect=execute):
            result = sandbox.grade("def answer(x): return x", "python", {"function_name": "answer"},
                                   [{"input": [3], "expected": "private-answer"}])
        self.assertTrue(result[0]["passed"])
        with patch.object(sandbox, "execute", side_effect=OutputLimitExceeded):
            result = sandbox.grade("def answer(x): return x", "python", {"function_name": "answer"},
                                   [{"input": [3], "expected": 4}])
        self.assertEqual(result[0]["error_type"], "output_limit")

    def test_frame_and_typed_comparison(self):
        good = b'nonce\n[{"index": 0, "status": "success", "output": null}]'
        self.assertIsNone(parse_results(good, "nonce", 1)[0]["output"])
        for bad in (good + b"other text", b"other\n" + good, good.replace(b'"index": 0', b'"index": true')):
            with self.assertRaises(ValueError):
                parse_results(bad, "nonce", 1)
        with self.assertRaises(ValueError):
            parse_results(good.replace(b"null", b"NaN"), "nonce", 1)
        self.assertTrue(compare_output({"list": [1.000001]}, {"list": [1.0]}))
        self.assertFalse(compare_output({"list": [1_000_000_001]}, {"list": [1_000_000_000]}))
        self.assertFalse(compare_output("1000000001", 1_000_000_000))
        self.assertFalse(compare_output(1_000_000_001.0, 1_000_000_000))
        self.assertTrue(compare_output(1_000_000_000.0, 1_000_000_000))
        self.assertFalse(compare_output(True, 1))
        self.assertTrue(compare_output('  hello\r\n', 'hello'))

    def test_review_flags_are_explainable(self):
        now = datetime.now(timezone.utc)
        def record(seconds, kind, code=None):
            return {"timestamp": (now + timedelta(seconds=seconds)).isoformat(),
                    "question_id": "q1", "kind": kind, "code": code}
        flags = review_flags([record(0, "autosave", ""), record(3, "focus_lost"),
                              record(8, "focus_returned"), record(10, "autosave", "x" * 120)])
        self.assertEqual({flag["kind"] for flag in flags},
                         {"focus_gap", "block_insertion", "writing_rate", "post_focus_insertion"})
