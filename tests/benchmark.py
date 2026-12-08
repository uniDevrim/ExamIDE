"""Collect synthetic performance and recovery observations on a dedicated exam stack."""

import argparse
import csv
import json
import os
import platform
import statistics
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from uuid import uuid4

import requests

from live_smoke import FUNCTION, admin_session, check, load_exam, stage_roster, student_session


def parallel(clients, operation):
    barrier = threading.Barrier(len(clients))

    def synchronized(client):
        barrier.wait()
        return operation(client)

    with ThreadPoolExecutor(max_workers=len(clients)) as threads:
        return list(threads.map(synchronized, clients))


def system_counters():
    stat = Path("/proc/stat")
    memory = Path("/proc/meminfo")
    if not (stat.exists() and memory.exists()):
        return None
    values = [int(value) for value in stat.read_text().splitlines()[0].split()[1:9]]
    counters = {line.split(":")[0]: int(line.split()[1])
                for line in memory.read_text().splitlines() if ":" in line}
    return sum(values), sum(values[3:5]), (counters["MemTotal"] - counters["MemAvailable"]) / 1024


def connect_students(base, codes, limited=True):
    clients = []
    for student, code in codes.items():
        clients.append((student, student_session(base, student, code)))
        if limited:
            time.sleep(0.22)
    return clients


def performance(args):
    base = args.base.rstrip("/")
    admin = admin_session(base, os.environ["EXAMIDE_ADMIN_TOKEN"])
    configured = check(admin.get(base + "/api/admin/exam/status", timeout=10)).json()["execution_strategy"]
    if configured != args.strategy:
        raise SystemExit(f"Server is configured for {configured}, expected {args.strategy}")
    exam_id = "perf_" + uuid4().hex
    exam = load_exam(args.language, exam_id)
    exam["time"] = 240
    ids = ["perf" + uuid4().hex[:12] for _ in range(args.clients)]
    codes = stage_roster(base, admin, ids)
    check(admin.post(base + "/api/admin/start_exam", json={"exam_data": exam}, timeout=10))
    try:
        students = [session for _, session in connect_students(base, codes, args.rate_limit == "on")]

        def sample(student):
            start = time.perf_counter()
            status = "network_error"
            try:
                response = student.post(base + "/api/client/test", json={
                    "exam_id": exam_id, "question_id": "q1", "code": FUNCTION[args.language],
                }, timeout=95)
                status = str(response.status_code)
                if response.ok and response.json().get("passed_count") != 2:
                    status = "grader_error"
            except requests.RequestException:
                pass
            return round((time.perf_counter() - start) * 1000, 3), status

        with args.output.open("w", encoding="utf-8", newline="") as output:
            writer = csv.writer(output)
            writer.writerow(("host", "strategy", "language", "clients", "repeat", "client",
                             "latency_ms", "status", "host_cpu_pct", "host_used_mib", "rate_limit"))
            for run in range(-args.warmups, args.repeats):
                before = system_counters()
                samples = parallel(students, sample)
                after = system_counters()
                if run < 0:
                    continue
                cpu = memory = ""
                if before and after and after[0] > before[0]:
                    cpu = round(100 * (1 - (after[1] - before[1]) / (after[0] - before[0])), 2)
                    memory = round(after[2], 2)
                writer.writerows(
                    (platform.node(), args.strategy, args.language, args.clients, run + 1, index + 1,
                     duration, status, cpu, memory, args.rate_limit)
                    for index, (duration, status) in enumerate(samples)
                )
                output.flush()
                valid = [duration for duration, status in samples if status == "200"]
                if valid:
                    p95 = statistics.quantiles(valid, n=20, method="inclusive")[-1] if len(valid) > 1 else valid[0]
                    print(f"{run + 1}: median {statistics.median(valid):.1f}ms, P95 {p95:.1f}ms, "
                          f"{len(samples) - len(valid)} errors", flush=True)
                else:
                    print(f"{run + 1}: {len(samples)} errors, no successful requests", flush=True)
    finally:
        check(admin.post(base + "/api/admin/end_exam", timeout=10))


