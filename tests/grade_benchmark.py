"""Time exam closing and final grading with synthetic students."""

import argparse
import json
import os
import time
from uuid import uuid4

from benchmark import connect_students
from live_smoke import admin_session, check, stage_roster


def measure(args):
    base = args.base.rstrip("/")
    admin = admin_session(base, os.environ["EXAMIDE_ADMIN_TOKEN"])
    control = base + "/api/admin"
    exam_id = "grading_" + uuid4().hex
    cases = [{"input": [value], "expected": value, "visible": value < 2} for value in range(12)]
    definition = {
        "exam_id": exam_id, "name": "Synthetic grading benchmark", "time": 20, "language": "python",
        "questions": {str(i): {"title": f"Echo {i}", "function_name": "echo", "points": 10, "test-cases": cases}
                      for i in range(1, 4)},
    }
    roster = ["grade" + uuid4().hex[:12] for _ in range(args.clients)]
    codes = stage_roster(base, admin, roster)
    check(admin.post(control + "/start_exam", json={"exam_data": definition}, timeout=10))
    answers = [{"question_id": f"q{i}", "code": "def echo(value):\n    return value\n"} for i in range(1, 4)]
    for _, client in connect_students(base, codes, limited=False):
        check(client.post(base + "/api/client/save_code", json={"exam_id": exam_id, "answers": answers}, timeout=10))
    initial = check(admin.get(control + "/metrics", timeout=10)).json()["execution"]
    start = time.monotonic()
    check(admin.post(control + "/end_exam", timeout=10))
    while time.monotonic() - start < args.timeout:
        summary = check(admin.get(f"{control}/exam/{exam_id}/grading", timeout=10)).json()
        if summary["finished"] == args.clients and summary["pending"] == 0:
            results = check(admin.get(f"{control}/exam/{exam_id}/results", timeout=10)).json()
            if len(results) != args.clients or any(row.get("passed_tests") != 36 for row in results):
                raise AssertionError("Synthetic grading returned unexpected scores")
            final = check(admin.get(control + "/metrics", timeout=10)).json()["execution"]
            observed = {
                **summary, "clients": args.clients, "questions_per_student": 3, "hidden_cases_per_question": 10,
                "strategy": final["strategy"], "close_to_results_seconds": round(time.monotonic() - start, 3),
                "runtime_pool_hits": (final["counters"].get("run_pool_hits", 0)
                                      - initial["counters"].get("run_pool_hits", 0)),
                "runtime_pool_misses": (final["counters"].get("run_pool_misses", 0)
                                        - initial["counters"].get("run_pool_misses", 0)),
            }
            print(json.dumps(observed))
            return
        time.sleep(1)
    raise RuntimeError(f"Grading did not finish within {args.timeout} seconds")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("base")
    parser.add_argument("--clients", type=int, default=90)
    parser.add_argument("--timeout", type=int, default=900)
    args = parser.parse_args()
    if not 1 <= args.clients <= 1000:
        parser.error("--clients must be between 1 and 1000")
    measure(args)
