"""Measure SQLite draft recovery after SIGKILL on a fresh synthetic Compose stack."""

import argparse
import csv
import os
import random
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from uuid import uuid4

import requests

from live_smoke import admin_session, check, stage_roster, student_session

ADMIN_CODE = "smoke-only-examide-admin-code"


def wait_for_health(base):
    deadline = time.monotonic() + 45
    while time.monotonic() < deadline:
        try:
            if requests.get(base + "/healthz", timeout=1).status_code == 204:
                return
        except requests.RequestException:
            pass
        time.sleep(0.25)
    raise RuntimeError("Backend did not return after the simulated fault")


def trial(base, compose, clients, delay):
    admin = admin_session(base, ADMIN_CODE)
    exam_id = "fault_" + uuid4().hex
    roster = ["fault" + uuid4().hex[:12] for _ in range(clients)]
    codes = stage_roster(base, admin, roster)
    exam = {"exam_id": exam_id, "name": "Synthetic recovery", "language": "python", "time": 60,
            "questions": {"1": {"title": "Recovery", "description": "Synthetic draft", "points": 0}}}
    check(admin.post(base + "/api/admin/start_exam", json={"exam_data": exam}, timeout=10))
    students = {name: student_session(base, name, codes[name]) for name in roster}
    stop = threading.Event()
    acknowledgements = {name: {} for name in roster}

    def save(student, sequence):
        answer = f"# synthetic revision {sequence}"
        response = student.post(base + "/api/client/save_code", timeout=2, json={
            "exam_id": exam_id, "question_id": "q1", "code": answer,
        })
        return answer, response

    def autosave(name, student):
        for sequence in range(1, 1000):
            if stop.wait(10 if sequence > 1 else 0):
                return
            try:
                answer, response = save(student, sequence)
                if response.ok:
                    acknowledgements[name][answer] = time.monotonic()
            except requests.RequestException:
                return

    try:
        for name, student in students.items():
            answer, response = save(student, 0)
            check(response)
            acknowledgements[name][answer] = time.monotonic()

        with ThreadPoolExecutor(max_workers=clients) as workers:
            futures = [workers.submit(autosave, name, student) for name, student in students.items()]
            try:
                time.sleep(delay)
                failed_at = time.monotonic()
                compose("kill", "-s", "SIGKILL", "backend")
            finally:
                stop.set()
                for future in futures:
                    future.result()
        compose("start", "backend")
        wait_for_health(base)
        recovery_ms = (time.monotonic() - failed_at) * 1000
        valid, exact, missing = 0, 0, 0
        losses = []
        for name, student in students.items():
            status = student.get(base + "/api/client/exam/status", timeout=5)
            if not status.ok or status.json()["exam"]["exam_id"] != exam_id:
                missing += 1
                continue
            valid += 1
            response = check(student.get(base + "/api/client/my_codes", timeout=5))
            code = response.json().get("q1", {}).get("code")
            versions = acknowledgements[name]
            last = next(reversed(versions))
            if code == last:
                exact += 1
            if code in versions:
                losses.append(max(0, versions[last] - versions[code]))
            else:
                missing += 1
        return {
            "exam_id": exam_id, "clients": clients, "delay_seconds": round(delay, 3),
            "sessions_recovered": valid, "exact_acknowledged_drafts": exact,
            "unmatched_drafts": missing, "max_acknowledged_loss_seconds": round(max(losses), 3) if losses else "",
            "backend_recovery_ms": round(recovery_ms, 1),
        }
    finally:
        status = admin.get(base + "/api/admin/exam/status", timeout=10)
        if status.ok and status.json()["state"] in {"running", "paused"}:
            check(admin.post(base + "/api/admin/end_exam", timeout=10))
            deadline = time.monotonic() + 20
            while time.monotonic() < deadline:
                if not check(admin.get(base + "/api/admin/exam/status", timeout=10)).json()["pending_close"]:
                    break
                time.sleep(0.25)


def main(args):
    project = "examide-fault-" + uuid4().hex[:8]
    root = Path(__file__).resolve().parents[1]
    command = ["docker", "compose", "-p", project, "-f", "docker-compose.yml",
               "-f", "tests/compose.smoke.yml", "-f", "tests/compose.unlimited.yml"]
    env = {**os.environ, "EXAMIDE_SMOKE_PORT": str(args.port), "EXAMIDE_SAVE_GRACE_SECONDS": "3",
           "EXAMIDE_GRADER_IMAGE_REF": f"exam-grader-iso:{project}"}
    rng = random.Random(args.seed)

    def compose(*options):
        return subprocess.run([*command, *options], cwd=root, env=env, check=True)

    if args.clients < 1 or args.trials < 1:
        raise SystemExit("Client and trial counts must be positive")
    with args.output.open("x", newline="", encoding="utf-8") as output:
        writer = None
        try:
            for index, mode in enumerate(("NORMAL", "FULL")):
                env["EXAMIDE_SQLITE_SYNC"] = mode
                compose("up", "-d", "--wait", "--wait-timeout", "90", "--build" if index == 0 else "--no-build")
                for run in range(1, args.trials + 1):
                    summary = {"mode": mode, "trial": run, **trial(
                        f"http://127.0.0.1:{args.port}", compose, args.clients, rng.uniform(0, 10.5),
                    )}
                    if writer is None:
                        writer = csv.DictWriter(output, fieldnames=summary)
                        writer.writeheader()
                    writer.writerow(summary)
                    output.flush()
                    print(summary, flush=True)
        finally:
            subprocess.run([*command, "down", "--volumes"], cwd=root, env=env, check=False)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--port", type=int, default=5085)
    parser.add_argument("--clients", type=int, default=60)
    parser.add_argument("--trials", type=int, default=30)
    parser.add_argument("--seed", type=int, default=2209)
    main(parser.parse_args())
