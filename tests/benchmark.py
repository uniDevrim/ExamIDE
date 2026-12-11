"""Collect synthetic performance and recovery observations on a dedicated exam stack."""

import argparse
import csv
import json
import os
import platform
import statistics
import subprocess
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


def grader_metrics(base, admin):
    return check(admin.get(base + "/api/admin/metrics", timeout=10)).json()["execution"]


def grader_deltas(before, after):
    counters = before["counters"], after["counters"]
    deltas = {}
    for phase in ("compile", "run"):
        for name in ("pool_hits", "pool_misses", "containers_created"):
            key = f"{phase}_{name}"
            deltas[key] = counters[1].get(key, 0) - counters[0].get(key, 0)
        hits = deltas[f"{phase}_pool_hits"]
        attempts = hits + deltas[f"{phase}_pool_misses"]
        deltas[f"{phase}_pool_hit_rate"] = round(hits / attempts, 4) if attempts else ""
    for name in ("queue_wait_ms", "container_acquire_ms", "compile_ms", "run_ms"):
        old, new = (metrics["timings"].get(name, {}) for metrics in (before, after))
        count = new.get("count", 0) - old.get("count", 0)
        total = new.get("total_ms", 0) - old.get("total_ms", 0)
        deltas[f"mean_{name}"] = round(total / count, 3) if count > 0 else ""
    return deltas


class DockerStats:
    def __init__(self, project):
        self.project = project
        self.stop = threading.Event()
        self.thread = None
        self.data = {}
        self.error = None

    def __enter__(self):
        if self.project:
            self.thread = threading.Thread(target=self.sample, daemon=True)
            self.thread.start()
        return self

    def __exit__(self, *_exc):
        self.stop.set()
        if self.thread:
            self.thread.join()
        if self.error:
            raise RuntimeError("Docker stats failed during measurement") from self.error

    @staticmethod
    def docker(*args):
        return subprocess.check_output(["docker", *args], text=True, timeout=12,
                                       stderr=subprocess.PIPE).splitlines()

    def sample(self):
        try:
            while not self.stop.is_set():
                for label in (f"com.docker.compose.project={self.project}", f"examide.policy.scope={self.project}"):
                    ids = self.docker("ps", "-q", "--filter", "label=" + label)
                    if ids:
                        # Sample project services separately so exited sandbox containers cannot spoil their sample.
                        result = subprocess.run(
                            ["docker", "stats", "--no-stream", "--format", "{{json .}}", *ids],
                            text=True, capture_output=True, timeout=12, check=False,
                        )
                        for row in map(json.loads, result.stdout.splitlines()):
                            if row["CPUPerc"] != "--" and row["MemUsage"] not in {"--", "0B / 0B"}:
                                self.data[row["Name"]] = {"cpu_percent": row["CPUPerc"], "memory": row["MemUsage"]}
                self.stop.wait(0.25)
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            self.error = error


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
    configured = grader_metrics(base, admin)["strategy"]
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
                    # Benchmark preview only so automatic final grading cannot overlap the next cell.
                    "already_saved": True,
                }, timeout=95)
                status = str(response.status_code)
                if response.ok and response.json().get("passed_count") != 2:
                    status = "grader_error"
            except requests.RequestException:
                pass
            return round((time.perf_counter() - start) * 1000, 3), status

        with args.output.open("w", encoding="utf-8", newline="") as output:
            empty_metrics = {"counters": {}, "timings": {}}
            metric_columns = tuple(grader_deltas(empty_metrics, empty_metrics))
            writer = csv.writer(output)
            writer.writerow(("host", "strategy", "language", "clients", "repeat", "client",
                             "latency_ms", "status", "host_cpu_pct", "host_used_mib", "rate_limit",
                             *metric_columns, "docker_container_samples"))
            for run in range(-args.warmups, args.repeats):
                before = system_counters()
                initial = grader_metrics(base, admin)
                with DockerStats(getattr(args, "docker_project", None)) as docker:
                    samples = parallel(students, sample)
                execution = grader_deltas(initial, grader_metrics(base, admin))
                after = system_counters()
                if args.strategy == "cold" and (execution["run_pool_hits"] or execution["compile_pool_hits"]):
                    raise RuntimeError("Cold strategy recorded a warm-pool hit")
                if args.strategy == "cold" and execution["run_containers_created"] < sum(
                    status == "200" for _, status in samples
                ):
                    raise RuntimeError("Cold strategy did not create enough runtime containers")
                if run < 0:
                    continue
                cpu = memory = ""
                if before and after and after[0] > before[0]:
                    cpu = round(100 * (1 - (after[1] - before[1]) / (after[0] - before[0])), 2)
                    memory = round(after[2], 2)
                writer.writerows(
                    (platform.node(), args.strategy, args.language, args.clients, run + 1, index + 1,
                     duration, status, cpu, memory, args.rate_limit,
                     *(execution[column] for column in metric_columns),
                     json.dumps(docker.data, separators=(",", ":")) if docker.project else "")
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
        for _ in range(65):
            if not check(admin.get(base + "/api/admin/exam/status", timeout=10)).json()["pending_close"]:
                summary = check(admin.get(base + f"/api/admin/exam/{exam_id}/grading", timeout=10)).json()
                if summary["pending"] == 0:
                    break
            time.sleep(1)
        else:
            raise RuntimeError("The synthetic exam did not finish closing")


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
    perf.add_argument("--docker-project", help="Also sample the specified Compose project's containers")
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