def checkpoint(args):
    base = args.base.rstrip("/")
    admin = admin_session(base, os.environ["EXAMIDE_ADMIN_TOKEN"])
    mode = check(admin.get(base + "/api/admin/exam/status", timeout=10)).json()["sqlite_sync"]
    exam_id = "recovery_" + uuid4().hex
    students = [("ss" + uuid4().hex[:10]) for _ in range(args.clients)]
    codes = stage_roster(base, admin, students)
    check(admin.post(base + "/api/admin/start_exam", json={"exam_data": load_exam("python", exam_id)}, timeout=10))
    clients = connect_students(base, codes)
    acknowledged = {}
    history = {}

    def save(client):
        name, session = client
        code = f"# {name} checkpoint {round_number}"
        start = time.perf_counter()
        try:
            response = session.post(base + "/api/client/save_code", json={
                "exam_id": exam_id, "answers": [{"question_id": "q1", "code": code}]
            }, timeout=40)
        except requests.RequestException:
            return name, None
        if response.ok:
            return name, {"code": code, "ack_epoch": time.time(),
                          "latency_ms": round((time.perf_counter() - start) * 1000, 3)}
        return name, None

    for round_number in range(1, args.rounds + 1):
        for name, value in parallel(clients, save):
            if value is not None:
                acknowledged[name] = value
                history.setdefault(name, {})[value["code"]] = value["ack_epoch"]
        args.output.write_text(json.dumps({
            "exam_id": exam_id, "sqlite_sync": mode, "students": students, "codes": codes,
            "acknowledged": acknowledged, "history": history,
        }), encoding="utf-8")
        if round_number < args.rounds:
            time.sleep(10)
    print(f"{len(acknowledged)}/{len(students)} students have an acknowledged snapshot")


def recover(args):
    data = json.loads(args.input.read_text(encoding="utf-8"))
    base = args.base.rstrip("/")
    start = time.perf_counter()
    recovered = 0
    valid_sessions = 0
    lost_seconds = []
    unmatched_snapshots = 0
    for name, student in connect_students(base, data["codes"]):
        exam = check(student.get(base + "/api/client/exam/status", timeout=10)).json()
        if exam["exam"].get("exam_id") == data["exam_id"] and exam["state"] in {"running", "paused", "ended"}:
            valid_sessions += 1
        snapshot = check(student.get(base + "/api/client/my_codes", timeout=10)).json().get("q1", {})
        acknowledged = data["acknowledged"].get(name)
        if acknowledged:
            code = snapshot.get("code")
            if code == acknowledged["code"]:
                recovered += 1
                lost_seconds.append(0)
                continue
            prior = data.get("history", {}).get(name, {}).get(code)
            if prior is None:
                unmatched_snapshots += 1
            else:
                lost_seconds.append(max(0, acknowledged["ack_epoch"] - prior))
    print(json.dumps({
        "exam_id": data["exam_id"], "student_sessions": valid_sessions, "students": len(data["students"]),
        "sqlite_sync": data.get("sqlite_sync"),
        "exact_snapshots": recovered, "acknowledged_snapshots": len(data["acknowledged"]),
        "max_acknowledged_loss_seconds": max(lost_seconds, default=None),
        "unmatched_snapshots": unmatched_snapshots,
        "verification_ms": round((time.perf_counter() - start) * 1000, 3),
    }))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    perf = sub.add_parser("performance")
    perf.add_argument("base")
    perf.add_argument("language", choices=FUNCTION)
    perf.add_argument("strategy", choices=("cold", "warm-single", "warm-batch"))
    perf.add_argument("--clients", type=int, default=10)
    perf.add_argument("--warmups", type=int, default=3)
    perf.add_argument("--repeats", type=int, default=30)
    perf.add_argument("--output", type=Path, required=True)
    perf.add_argument("--rate-limit", choices=("on", "off"), default="on")
    seed = sub.add_parser("checkpoint")
    seed.add_argument("base")
    seed.add_argument("--clients", type=int, default=60)
    seed.add_argument("--rounds", type=int, default=1)
    seed.add_argument("--output", type=Path, required=True)
    verify = sub.add_parser("recover")
    verify.add_argument("base")
    verify.add_argument("--input", type=Path, required=True)
    args = parser.parse_args()
    {"performance": performance, "checkpoint": checkpoint, "recover": recover}[args.command](args)
