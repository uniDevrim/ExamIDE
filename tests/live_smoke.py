"""End-to-end smoke test for a disposable ExamIDE stack with synthetic identities."""

import argparse
import csv
import io
import os
import time
from uuid import uuid4
from zipfile import ZipFile

import requests

FUNCTION = {
    "python": "def plus_one(n):\n    print('diagnostic')\n    return n + 1\n",
    "cpp": '#include <iostream>\nint plus_one(int n) { std::cout << "diagnostic"; return n+1; }',
    "csharp": 'class Solution { public static int plus_one(int n) { System.Console.Write("diagnostic"); return n+1; } }',
}
STDIN = {
    "python": "print(input())",
    "cpp": "#include <iostream>\nint main() { int n; std::cin >> n; std::cout << n; }",
    "csharp": "System.Console.WriteLine(System.Console.ReadLine());",
}


def check(response, status=200):
    if response.status_code != status:
        raise AssertionError(f"{response.request.method} {response.url.split('?')[0]} "
                             f"returned {response.status_code}: {response.text[:500]}")
    return response


def stage_roster(base, admin, students):
    roster = "student_no,first_name,last_name\n" + "".join(f"{student},Synthetic,Learner\n" for student in students)
    response = check(admin.post(base + "/api/admin/roster", files={"roster": ("roster.csv", roster)}, timeout=10))
    return {row["student_no"]: row["access_code"] for row in csv.DictReader(io.StringIO(response.text))}


def student_session(base, student_id, access_code):
    student = requests.Session()
    check(student.post(base + "/login", data={
        "ogrenci_no": student_id, "access_code": access_code,
    }, timeout=10))
    return student


def load_exam(language, exam_id):
    return {"exam_id": exam_id, "language": language, "time": 20, "name": "Synthetic proposal test",
            "shuffle_questions": True, "research_opt_in": True, "questions": {
                "1": {"title": "Add one", "description": "Return n plus one.", "points": 75,
                      "function_name": "plus_one", "parameters": [{"name": "n", "type": "int"}],
                      "return_type": "int", "test-cases": [
                          {"input": [2], "expected": 3}, {"input": [-9], "expected": -8},
                          {"input": [271828], "expected": 271829},
                      ]},
                "2": {"title": "Echo", "description": "Echo the integer.", "points": 25,
                      "test-cases": [{"input": "17\n", "expected": "17"}]},
            }}


def admin_session(base, token):
    admin = requests.Session()
    check(admin.post(base + "/admin/login", data={"access_code": token}, timeout=10))
    admin.headers["X-CSRF-Token"] = admin.cookies["csrf_token"]
    return admin


