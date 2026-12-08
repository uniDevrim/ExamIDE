import csv
import io
import json
import sqlite3
import subprocess
import sys
import threading
import time
import tempfile
import unittest
from contextlib import closing
from copy import deepcopy
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch
from zipfile import ZipFile

import requests

from backend import create_app, timemachine as tm
from backend.driver_generator import generate_python_driver
from backend.execution_pool import ExamManager, pool_manager
from backend.grader_transport import RemoteSandbox
from backend.process_review import pseudonym, review_flags
from backend.preview_queue import PreviewQueue
from backend.recover_drafts import recover
from backend.retention import purge
from backend.sandbox import OutputLimitExceeded, Sandbox, SandboxUnavailable, compare_output, container_config, parse_results
from backend.similarity import compare_lines, fingerprints, normalize
from backend.variants import questions_for
from grader_service import create_runner, worker_exit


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


class ExamClock(datetime):
    instant = datetime(2026, 1, 1, tzinfo=timezone.utc)

    @classmethod
    def now(cls, tz=None):
        return cls.instant.astimezone(tz) if tz else cls.instant.replace(tzinfo=None)


class ExamFlow(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.database = Path(directory) / "exam.db"
        self.enterContext(patch.object(tm, "DB_PATH", str(self.database)))
        self.enterContext(patch.dict("os.environ", {"EXAMIDE_RESEARCH_KEY": "x" * 32, "SECRET_KEY": "test-key"}))
        self.enterContext(patch.object(pool_manager, "save_grace", 0))
        self.app = create_app(start_workers=False)
        self.app.config.update(TESTING=True, ADMIN_LOGIN_TOKEN="synthetic-token")
        self.admin = self.app.test_client()
        self.admin.post("/admin/login", data={"access_code": "synthetic-token"}, follow_redirects=True)
        self.csrf = {"X-CSRF-Token": self.admin.get_cookie("csrf_token").value}
        self.student = self.app.test_client()
        self.code = self.stage_roster()

    def stage_roster(self):
        response = self.admin.post("/api/admin/roster", headers=self.csrf, data={
            "roster": (io.BytesIO(b"student_no,first_name,last_name\n12345,Synthetic,Student\n"), "roster.csv"),
        })
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        return next(csv.DictReader(io.StringIO(response.get_data(as_text=True))))["access_code"]

    def login(self, code=None, client=None):
        return (client or self.student).post("/login", data={
            "ogrenci_no": "12345", "access_code": code or self.code,
        })

    def admin_post(self, path, payload=None):
        return self.admin.post("/api/admin/" + path, json=payload, headers=self.csrf)

    def start(self):
        response = self.admin_post("start_exam", {"exam_data": EXAM, "language": "python"})
        self.assertEqual(response.status_code, 200, response.get_json())
        self.assertEqual(self.login().status_code, 302)

    def save(self, answers):
        return self.student.post("/api/client/save_code", json={
            "exam_id": EXAM["exam_id"],
            "answers": [{"question_id": key, "code": code} for key, code in answers.items()],
        })

    def test_acl_and_csrf(self):
        self.assertEqual(self.student.get("/api/admin/students").status_code, 403)
        self.assertEqual(self.admin.post("/api/admin/start_exam", json={}).status_code, 403)
        self.start()
        self.assertEqual(self.student.post("/api/client/save_code", json=[]).status_code, 400)

    def test_replaced_and_revoked_student_sessions_are_rejected_after_restart(self):
        self.start()
        replacement = self.app.test_client()
        self.assertEqual(replacement.post("/login", data={
            "ogrenci_no": "12345", "access_code": self.code,
        }, environ_overrides={"REMOTE_ADDR": "192.0.2.18"}).status_code, 302)
        self.assertEqual(self.save({"q1": "old login"}).status_code, 401)
        pool_manager.restore()
        self.assertEqual(replacement.get("/api/client/my_codes").status_code, 200)
        flags = review_flags(tm.process_history(EXAM["exam_id"], "12345"))
        self.assertEqual([flag["kind"] for flag in flags], ["concurrent_login", "ip_change"])
        path = "/api/admin/student/12345/session"
        self.assertEqual(self.admin.delete(path).status_code, 403)
        self.assertEqual(self.admin.delete(path, headers=self.csrf).status_code, 204)
        self.assertEqual(replacement.get("/api/client/my_codes").status_code, 401)
        audit = self.admin.get(f"/api/admin/exam/{EXAM['exam_id']}/audit").json
        self.assertEqual([(entry["action"], entry["target"]) for entry in audit],
                         [("revoke_student_session", "12345"), ("start", None)])

    def test_admin_session_can_be_revoked_and_login_backoff_is_persisted(self):
        rival = self.app.test_client()
        self.assertEqual(rival.post("/admin/login", data={"access_code": "synthetic-token"}).status_code, 302)
        sessions = self.admin.get("/api/admin/sessions").json
        other = next(item["id"] for item in sessions if not item["current"])
        self.assertEqual(self.admin.delete("/api/admin/sessions/" + other, headers=self.csrf).status_code, 204)
        self.assertEqual(rival.get("/api/admin/students").status_code, 403)
        address = {"REMOTE_ADDR": "192.0.2.21"}
        for _ in range(5):
            response = rival.post("/admin/login", data={"access_code": "wrong"}, environ_overrides=address)
            self.assertEqual(response.status_code, 401)
        response = rival.post("/admin/login", data={"access_code": "synthetic-token"}, environ_overrides=address)
        self.assertEqual(response.status_code, 429)
        self.assertGreater(int(response.headers["Retry-After"]), 0)

    def test_document_response_uses_strict_script_policy(self):
        response = self.student.get("/login")
        self.assertIn("script-src 'self';", response.headers["Content-Security-Policy"])
        self.assertEqual(response.headers["X-Frame-Options"], "DENY")
        self.assertIn("camera=()", response.headers["Permissions-Policy"])
        self.assertIn(b'<script src="/login.js"></script>', response.data)

    def test_metrics_are_admin_only_and_include_grading_backlog(self):
        self.start()
        pool_manager.queue_submission("12345", {})
        self.assertEqual(self.student.get("/api/admin/metrics").status_code, 403)
        response = self.admin.get("/api/admin/metrics")
        self.assertEqual(response.json["grading"], {"pending": 1, "claimed": 0})
        self.assertIn("run", response.json["execution"]["pools"])

    def test_preview_overflow_is_ordered_and_restricted_to_submitting_session(self):
        self.start()
        slots = threading.BoundedSemaphore(1)
        queue = PreviewQueue(slots, maximum=2)
        seen = []

        def grade(code, *_args, **_kwargs):
            seen.append(code)
            return []

        slots.acquire()
        with (patch.object(pool_manager, "preview_slots", slots), patch.object(pool_manager, "preview_queue", queue),
              patch.object(pool_manager.sandbox, "grade", side_effect=grade)):
            try:
                def enqueue(code):
                    return self.student.post("/api/client/test", headers={"Prefer": "respond-async"},
                                             json={"question_id": "q1", "code": code})

                first = enqueue("first")
                second = enqueue("second")
                self.assertEqual((first.status_code, second.status_code), (202, 202))
                self.assertEqual(second.json["queue_position"], 2)
                self.assertEqual(enqueue("overflow").status_code, 503)
                url = "/api/client/preview/" + second.json["ticket"]
                self.assertEqual(self.admin.get(url).status_code, 404)
            finally:
                slots.release()
            for _ in range(100):
                result = self.student.get(url)
                if result.status_code != 202:
                    break
                time.sleep(0.01)
            self.assertEqual(result.status_code, 200)
            self.assertEqual(seen, ["first", "second"])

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
        self.assertEqual(self.login().status_code, 302)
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

    def test_pool_assignment_and_reference_output_survive_restart_and_do_not_leak(self):
        definition = {
            "exam_id": "pooled", "time": 30, "language": "python", "shuffle_questions": True,
            "question_pools": [["a", "b"]],
            "questions": {key: {
                "points": 100, "reference_solution": "INSTRUCTOR_SOURCE", "shuffle_tests": True,
                "hidden_case_count": 1,
                "test-cases": [
                    {"input": ["${word}", "${values}", "${amount}"], "visible": True,
                     "variables": {"word": {"type": "string", "length": 4, "alphabet": "abc"},
                                   "values": {"type": "list", "min": 2, "max": 5, "length": 3},
                                   "amount": {"type": "integer", "min": 1, "max": 9}}},
                    {"input": "private 1", "visible": False},
                    {"input": "private 2", "visible": False},
                ],
            } for key in ("a", "b")},
        }
        students = ["12345", "67890"]
        roster = "\n".join(f"{student},Synthetic,Learner" for student in students)
        imported = self.admin.post("/api/admin/roster", headers=self.csrf, data={
            "roster": (io.BytesIO(("student_no,first_name,last_name\n" + roster).encode()), "roster.csv"),
        })
        codes = {row["student_no"]: row["access_code"]
                 for row in csv.DictReader(io.StringIO(imported.get_data(as_text=True)))}
        clients = [self.student, self.app.test_client()]

        def outputs(source, _language, _question, cases, **_options):
            self.assertEqual(source, "INSTRUCTOR_SOURCE")
            self.assertTrue(all(list(case) == ["input"] for case in cases))
            return [{"status": "success", "actual": case["input"]} for case in cases]

        def grade(code, _language, _question, cases, **_options):
            self.assertEqual(code, "student answer")
            return [{"passed": case["input"] == case["expected"], "expected": case["expected"]} for case in cases]

        def verify_sitting(exam_id, access):
            definition["exam_id"] = exam_id
            self.assertEqual(self.admin_post("start_exam", {"exam_data": definition}).status_code, 200)
            for student, client in zip(students, clients):
                self.assertEqual(client.post("/login", data={
                    "ogrenci_no": student, "access_code": access[student],
                }).status_code, 302)
            for student, client in zip(students, clients):
                status = client.get("/api/client/exam/status").json
                key, = status["question_order"]
                excluded = "qb" if key == "a" else "qa"
                visible, = status["questions"][key]["test-cases"]
                word, integers, amount = visible["input"]
                self.assertEqual((len(word), len(integers)), (4, 3))
                self.assertIn(amount, range(1, 10))
                self.assertNotIn("INSTRUCTOR_SOURCE", json.dumps(status))
                self.assertNotIn("private ", json.dumps(status))
                self.assertEqual(status["questions"][key]["total_tests"], 2)
                payload = {"exam_id": exam_id, "question_id": "q" + key, "code": "student answer"}
                blocked = {**payload, "question_id": excluded}
                for path in ("test", "run"):
                    self.assertEqual(client.post("/api/client/" + path, json=blocked).json["code"],
                                     "question_not_found")
                self.assertEqual(client.post("/api/client/save_code", json=blocked).status_code, 400)
                self.assertEqual(client.post("/api/client/submit", json={"questions": [blocked]}).status_code, 400)
                before = client.post("/api/client/test", json=payload).json
                self.assertEqual(before["results"][0]["expected"], visible["input"])
                assignment = tm.variant_assignment(exam_id, student)
                pool_manager.restore()
                self.assertEqual(client.get("/api/client/exam/status").json["questions"], status["questions"])
                self.assertEqual(client.post("/api/client/test", json=payload).json, before)
                self.assertEqual(client.post("/api/client/submit", json={"questions": [payload]}).status_code, 202)
                self.assertEqual(tm.variant_assignment(exam_id, student), assignment)
                job_exam, owner, work, token = tm.next_grade()
                self.assertEqual((job_exam, owner), (exam_id, student))
                result = pool_manager.grade_submission(owner, work)
                self.assertEqual(result["score"], 100)
                tm.finish_grade(job_exam, owner, result, token)
                self.assertEqual(tm.grade_result(exam_id, student), result)
            self.assertEqual(self.admin_post("end_exam").status_code, 200)

        with patch.object(pool_manager.sandbox, "case_outputs", side_effect=outputs), \
                patch.object(pool_manager.sandbox, "grade", side_effect=grade):
            verify_sitting("pooled", codes)
            imported = self.admin.post("/api/admin/roster", headers=self.csrf, data={
                "roster": (io.BytesIO(("student_no,first_name,last_name\n" + roster).encode()), "roster.csv"),
            })
            newer_codes = {row["student_no"]: row["access_code"]
                           for row in csv.DictReader(io.StringIO(imported.get_data(as_text=True)))}
            verify_sitting("pooled_next", newer_codes)

    def test_reference_failure_remains_ungraded_and_invalid_pool_is_rejected(self):
        definition = deepcopy(EXAM)
        definition["language"] = "python"
        definition["question_pools"] = [["1", "1"]]
        definition["questions"]["2"].update(reference_solution="REFERENCE", **{
            "test-cases": [{"input": "known", "visible": True}, {"input": "failure", "visible": False}],
        })
        data = {"exam_data": definition}
        self.assertEqual(self.admin_post("start_exam", data).status_code, 400)
        del definition["question_pools"]
        definition["questions"]["2"]["variables"] = {"oversized": {"type": "string", "length": 65, "alphabet": "x"}}
        self.assertEqual(self.admin_post("start_exam", data).status_code, 400)
        del definition["questions"]["2"]["variables"]
        with patch.object(pool_manager.sandbox, "case_outputs", return_value=[{
            "status": "error", "error_type": "compilation", "error_message": "PRIVATE DIAGNOSTIC",
        }]):
            failed = self.admin_post("start_exam", data)
            self.assertEqual(failed.status_code, 400)
            self.assertNotIn("PRIVATE DIAGNOSTIC", failed.get_data(as_text=True))
        with patch.object(pool_manager.sandbox, "case_outputs", return_value=[{"status": "success", "actual": "known"}]):
            self.assertEqual(self.admin_post("start_exam", data).status_code, 200)
        work = pool_manager.grade_work("12345", {"q2": "keep this work"})
        with patch.object(pool_manager.sandbox, "case_outputs", return_value=[
            {"status": "error", "error_type": "timeout"},
        ]):
            result = pool_manager.grade_submission("12345", work)
        self.assertEqual(result["grading"], "needs_review")
        self.assertNotIn("score", result)
        self.assertIn("timeout", result["grading_error"])

    def test_regrade_after_override_preserves_original_and_exports_effective_score(self):
        self.start()
        path = f"exam/{EXAM['exam_id']}"
        self.assertEqual(self.student.post("/api/client/submit", json={
            "questions": [{"question_id": "q1", "code": "answer"}],
        }).status_code, 202)
        self.assertEqual(self.admin_post("end_exam").status_code, 200)

        def finish(expected):
            exam_id, student, work, token = tm.next_grade()
            with patch.object(pool_manager.sandbox, "grade", side_effect=
                lambda _code, _lang, _question, cases, **_: [
                    {"passed": case["expected"] == expected} for case in cases
                ],
            ):
                result = pool_manager.grade_submission(student, work)
            tm.finish_grade(exam_id, student, result, token)
            return result

        original = finish("PRIVATE_EXPECTED_529")
        self.assertEqual(original["score"], 13.3333)
        override = {"activity": "override", "question_id": "q1", "student_no": "12345",
                    "score": 32, "request_id": "override_01", "reason": "Manual review"}
        action = f"{path}/grade_adjustment"
        self.assertEqual(self.admin_post(action, override).status_code, 200)
        correction = {"activity": "regrade", "question_id": "1", "case_index": 2,
                      "correction": {"expected": "corrected"}, "request_id": "correct_01", "reason": "Correct expectation"}
        version = self.admin_post(action, correction).json["version"]
        self.assertEqual(self.admin_post(action, correction).json["version"], version)
        self.assertEqual(finish("none")["score"], 0)
        self.assertIsNone(tm.next_grade())
        self.assertEqual(self.admin.get(f"/api/admin/{path}/grade_history/12345/{version}").json, original)
        effective = self.admin.get(f"/api/admin/{path}/results").json[0]
        self.assertEqual(effective["score"], 32)
        self.assertEqual([item["activity"] for item in effective["adjustments"]], ["override", "regrade"])
        csv_response = self.admin.get(f"/api/admin/{path}/grades.csv")
        self.assertEqual(next(csv.DictReader(io.StringIO(csv_response.data.decode("utf-8-sig"))))["total"], "32.0")
        excel = self.admin.get(f"/api/admin/{path}/grades.xlsx")
        with ZipFile(io.BytesIO(excel.data)) as archive:
            sheet = archive.read("xl/worksheets/sheet1.xml")
            self.assertIn(b"<v>32.0</v>", sheet)
            self.assertIn(b"Correct expectation", sheet)

    def test_student_actions_revoke_old_code_and_reopen_preserved_draft(self):
        self.start()
        path = f"exam/{EXAM['exam_id']}/student/12345"
        self.assertEqual(self.save({"q1": "answer before force"}).status_code, 200)
        self.assertEqual(self.admin_post(f"{path}/lock").status_code, 204)
        self.assertEqual(self.login().status_code, 401)
        self.assertEqual(self.admin_post(f"{path}/unlock").status_code, 204)
        reset = self.admin_post(f"{path}/reset_code").json["access_code"]
        self.assertEqual(self.login().status_code, 401)
        self.assertEqual(self.login(reset).status_code, 302)
        self.assertEqual(self.admin_post(f"{path}/force_submit").status_code, 204)
        self.assertEqual(tm.next_grade()[2]["answers"]["q1"], "answer before force")
        status = self.admin.get("/api/admin/students").json["12345"]
        self.assertTrue(status["online"] and status["submitted"])
        self.assertEqual(self.admin_post(f"{path}/reopen", {"reason": "Review time"}).status_code, 204)
        self.assertEqual(self.student.get("/api/client/my_codes").json["q1"]["code"], "answer before force")
        self.assertEqual(self.save({"q1": "new answer"}).status_code, 200)
        self.assertEqual(self.student.post("/api/client/submit", json={"questions": []}).status_code, 202)
        self.assertEqual(tm.next_grade()[2]["answers"], {"q1": "new answer"})

    def test_retention_scrubs_only_the_eligible_sitting_and_its_backup_records(self):
        self.start()
        old = EXAM["exam_id"]
        self.assertEqual(self.save({"q1": "erase me"}).status_code, 200)
        self.assertEqual(self.admin_post("end_exam").status_code, 200)
        exam_id, student, work, token = tm.next_grade()
        tm.finish_grade(exam_id, student, {"student_id": student, "score": 30}, token)
        next_exam = {**EXAM, "exam_id": "preserve"}
        other_code = self.stage_roster()
        self.assertEqual(self.admin_post("start_exam", {"exam_data": next_exam, "language": "python"}).status_code, 200)
        self.assertEqual(self.login(other_code).status_code, 302)
        self.assertEqual(self.student.post("/api/client/save_code", json={
            "answers": [{"question_id": "q1", "code": "retain me"}],
        }).status_code, 200)
        with closing(tm._get_conn()) as conn, conn:
            conn.execute("UPDATE exam_archive SET closed_at=? WHERE exam_id=?",
                         ("2024-01-01T00:00:00+00:00", old))
        directory = self.database.parent / "backups"
        tm.backup_database(directory)
        before = purge(old, date(2024, 1, 31), backup_dir=directory)
        self.assertTrue(before["eligible"] and before["records"]["code_snapshots"])
        self.assertEqual(tm.load_student_codes(student, old)["q1"]["code"], "erase me")
        applied = purge(old, date(2024, 1, 31), backup_dir=directory, keep_grades=True, apply=True)
        self.assertEqual(applied["retained_grades"], 1)
        self.assertEqual(tm.grade_result(old, student)["score"], 30)
        self.assertEqual(tm.load_student_codes(student, old), {})
        self.assertEqual(tm.load_student_codes(student, "preserve")["q1"]["code"], "retain me")
        self.assertEqual(tm.load_exam_session()["exam_id"], "preserve")
        with closing(sqlite3.connect(next(directory.glob("*.db")))) as conn:
            self.assertEqual(conn.execute("SELECT exam_id, code FROM code_snapshots").fetchall(),
                             [("preserve", "retain me")])
        self.assertEqual(purge(old, date(2024, 1, 31), apply=True), applied)

    def test_research_export_redacts_source_and_freezes_consent_only_at_export(self):
        self.start()
        exam_id = EXAM["exam_id"]
        consent = {"exam_id": exam_id, "consent": True}
        self.assertEqual(self.student.post("/api/client/research_consent", json=consent).status_code, 204)
        self.assertEqual(self.student.post("/api/client/research_consent", json={**consent, "consent": False}).status_code, 204)
        self.assertEqual(self.save({"q1": "# 12345 Synthetic Student 192.0.2.45 2001:db8::93"}).status_code, 200)
        self.assertEqual(self.admin_post("end_exam").status_code, 200)
        url = f"/api/admin/exam/{exam_id}/progsnap2?subject_ids=sequential"
        self.assertEqual(self.admin.get(url).status_code, 404)
        self.assertEqual(self.student.post("/api/client/research_consent", json=consent).status_code, 204)
        with ZipFile(io.BytesIO(self.admin.get(url).data)) as archive:
            rows = list(csv.DictReader(io.StringIO(archive.read("MainTable.csv").decode())))
            self.assertEqual({row["SubjectID"] for row in rows}, {"OGR_01"})
            source = b"".join(archive.read(name) for name in archive.namelist() if name.endswith(".py"))
            self.assertIn(b"[redacted]", source)
            for identity in (b"12345", b"Synthetic", b"Student", b"192.0.2.45", b"2001:db8::93"):
                self.assertNotIn(identity, source)
        cutoff = self.student.post("/api/client/research_consent", json={**consent, "consent": False})
        self.assertEqual(cutoff.json["code"], "consent_cutoff")
        self.assertTrue(tm.has_consent(exam_id, "12345"))

    def test_startup_rejects_a_corrupt_disposable_database(self):
        broken = self.database.with_name("broken.db")
        broken.write_bytes(b"not an SQLite database" * 50)
        with patch.object(tm, "DB_PATH", str(broken)), self.assertRaisesRegex(RuntimeError, "integrity check failed"):
            tm.init_db()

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
        self.assertEqual(self.login().status_code, 302)
        self.assertEqual(self.save({"q1": "keep my answer"}).status_code, 200)
        self.assertEqual(self.student.get("/api/client/exam/status").status_code, 409)
        self.assertEqual(self.admin_post("end_exam").status_code, 200)
        self.assertEqual(tm.load_exam_session()["state"], "ended")
        queued_exam, student, work, _ = tm.next_grade()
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
        token = tm.next_grade()[3]
        tm.finish_grade(exam, student, result, token)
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

        def delay_then_stop(exam, student_no, token):
            delay(exam, student_no, token)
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
        grade = self.enterContext(patch.object(pool_manager.sandbox, "grade", side_effect=
            lambda _code, _language, _question, cases, **_: [
                {"passed": True, "expected": case["expected"]} for case in cases
            ],
        ))
        response = self.student.post("/api/client/test", json={"code": "pass", "question_id": "q1"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(grade.call_args.args[3]), 2)
        self.assertNotIn("PRIVATE_EXPECTED", json.dumps(grade.call_args.args[3]))
        payload = {"exam_id": EXAM["exam_id"], "language": "cpp", "student_id": "other",
                   "questions": [{"question_id": "q1", "code": "original"}]}
        self.assertEqual(self.student.post("/api/client/submit", json=payload).status_code, 202)
        payload["questions"][0]["code"] = "replacement"
        self.assertEqual(self.student.post("/api/client/submit", json=payload).status_code, 200)
        exam_id, student, work, token = tm.next_grade()
        self.assertEqual((exam_id, student, work["language"]), (EXAM["exam_id"], "12345", "python"))
        self.assertEqual(work["answers"]["q1"], "original")
        tm.finish_grade(exam_id, student, pool_manager.grade_submission(student, work), token)
        response = self.student.post("/api/client/submit", json=payload)
        self.assertEqual(response.json, {"message": "Cevaplarınız teslim edildi.", "grading": "complete"})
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
        self.student.post("/api/client/process_event", json={"kind": "focus_lost", "question_id": "q1"})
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
            metadata = dict(list(csv.reader(io.StringIO(archive.read("DatasetMetadata.csv").decode())))[1:])
            self.assertEqual(metadata["Version"], "8")
            self.assertEqual(len(events), 2)
            self.assertEqual(events[0]["CodeStateID"], "empty")
            self.assertIn("CodeStates/empty/", archive.namelist())
            edit = events[1]
            self.assertEqual(edit["EditType"], "GenericEdit")
            self.assertEqual(edit["EventInitiator"], "ToolTimedEvent")
            self.assertEqual(edit["SubjectID"], pseudonym("x" * 32, EXAM["exam_id"], "12345"))
            path = f'CodeStates/{edit["CodeStateID"]}/{edit["CodeStateSection"]}'
            self.assertEqual(archive.read(path), b"consented source")
            self.assertNotIn("12345", edit.values())

    def test_persisted_deadline_ends_exam(self):
        self.start()
        pool_manager.exam_started_at -= timedelta(hours=1)
        self.assertEqual(self.student.get("/api/client/exam/status").json["state"], "ended")

    def test_extension_restores_global_and_individual_deadlines_and_keeps_cutoff(self):
        path = f"exam/{EXAM['exam_id']}/extend_time"
        response = self.admin.post("/api/admin/roster", headers=self.csrf, data={
            "roster": (io.BytesIO(b"student_no,first_name,last_name\n12345,First,Student\n54321,Second,Student\n"),
                       "roster.csv"),
        })
        codes = {row["student_no"]: row["access_code"] for row in csv.DictReader(io.StringIO(response.text))}
        self.code = codes["12345"]
        second = self.app.test_client()
        ExamClock.instant = datetime(2026, 1, 1, tzinfo=timezone.utc)
        with (patch("backend.execution_pool.datetime", ExamClock),
              patch("backend.routes.client_routes.datetime", ExamClock),
              patch.object(pool_manager, "save_grace", 15)):
            self.start()
            self.assertEqual(second.post("/login", data={
                "ogrenci_no": "54321", "access_code": codes["54321"],
            }).status_code, 302)
            self.assertEqual(self.admin.post("/api/admin/" + path, json={"minutes": 1}).status_code, 403)
            self.assertEqual(self.admin_post(path, {"minutes": True}).status_code, 400)
            self.assertEqual(self.admin_post(path, {"minutes": 1, "student_no": "99999"}).status_code, 404)
            self.assertEqual(self.admin_post(path, {"minutes": 1}).json["added_seconds"], 60)
            self.assertEqual(self.admin_post(path, {"minutes": 2, "student_no": "54321"}).status_code, 200)
            pool_manager.restore()
            first_status = self.student.get("/api/client/exam/status").json
            second_status = second.get("/api/client/exam/status").json
            self.assertEqual((first_status["remaining_seconds"], second_status["remaining_seconds"]), (1860, 1980))
            ExamClock.instant += timedelta(seconds=1861)
            first_status = self.student.get("/api/client/exam/status").json
            self.assertEqual(first_status["state"], "ended")
            self.assertTrue(first_status["pending_close"])
            self.assertEqual(second.get("/api/client/exam/status").json["state"], "running")
            self.assertEqual(self.admin_post(path, {"minutes": 1, "student_no": "12345"}).status_code, 409)
            pool_manager.restore()
            cutoff = pool_manager.student_cutoffs["12345"].timestamp()
            payload = {
                "exam_id": EXAM["exam_id"], "question_id": "q1", "code": "individual final draft",
                "edited_at": cutoff,
            }
            self.assertEqual(self.student.post("/api/client/save_code", json=payload).status_code, 200)
            payload["edited_at"] += 0.5
            self.assertEqual(self.student.post("/api/client/save_code", json=payload).status_code, 403)
            self.assertEqual(self.student.post("/api/client/test", json={"question_id": "q1", "code": "x"}).status_code,
                             403)
            self.assertEqual(self.admin_post("pause_exam").status_code, 200)
            ExamClock.instant += timedelta(seconds=20)
            self.assertEqual(second.get("/api/client/exam/status").json["remaining_seconds"], 119)
            job = tm.next_grade()
            self.assertEqual(job[1], "12345")
            self.assertEqual(job[2]["answers"], {"q1": "individual final draft"})
            self.assertEqual(self.admin_post("resume_exam").status_code, 200)
            self.assertEqual(second.get("/api/client/exam/status").json["remaining_seconds"], 119)
            first = self.student.get("/api/client/exam/status").json
            self.assertEqual((first["remaining_seconds"], first["elapsed_seconds"]), (0, 1860))
        audit = self.admin.get(f"/api/admin/exam/{EXAM['exam_id']}/audit").json
        self.assertEqual([entry["target"] for entry in audit if entry["action"] == "extend_time"], ["54321", "all"])

    def test_auto_pause_uses_last_durable_running_checkpoint(self):
        ExamClock.instant = datetime(2026, 1, 1, tzinfo=timezone.utc)
        with (patch("backend.execution_pool.datetime", ExamClock),
              patch.object(pool_manager, "auto_pause_on_restart", True)):
            self.start()
            ExamClock.instant += timedelta(seconds=50)
            pool_manager.refresh_state()
            ExamClock.instant += timedelta(minutes=5)
            pool_manager.initialize()
            self.assertEqual(pool_manager.exam_state, "paused")
            self.assertEqual(pool_manager.remaining_seconds(), 1750)
            self.assertEqual(pool_manager.exam_paused_at, ExamClock.instant - timedelta(minutes=5))
            self.assertEqual(tm.load_exam_session()["state"], "paused")
            self.assertEqual(self.admin_post("resume_exam").status_code, 200)
            self.assertEqual(pool_manager.deadline(), ExamClock.instant + timedelta(seconds=1750))

    def test_edit_metadata_is_deduplicated_and_review_thresholds_are_exam_scoped(self):
        self.start()
        self.save({"q1": "x" * 120})
        stamp = datetime.now(timezone.utc).timestamp()
        edit = {
            "id": "smoke-replacement", "question_id": "q1", "timestamp": stamp,
            "range_offset": 0, "range_length": 120, "inserted_length": 120, "characters": 120,
            "source": "input", "text": "this extra field is not stored",
        }
        payload = {"exam_id": EXAM["exam_id"], "question_id": "q1", "code": "y" * 120, "edited_at": stamp,
                   "edit_events": [edit, {**edit, "id": "invalid", "characters": 999}]}
        for _ in range(2):
            self.assertEqual(self.student.post("/api/client/save_code", json=payload).status_code, 200)
        pool_manager.initialize()
        events = tm.edit_history(EXAM["exam_id"], "12345")
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["characters"], 120)
        self.assertNotIn("text", events[0])
        path = f"exam/{EXAM['exam_id']}/review"
        self.assertEqual(self.student.get("/api/admin/" + path).status_code, 403)
        summary = self.admin.get("/api/admin/" + path).json["students"][0]
        self.assertEqual(summary["counts"], {"block_insertion": 1})
        self.assertEqual(summary["latest_flag"]["evidence"], "edit")
        self.assertEqual(self.admin_post(path + "/thresholds", {"block_size": 150, "chars_per_minute": 400}).status_code,
                         200)
        pool_manager.restore()
        playback = self.admin.get(f"/api/admin/playback/{EXAM['exam_id']}/12345").json
        self.assertEqual(playback["thresholds"]["block_size"], 150)
        self.assertEqual(playback["flags"], [])

    def test_typing_rate_and_post_focus_burst_use_edit_timestamps(self):
        epoch = datetime(2026, 1, 1, tzinfo=timezone.utc)

        def event(seconds, kind, **extra):
            return {"timestamp": (epoch + timedelta(seconds=seconds)).isoformat(),
                    "kind": kind, "question_id": "q1", **extra}

        state = [event(7, "focus_lost"), event(9, "focus_returned")]
        edits = [event(second, "edit", source="type", characters=20) for second in range(6)]
        edits.extend([event(10, "edit", source="input", characters=130),
                      event(11, "edit", source="undo", characters=160)])
        flags = review_flags(state, edits, {"block_size": 100, "chars_per_minute": 400})
        self.assertEqual([flag["kind"] for flag in flags],
                         ["writing_rate", "focus_gap", "block_insertion", "post_focus_insertion"])
        later = event(25, "autosave", code="z" * 140)
        previous = event(21, "autosave", code="")
        previous["timestamp"] = previous["timestamp"].removesuffix("+00:00")
        fallback = review_flags([previous, later], edits, {"block_size": 100, "chars_per_minute": 400})
        self.assertTrue(any(flag.get("evidence") == "snapshot" for flag in fallback))

    def test_final_code_similarity_is_admin_only_and_displays_changed_lines(self):
        self.start()
        path = f"/api/admin/exam/{EXAM['exam_id']}/similarity"
        first = (
            "def f(items):\n    output = []\n    for item in items:\n        if item.strip():\n"
            "            output.append(item.strip())\n    return output\n"
            "print(' '.join(f([input()])))\n"
        )
        second = first.replace("output", "cleaned").replace("item", "word") + "# final comment\n"
        pool_manager.queue_submission("12345", {"q1": first})
        pool_manager.queue_submission("54321", {"q1": second, "q2": "pass"})
        self.assertEqual(self.student.get(path).status_code, 403)
        self.assertEqual(self.admin.get(path).status_code, 409)
        self.assertEqual(self.admin_post("end_exam").status_code, 200)
        self.assertEqual(self.admin.get(path).json["questions"], ["q1", "q2"])
        report = self.admin.get(path, query_string={"question": "q1"}).json
        self.assertEqual([(pair["left"], pair["right"], pair["score"]) for pair in report["pairs"]],
                         [("12345", "54321", 1.0)])
        diff = self.admin.get(path, query_string={"question": "q1", "left": "12345", "right": "54321"}).json
        self.assertIn([None, [8, "# final comment"]], [[row["left"], row["right"]] for row in diff["rows"]])

    def test_similarity_normalizes_identifiers_and_ignores_starter_and_comments(self):
        for language, starter in (("python", "import sys"), ("cpp", "#include <iostream>"),
                                  ("csharp", "using System;")):
            lhs = ("for x in values:\n    if x < 5:\n        print(x * x + 2)\n"
                   if language == "python" else "for (int x = 0; x < 20; ++x) { if (x > 2) { emit(x * x + 3); } }")
            comment = "# example" if language == "python" else "/* example */"
            rhs = lhs.replace("x", "y") + "\n" + comment
            with self.subTest(language=language):
                original = normalize(lhs, language)
                self.assertEqual(normalize(starter + "\n" + rhs, language, starter), original)
                self.assertGreater(len(fingerprints(original)), 0)
        comparison = compare_lines("\n".join(str(line) for line in range(225)), "different")
        self.assertEqual((len(comparison["rows"]), comparison["next_offset"]), (200, 200))

    def test_grace_keeps_unsaved_answer_across_end_and_restart(self):
        self.start()
        self.save({"q1": "earlier"})
        pool_manager.save_grace = 15
        self.assertEqual(self.admin_post("end_exam").status_code, 200)
        cutoff = pool_manager.exam_ended_at.timestamp()
        pool_manager.restore()
        self.assertTrue(pool_manager.pending_close)
        self.assertIsNone(tm.next_grade())

        def save(code, stamp):
            return self.student.post("/api/client/save_code", json={
                "exam_id": EXAM["exam_id"], "question_id": "q1", "code": code, "edited_at": stamp,
            })

        self.assertEqual(save("late edit", cutoff + 0.1).json["code"], "editing_closed")
        self.assertEqual(save("final edit", cutoff).status_code, 200)
        self.assertEqual(save("stale request", cutoff - 1).status_code, 200)
        self.assertEqual(self.student.get("/api/client/my_codes").json["q1"]["code"], "final edit")
        self.assertIsNone(tm.next_grade())
        pool_manager.save_grace = 0
        pool_manager.refresh_state()
        self.assertEqual(tm.next_grade()[2]["answers"], {"q1": "final edit"})
        self.assertEqual(save("past grace", cutoff - 0.01).status_code, 403)

    def test_heartbeat_omits_rendered_questions_and_admin_preview_is_guarded(self):
        self.start()
        with patch.object(pool_manager, "student_questions") as render:
            heartbeat = self.student.get("/api/client/exam/heartbeat", query_string={
                "exam_id": EXAM["exam_id"], "question_id": "q1",
            })
            render.assert_not_called()
        self.assertEqual(heartbeat.json["state"], "running")
        self.assertNotIn("questions", heartbeat.json)
        self.assertEqual(self.admin.post("/api/client/test", json={}).json["code"], "student_login_required")

    def test_runtime_limit_and_optional_difficulty_are_visible(self):
        exam = deepcopy(EXAM)
        exam["questions"]["1"].update({"memory-limit": 512, "difficulty": "hard"})
        self.assertEqual(self.admin_post("start_exam", {"exam_data": exam, "language": "python"}).status_code, 200)
        self.assertEqual(self.login().status_code, 302)
        status = self.student.get("/api/client/exam/status").json
        self.assertEqual(status["questions"]["1"]["memory-limit"], 512)
        self.assertEqual(status["questions"]["1"]["difficulty"], "hard")
        with patch.object(pool_manager.sandbox, "run_code", return_value={}) as run:
            self.student.post("/api/client/run", json={"question_id": "q1", "code": "print(3)"})
            self.assertEqual(run.call_args.kwargs["memory_mib"], 512)

    def test_explicit_public_case_selection_keeps_other_expected_values_private(self):
        exam = deepcopy(EXAM)
        cases = exam["questions"]["1"]["test-cases"]
        cases[1]["visible"] = True
        self.assertEqual(self.admin_post("start_exam", {"exam_data": exam, "language": "python"}).status_code, 200)
        self.assertEqual(self.login().status_code, 302)
        visible = self.student.get("/api/client/exam/status").json["questions"]["1"]["test-cases"]
        self.assertEqual(len(visible), 1)
        self.assertTrue(visible[0]["visible"])
        with patch.object(pool_manager.sandbox, "grade", return_value=[]) as grade:
            self.student.post("/api/client/test", json={"question_id": "q1", "code": "answer"})
        self.assertEqual([{key: value for key, value in case.items() if key != "_case_index"}
                          for case in grade.call_args.args[3]], visible)

    def test_backup_captures_wal_draft_and_rotates_verified_copies(self):
        self.start()
        self.save({"q1": "from WAL"})
        backup_dir = self.database.parent / "backups"
        tm.backup_database(backup_dir, retain=1)
        tm.backup_database(backup_dir, retain=1)
        files = list(backup_dir.iterdir())
        self.assertEqual(len(files), 1)
        with closing(sqlite3.connect(files[0])) as conn:
            self.assertEqual(conn.execute("PRAGMA integrity_check").fetchone()[0], "ok")
            self.assertEqual(conn.execute("SELECT exam_id, code FROM code_snapshots").fetchone(),
                             (EXAM["exam_id"], "from WAL"))

    def test_legacy_latest_drafts_are_migrated_to_the_current_exam(self):
        self.start()
        self.save({"q1": "old schema draft"})
        with closing(sqlite3.connect(self.database)) as conn, conn:
            conn.executescript("""
                ALTER TABLE code_snapshots RENAME TO before_downgrade;
                CREATE TABLE code_snapshots (
                    id INTEGER PRIMARY KEY, student_no TEXT, question_id TEXT, code TEXT,
                    lang TEXT, saved_at TEXT, trigger TEXT, UNIQUE(student_no, question_id)
                );
                INSERT INTO code_snapshots SELECT id, student_no, question_id, code, lang, saved_at, trigger
                    FROM before_downgrade;
                DROP TABLE before_downgrade;
                ALTER TABLE students RENAME TO old_students;
                CREATE TABLE students AS SELECT student_no, ip, ad, soyad, bolum, sinif,
                    current_q, last_seen, joined_at FROM old_students;
                DROP TABLE old_students;
            """)
        pool_manager.initialize()
        self.assertEqual(tm.load_student_codes("12345", EXAM["exam_id"])["q1"]["code"], "old schema draft")
        self.assertIn("12345", pool_manager.students)

    def test_grade_export_and_summary_are_admin_only(self):
        self.start()
        exam_id, student = EXAM["exam_id"], "12345"
        pool_manager.queue_submission(student, {})
        _, _, work, token = tm.next_grade()
        tm.finish_grade(exam_id, student, pool_manager.grade_submission(student, work), token)
        path = f"/api/admin/exam/{exam_id}"
        self.assertEqual(self.student.get(path + "/grades.csv").status_code, 403)
        downloaded = self.admin.get(path + "/grades.csv")
        with downloaded:
            grades = list(csv.DictReader(io.StringIO(downloaded.data.decode("utf-8-sig"))))
        self.assertEqual(len(grades), 1)
        self.assertEqual((grades[0]["student_no"], grades[0]["ad"], grades[0]["q1"]), (student, "Synthetic", "0.0"))
        summary = self.admin.get(path + "/grading").json
        self.assertEqual((summary["finished"], summary["pending"]), (1, 0))
        self.assertGreaterEqual(summary["elapsed_seconds"], 0)

    def test_grade_claim_is_atomic_and_stale_worker_cannot_overwrite_result(self):
        self.start()
        pool_manager.queue_submission("12345", {"q1": "answer"})
        first = tm.next_grade()
        self.assertIsNone(tm.next_grade())
        with closing(sqlite3.connect(self.database)) as conn, conn:
            conn.execute("UPDATE grade_jobs SET claimed_at = 0")
        second = tm.next_grade()
        self.assertNotEqual(first[3], second[3])
        tm.finish_grade(first[0], first[1], {"score": 15}, first[3])
        self.assertEqual(tm.grade_result(first[0], first[1]), {})
        tm.finish_grade(second[0], second[1], {"score": 20}, second[3])
        self.assertEqual(tm.grade_result(first[0], first[1]), {"score": 20})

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
        code = self.stage_roster()
        self.assertEqual(self.admin_post("start_exam", {"exam_data": second, "language": "python"}).status_code, 200)
        self.assertEqual(self.student.get("/api/client/my_codes").status_code, 401)
        self.assertEqual(self.login().status_code, 401)
        self.assertEqual(self.login(code).status_code, 302)
        self.assertEqual(self.student.get("/api/client/my_codes").json, {})
        self.assertEqual(tm.load_student_codes("12345", EXAM["exam_id"])["q1"]["code"], "first sitting")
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
        code = self.stage_roster()
        self.assertEqual(self.admin_post("start_exam", {"exam_data": second, "language": "python"}).status_code, 200)
        payload = {"exam_id": "after_reset", "questions": [{"question_id": "q1", "code": "answer"}]}
        self.assertEqual(self.student.post("/api/client/submit", json=payload).status_code, 401)
        self.assertEqual(self.student.get("/api/client/exam/status").status_code, 401)
        self.assertIsNone(tm.grade_result("after_reset", "12345"))
        self.assertEqual(self.login(code).status_code, 302)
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

    def test_preview_only_student_is_graded_at_close_and_can_reconnect(self):
        self.assertEqual(self.login().status_code, 401)
        self.start()
        self.assertEqual(self.login("incorrect", self.app.test_client()).status_code, 401)
        with patch.object(pool_manager.sandbox, "grade", return_value=[]):
            preview = self.student.post("/api/client/test", json={"code": "preview answer", "question_id": "q1"})
        self.assertEqual(preview.status_code, 200)
        create_app(start_workers=False)
        reconnect = self.app.test_client()
        self.assertEqual(self.login(client=reconnect).status_code, 302)
        self.assertEqual(reconnect.get("/api/client/my_codes").json["q1"]["code"], "preview answer")
        self.assertEqual(self.admin_post("end_exam").status_code, 200)
        self.assertEqual(tm.next_grade()[2]["answers"], {"q1": "preview answer"})

    def test_recover_drafts_on_backup_keeps_deletions_and_ignores_preview_history(self):
        self.start()
        self.assertEqual(self.save({"q1": "first", "q2": "keep"}).status_code, 200)
        backup = self.database.with_name("backup.db")
        with closing(sqlite3.connect(self.database)) as src, closing(sqlite3.connect(backup)) as dest:
            src.backup(dest)
        self.assertEqual(self.save({"q1": ""}).status_code, 200)
        tm.save_snapshots(EXAM["exam_id"], "12345", {"q2": "stale"}, "python", "test", update_latest=False)
        history = self.database.parent / "history"
        with (history / EXAM["exam_id"] / "12345.jsonl").open("a") as file:
            file.write("incomplete record\n")
        self.assertEqual(recover(backup, history, EXAM["exam_id"])["drafts"], 1)
        self.assertEqual(recover(backup, history, EXAM["exam_id"], apply=True)["malformed_records"], 1)
        with closing(sqlite3.connect(backup)) as conn:
            self.assertEqual(dict(conn.execute("SELECT question_id, code FROM code_snapshots")),
                             {"q1": "", "q2": "keep"})
        self.assertEqual(recover(backup, history, EXAM["exam_id"])["drafts"], 0)


class GraderBoundary(unittest.TestCase):
    def test_grader_worker_exit_closes_the_warm_pool(self):
        sandbox = unittest.mock.Mock()
        worker = unittest.mock.Mock()
        worker.wsgi.extensions = {"examide_sandbox": sandbox}
        worker_exit(None, worker)
        sandbox.close.assert_called_once_with()

    def test_cold_mode_never_refills_even_with_pool_sizes_configured(self):
        with patch.dict("os.environ", {"EXAMIDE_EXECUTION_STRATEGY": "cold", "EXAMIDE_POOL_SIZE": "7"}):
            sandbox = Sandbox()
        sandbox.start()
        self.assertIsNone(sandbox.maintainer)
        self.assertEqual(sandbox.metrics()["pools"]["run"]["target"], 0)
        container = unittest.mock.Mock()
        with patch.object(sandbox, "create_container", return_value=container) as create:
            with sandbox.container("run"):
                pass
        create.assert_called_once_with("run", 128)
        self.assertEqual(sandbox.metrics()["counters"]["run_pool_misses"], 1)

    def test_pool_fills_compile_and_runtime_concurrently(self):
        options = {"EXAMIDE_EXECUTION_STRATEGY": "warm-batch", "EXAMIDE_POOL_SIZE": "1",
                   "EXAMIDE_RUN_POOL_SIZE": "1", "EXAMIDE_COMPILE_POOL_SIZE": "1"}
        with patch.dict("os.environ", options):
            sandbox = Sandbox()
        both_phases = threading.Barrier(2, timeout=2)
        filled = threading.Event()
        fill = sandbox.fill_pool

        def create(_phase):
            both_phases.wait()
            return unittest.mock.Mock()

        def observe(phase):
            result = fill(phase)
            if all(pool["ready"] for pool in sandbox.metrics()["pools"].values()):
                filled.set()
            return result

        with patch.object(sandbox, "create_container", side_effect=create), patch.object(sandbox, "fill_pool", side_effect=observe):
            try:
                sandbox.start()
                self.assertTrue(filled.wait(4))
            finally:
                sandbox.close()
    def test_runner_checks_auth_and_only_accepts_execution_fields(self):
        sandbox = Sandbox()
        token = "r" * 32
        runner = create_runner(sandbox, token).test_client()
        body = {"language": "python", "source": "print(3)", "timeout": 3, "function": False,
                "inputs": [{"stdin": "", "nonce": None}]}
        self.assertEqual(runner.post("/execute", json=body).status_code, 401)
        headers = {"Authorization": "Bearer " + token}
        self.assertEqual(runner.post("/execute", json={**body, "unexpected": True}, headers=headers).status_code, 400)
        with patch.object(sandbox, "execute", return_value=[(0, b"3\n", b"", "run")]) as execute:
            response = runner.post("/execute", json=body, headers=headers)
            self.assertEqual(response.json, {"runs": [[0, "Mwo=", "", "run"]]})
            execute.assert_called_once_with("python", "print(3)", [(b"", None)], function=False, timeout=3)
        with patch.object(sandbox, "execute", side_effect=SandboxUnavailable):
            self.assertEqual(runner.post("/execute", json=body, headers=headers).status_code, 503)

    def test_runner_transport_maps_failed_response_to_retryable_error(self):
        sandbox = RemoteSandbox("http://runner:5050", "r" * 32)
        with (patch.object(requests.Session, "post", side_effect=requests.ConnectionError),
              self.assertRaises(SandboxUnavailable)):
            sandbox.execute("python", "print(3)", [(b"", None)])

    def test_final_grade_sends_one_fallback_enabled_batch(self):
        sandbox = Sandbox()
        sandbox.strategy = "warm-batch"
        cases = [{"input": [i], "expected": i} for i in range(4)]
        with patch.object(sandbox, "execute", return_value=[(1, b"", b"error", "run")]) as execute:
            sandbox.grade("def answer(x): return x", "python", {"function_name": "answer"}, cases, final=True)
        inputs = execute.call_args.args[2]
        self.assertEqual([len(json.loads(data)) for data, _ in inputs], [4])
        self.assertTrue(execute.call_args.kwargs["isolate_on_crash"])

    def test_batch_fallback_retains_individual_verdicts(self):
        payload = b'[{"input":[0]},{"input":[1]}]'

        def run(data, nonce):
            case = json.loads(data)[0]
            if case["input"] == [1]:
                return 124, b"", b"Execution timed out", "run"
            return 0, (nonce + '\n[{"index":0,"status":"success","output":0}]').encode(), b"", "run"

        recovered = Sandbox.recover_batch(run, payload, "nonce", (124, b"", b"", "run"))
        rows = parse_results(recovered[1], "nonce", 2)
        self.assertEqual(rows[0]["output"], 0)
        self.assertEqual(rows[1]["error_type"], "timeout")

    def test_python_driver_preserves_stdin_and_isolates_case_errors(self):
        source = """
from __future__ import annotations
import sys
module_input = sys.stdin.read()
if __name__ == "__main__":
    raise AssertionError("unexpected main")
def answer(i: UndefinedAnnotation):
    if i == 1:
        raise SystemExit(1)
    if i == 2:
        raise KeyboardInterrupt()
    if i == 3:
        return {1, 2}
    return (module_input, sys.stdin.read(), i)
"""
        wrapper = generate_python_driver(source, "answer").replace(
            '__result_stream = os.fdopen(3, "w", encoding="utf-8", closefd=False)', '__result_stream = sys.stdout',
        ).replace('__nonce = os.environ["EXAMIDE_NONCE"]', '__nonce = "nonce"')
        wrapper = 'import sys\nsys.stdout.reconfigure(newline="\\n")\n' + wrapper
        result = subprocess.run([sys.executable, "-c", wrapper], input=b'[{"input":[0]},{"input":[1]},'
                                b'{"input":[2]},{"input":[3]},{"input":[4]}]', capture_output=True, check=True)
        rows = parse_results(result.stdout, "nonce", 5)
        self.assertEqual(rows[0]["output"], ["", "", 0])
        self.assertEqual([row["error_type"] for row in rows[1:4]], ["runtime", "runtime", "unserializable_return"])
        self.assertEqual(rows[4]["output"], ["", "", 4])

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