def smoke(base, token, language, research=False):
    admin = admin_session(base, token)
    exam_id = "smoke_" + uuid4().hex
    student_id = "s" + uuid4().hex[:10]
    access_code = stage_roster(base, admin, [student_id])[student_id]
    student = requests.Session()
    client = base + "/api/client"
    control = base + "/api/admin"
    for asset in ("/vendor/bootstrap/js/bootstrap.bundle.min.js", "/vendor/monaco/vs/loader.js",
                  "/vendor/monaco/vs/base/worker/workerMain.js", "/vendor/bootstrap-icons/fonts/bootstrap-icons.woff2"):
        check(student.get(base + asset, timeout=10))
    definition = load_exam(language, exam_id)
    reference_question = definition["questions"]["1"]
    reference_question["reference_solution"] = FUNCTION[language]
    del reference_question["test-cases"][2]["expected"]
    if language == "python":
        definition["questions"]["2"]["run-time-limit"] = 1
    definition["questions"]["3"] = {
        "title": "Starter smoke test", "function_name": "display", "return_type": "string",
        "parameters": [{"name": "values", "type": "int[]"}],
        "test-cases": [{"input": [[1, 2]], "expected": "1, 2"}],
    }
    check(admin.post(control + "/start_exam", json={"exam_data": definition}, timeout=10))
    try:
        student = student_session(base, student_id, access_code)
        running = check(student.get(client + "/exam/status", timeout=10)).json()
        assert running["exam"]["exam_id"] == exam_id and "271828" not in str(running), running
        starter = running["questions"]["3"]["starter_code"]
        stub = check(student.post(client + "/test", json={
            "question_id": "q3", "code": starter, "exam_id": exam_id,
        }, timeout=90)).json()["results"][0]
        assert stub["error_type"] == "runtime" and "not implement" in stub["error_message"].lower().replace(
            "notimplemented", "not implemented"
        ), stub
        if research:
            check(student.post(client + "/research_consent", json={"exam_id": exam_id, "consent": True}, timeout=10), 204)
        if language == "python":
            limited = check(admin.post(client + "/run", json={
                "code": 'print("x" * 1100000)', "language": language,
            }, timeout=20)).json()
            assert limited["exit_code"] == 125 and "1 MiB" in limited["stderr"], limited
            timed = check(student.post(client + "/test", json={
                "exam_id": exam_id, "question_id": "q2", "code": "import time\ntime.sleep(20)",
            }, timeout=20)).json()
            assert timed["results"][0]["error_type"] == "timeout", timed
        answers = [{"question_id": "q1", "code": FUNCTION[language]},
                   {"question_id": "q2", "code": STDIN[language]}]
        check(student.post(client + "/save_code", json={"exam_id": exam_id, "answers": answers}, timeout=10))
        check(admin.post(control + "/pause_exam", timeout=10))
        paused = check(student.get(client + "/exam/status", timeout=10)).json()
        assert paused["state"] == "paused"
        assert check(student.get(client + "/my_codes", timeout=10)).json()["q2"]["code"] == STDIN[language]
        check(admin.post(control + "/resume_exam", timeout=10))
        for answer, count in zip(answers, (2, 1)):
            preview = check(student.post(client + "/test", json={**answer, "exam_id": exam_id}, timeout=90)).json()
            assert preview["passed_count"] == count and "271828" not in str(preview), preview
            if count == 2:
                assert "diagnostic" in preview["results"][0]["stdout"], preview
        receipt = check(student.post(client + "/submit", json={"exam_id": exam_id, "questions": answers},
                                     timeout=10), 202).json()
        assert receipt == {"message": "Cevaplarınız teslim edildi.", "grading": "pending"}, receipt
        check(admin.post(control + "/end_exam", timeout=10))
        for attempt in range(60):
            result = check(admin.get(f"{control}/exam/{exam_id}/results", timeout=10)).json()
            if result and "score" in result[0]:
                assert result[0]["score"] == 100 and result[0]["passed_tests"] == 4 and result[0]["total_tests"] == 5, result
                break
            time.sleep(1)
        else:
            raise AssertionError(f"Grading did not complete for {language}")
        playback = check(admin.get(f"{control}/playback/{exam_id}/{student_id}", timeout=10)).json()
        assert playback["questions"]["q1"][-1]["code"] == FUNCTION[language]
        for _ in range(65):
            status = check(admin.get(f"{control}/exam/status", timeout=10)).json()
            if not status["pending_close"]:
                break
            time.sleep(1)
        else:
            raise AssertionError("Exam save grace did not finish")
        if research:
            export = check(admin.get(f"{control}/exam/{exam_id}/progsnap2", timeout=10))
            with ZipFile(io.BytesIO(export.content)) as archive:
                assert b"OGR_" in archive.read("MainTable.csv")
                assert student_id.encode() not in archive.read("MainTable.csv")
        print(f"{language}: public tests, private grading, pause/resume, snapshots and local assets passed")
    finally:
        if admin.get(control + "/exam/status", timeout=10).json()["state"] in {"running", "paused"}:
            admin.post(control + "/end_exam", timeout=10)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("base_url")
    parser.add_argument("--languages", nargs="+", choices=FUNCTION, default=list(FUNCTION))
    parser.add_argument("--research", action="store_true")
    args = parser.parse_args()
    for language in args.languages:
        smoke(args.base_url.rstrip("/"), os.environ["EXAMIDE_ADMIN_TOKEN"], language, args.research)
