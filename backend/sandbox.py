"""Single-use, network-disabled Docker execution for submissions."""

import json
import math
import os
import secrets
import socket
import struct
import threading
import time
from collections import Counter, defaultdict, deque
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from contextvars import ContextVar

from . import driver_generator
from .telemetry import log

LANGUAGES = ("python", "cpp", "csharp")
IMAGE = "exam-grader-iso"
OUTPUT_LIMIT = 1024 * 1024
ARTIFACT_LIMIT = 8 * 1024 * 1024
LABEL = "examide.execution"
USER = "10001:10001"
IDLE_LIFETIME = 180
WARM_REFRESH = 150
CSHARP_RUNTIME = b'''{"runtimeOptions":{"tfm":"net8.0",
"framework":{"name":"Microsoft.NETCore.App","version":"8.0.0"}}}'''


class SandboxUnavailable(Exception):
    pass


class OutputLimitExceeded(Exception):
    pass


def compare_output(actual, expected):
    if type(actual) is bool or type(expected) is bool:
        return type(actual) is type(expected) and actual == expected
    if isinstance(actual, (int, float)) and isinstance(expected, (int, float)):
        if type(expected) is int:
            return actual == expected
        try:
            return math.isclose(actual, expected, rel_tol=1e-5, abs_tol=1e-8)
        except OverflowError:
            return actual == expected
    if isinstance(actual, list) and isinstance(expected, list):
        return len(actual) == len(expected) and all(
            compare_output(a, b) for a, b in zip(actual, expected)
        )
    if isinstance(actual, dict) and isinstance(expected, dict):
        return actual.keys() == expected.keys() and all(
            compare_output(value, expected[key]) for key, value in actual.items()
        )
    if isinstance(actual, str) and isinstance(expected, str):
        return actual.replace("\r\n", "\n").strip() == expected.replace("\r\n", "\n").strip()
    if isinstance(actual, str) or isinstance(expected, str):
        try:
            if isinstance(actual, str):
                return compare_output(json.loads(actual), expected)
            return compare_output(actual, json.loads(expected))
        except (ValueError, RecursionError):
            return False
    return actual == expected


def parse_results(payload, nonce, count):
    prefix = nonce.encode("ascii") + b"\n"
    if not payload.startswith(prefix):
        raise ValueError("Invalid result frame")
    def finite_float(value):
        number = float(value)
        if not math.isfinite(number):
            raise ValueError("Invalid result number")
        return number

    rows = json.loads(payload[len(prefix):], parse_float=finite_float, parse_constant=finite_float)
    if not isinstance(rows, list) or len(rows) != count:
        raise ValueError("Wrong result count")
    for index, row in enumerate(rows):
        if not isinstance(row, dict) or type(row.get("index")) is not int or row["index"] != index:
            raise ValueError("Invalid result index")
        if any(not isinstance(row.get(field, ""), str) for field in ("stdout", "message", "error_type")):
            raise ValueError("Invalid result metadata")
        if row.get("status") == "success" and "output" in row:
            continue
        if row.get("status") != "error":
            raise ValueError("Invalid result status")
    return rows


DEFAULT_RUN_MEMORY = 128
MIN_RUN_MEMORY = 64
MAX_RUN_MEMORY = 512
MIB = 1024 * 1024
# CoreCLR's W^X allocator truncates a sparse anonymous file to 2 TiB on startup.
MAX_FILE_BYTES = 2 * 1024**4


def configured_runtime():
    runtime = os.getenv("EXAMIDE_CONTAINER_RUNTIME", "runc")
    if runtime not in {"runc", "runsc"}:
        raise ValueError("EXAMIDE_CONTAINER_RUNTIME must be runc or runsc")
    return runtime


def container_config(phase, memory_mib=DEFAULT_RUN_MEMORY, *, runtime=None):
    memory = f"{512 if phase == 'compile' else memory_mib}m"
    return {
        "command": ["sleep", str(IDLE_LIFETIME)],
        "privileged": False,
        "auto_remove": True,
        "init": True,
        "user": USER,
        "network_mode": "none",
        "cap_drop": ["ALL"],
        "security_opt": ["no-new-privileges:true"],
        "read_only": True,
        "tmpfs": {
            "/tmp": "rw,nosuid,nodev,noexec,size=32m,mode=1777",
            "/work": f"rw,nosuid,nodev,exec,size={96 if phase == 'compile' else min(96, memory_mib // 2)}m,mode=0700,uid=10001,gid=10001",
        },
        "working_dir": "/work",
        "mem_limit": memory,
        "memswap_limit": memory,
        "pids_limit": 64,
        "cpu_period": 100000,
        "cpu_quota": 100000,
        "runtime": runtime or configured_runtime(),
        "ulimits": [
            {"Name": "nofile", "Soft": 256, "Hard": 256},
            {"Name": "core", "Soft": 0, "Hard": 0},
            {"Name": "fsize", "Soft": MAX_FILE_BYTES, "Hard": MAX_FILE_BYTES},
        ],
        "labels": {"created_by": LABEL},
        "environment": {
            "HOME": "/work", "DOTNET_CLI_HOME": "/work",
            "DOTNET_NOLOGO": "1", "DOTNET_CLI_TELEMETRY_OPTOUT": "1",
            "PYTHONDONTWRITEBYTECODE": "1",
        },
    }


def docker_create_config(api, image, phase, memory_mib=DEFAULT_RUN_MEMORY, *, runtime=None):
    config = container_config(phase, memory_mib, runtime=runtime)
    process = {key: config.pop(key) for key in ("command", "user", "working_dir", "labels", "environment")}
    payload = api.create_container_config(image=image, host_config=api.create_host_config(**config), **process)
    return {key: value for key, value in payload.items() if value is not None}


class Sandbox:
    def __init__(self):
        self.strategy = os.getenv("EXAMIDE_EXECUTION_STRATEGY", "warm-batch")
        if self.strategy not in {"cold", "warm-single", "warm-batch"}:
            raise ValueError("Invalid EXAMIDE_EXECUTION_STRATEGY")
        self.capacity = max(1, int(os.getenv("EXAMIDE_EXECUTION_SLOTS", "4")))
        self.pools = {phase: deque() for phase in ("compile", "run")}
        pool_size = os.getenv("EXAMIDE_POOL_SIZE") or str(self.capacity)
        self.pool_sizes = {phase: max(0, int(os.getenv(f"EXAMIDE_{phase.upper()}_POOL_SIZE") or pool_size))
                           for phase in self.pools}
        if self.strategy == "cold":
            self.pool_sizes = dict.fromkeys(self.pools, 0)
        compile_slots = max(1, min(self.capacity, int(os.getenv("EXAMIDE_COMPILE_SLOTS") or self.capacity)))
        self.compile_slots = threading.BoundedSemaphore(compile_slots)
        self.pool_lock = threading.Lock()
        self.condition = threading.Condition()
        self.waiting = deque()
        self.active = 0
        self.stop = threading.Event()
        self.client = None
        self.client_lock = threading.Lock()
        self.maintainer = None
        self.refill = threading.Event()
        self.metrics_lock = threading.Lock()
        self.counters = Counter()
        self.timing_counts = Counter()
        self.timing_totals = Counter()
        self.samples = defaultdict(lambda: deque(maxlen=1024))
        self.trace = ContextVar("sandbox_trace", default=None)

    def connect(self):
        import docker

        with self.client_lock:
            if self.client is None:
                client = docker.from_env(timeout=15)
                self.client = client
            return self.client

    def start(self):
        if self.maintainer is None and any(self.pool_sizes.values()):
            self.maintainer = threading.Thread(target=self.maintain, daemon=True)
            self.maintainer.start()

    def maintain(self):
        with ThreadPoolExecutor(max_workers=min(8, max(2, self.capacity * 2))) as workers:
            while not self.stop.is_set():
                self.refill.clear()
                with self.pool_lock:
                    now = time.monotonic()
                    expired = []
                    for ready in self.pools.values():
                        while ready and ready[0][1] <= now:
                            expired.append(ready.popleft()[0])
                    missing = [phase for phase, ready in self.pools.items()
                               for _ in range(self.pool_sizes[phase] - len(ready))]
                for container in expired:
                    self.count("pool_recycles")
                    workers.submit(self.remove, container)
                tasks = [workers.submit(self.fill_pool, phase) for phase in missing]
                failures = sum(not task.result() for task in tasks)
                if failures:
                    self.stop.wait(2)
                else:
                    self.refill.wait(0.25)
            for container in self.drain_pools():
                workers.submit(self.remove, container)

    def fill_pool(self, phase):
        if self.stop.is_set():
            return True
        try:
            container = self.create_container(phase)
        except Exception:
            self.count("pool_refill_errors")
            return False
        with self.pool_lock:
            if not self.stop.is_set():
                self.pools[phase].append((container, time.monotonic() + WARM_REFRESH))
                return True
        self.remove(container)
        return True

    def count(self, name):
        with self.metrics_lock:
            self.counters[name] += 1

    @contextmanager
    def timed(self, name):
        start = time.monotonic()
        try:
            yield
        finally:
            milliseconds = (time.monotonic() - start) * 1000
            with self.metrics_lock:
                self.samples[name].append(milliseconds)
                self.timing_counts[name] += 1
                self.timing_totals[name] += milliseconds
            trace = self.trace.get()
            if trace is not None:
                trace[name] += milliseconds

    @contextmanager
    def log_execution(self, language, memory_mib):
        trace = Counter()
        token = self.trace.set(trace)
        try:
            yield
        finally:
            self.trace.reset(token)
            log("sandbox_execution", language=language, memory_mib=memory_mib,
                **{key: round(value, 2) for key, value in trace.items()})

    def metrics(self):
        with self.pool_lock:
            pools = {phase: {"ready": len(ready), "target": self.pool_sizes[phase]}
                     for phase, ready in self.pools.items()}
        with self.condition:
            active, queued = self.active, len(self.waiting)
        with self.metrics_lock:
            counters = dict(self.counters)
            timings = {}
            for name, samples in self.samples.items():
                ordered = sorted(samples)
                timings[name] = {
                    "count": self.timing_counts[name], "total_ms": round(self.timing_totals[name], 2),
                    "p50_ms": round(ordered[math.ceil(0.50 * len(ordered)) - 1], 2),
                    "p95_ms": round(ordered[math.ceil(0.95 * len(ordered)) - 1], 2),
                }
        return {"strategy": self.strategy, "pools": pools, "active": active, "queued": queued,
                "counters": counters, "timings": timings}

    def create_container(self, phase, memory_mib=DEFAULT_RUN_MEMORY):
        image = os.getenv("EXAMIDE_GRADER_IMAGE", IMAGE)
        client = self.connect()
        config = docker_create_config(client.api, image, phase, memory_mib)
        container_id = client.api.create_container_from_config(config)["Id"]
        self.count(f"{phase}_containers_created")
        try:
            container = client.containers.get(container_id)
            container.start()
        except Exception:
            try:
                client.api.remove_container(container_id, force=True)
            except Exception:
                pass
            raise
        return container

    @contextmanager
    def slot(self):
        ticket = object()
        with self.condition:
            self.waiting.append(ticket)
            try:
                with self.timed("queue_wait_ms"):
                    available = self.condition.wait_for(
                        lambda: self.waiting[0] is ticket and self.active < self.capacity,
                        timeout=20,
                    )
                if not available:
                    self.count("queue_timeouts")
                    raise SandboxUnavailable("Execution queue timed out")
                self.active += 1
            finally:
                self.waiting.remove(ticket)
                self.condition.notify_all()
        try:
            yield
        finally:
            with self.condition:
                self.active -= 1
                self.condition.notify_all()

    @staticmethod
    def remove(container):
        try:
            container.remove(force=True)
        except Exception:
            # Docker may already have removed it or may be recovering.
            pass

    @contextmanager
    def container(self, phase, memory_mib=DEFAULT_RUN_MEMORY):
        from docker.errors import NotFound

        with self.timed("container_acquire_ms"):
            while True:
                with self.pool_lock:
                    ready = self.pools[phase]
                    item = ready.popleft() if self.pool_sizes[phase] and ready and memory_mib == DEFAULT_RUN_MEMORY else None
                    if item:
                        self.refill.set()
                if item is None:
                    self.count(f"{phase}_pool_misses")
                    container = self.create_container(phase, memory_mib)
                    break
                container, expires = item
                if expires <= time.monotonic():
                    self.count("pool_recycles")
                    self.remove(container)
                    continue
                try:
                    container.reload()
                except NotFound:
                    continue
                if container.status == "running":
                    self.count(f"{phase}_pool_hits")
                    break
                self.remove(container)
        try:
            yield container
        finally:
            self.remove(container)

    def close(self):
        self.stop.set()
        self.refill.set()
        if self.maintainer:
            self.maintainer.join(timeout=20)
        for container in self.drain_pools():
            self.remove(container)

    def drain_pools(self):
        with self.pool_lock:
            remaining = [container for ready in self.pools.values() for container, _ in ready]
            for ready in self.pools.values():
                ready.clear()
        return remaining

    def exec(self, container, command, stdin=b"", timeout=10, limit=OUTPUT_LIMIT, env=None):
        api = self.connect().api
        exec_id = api.exec_create(
            container.id, ["timeout", "--kill-after=1s", f"{timeout}s", *command],
            stdin=True, stdout=True, stderr=True, environment=env,
        )["Id"]
        stream = api.exec_start(exec_id, socket=True)
        # Compose uses Docker's TCP proxy. The SDK returns a SocketIO for TCP.
        connection = getattr(stream, "_sock", stream)
        deadline = time.monotonic() + timeout + 2
        buffers = {1: bytearray(), 2: bytearray()}

        def read_exact(size):
            result = bytearray()
            while len(result) < size:
                connection.settimeout(max(0.001, deadline - time.monotonic()))
                data = connection.recv(size - len(result))
                if not data:
                    if result:
                        raise SandboxUnavailable("Truncated Docker stream")
                    return b""
                result.extend(data)
            return result

        try:
            connection.settimeout(max(0.001, deadline - time.monotonic()))
            connection.sendall(stdin)
            connection.shutdown(socket.SHUT_WR)
            while header := read_exact(8):
                channel, size = struct.unpack("!B3xI", header)
                if channel not in buffers:
                    raise SandboxUnavailable("Invalid Docker stream")
                if size > limit - len(buffers[1]) - len(buffers[2]):
                    raise OutputLimitExceeded()
                data = read_exact(size)
                if len(data) != size:
                    raise SandboxUnavailable("Truncated Docker stream")
                buffers[channel].extend(data)
        finally:
            stream.close()
            if connection is not stream:
                connection.close()
        exit_code = api.exec_inspect(exec_id)["ExitCode"]
        if exit_code is None:
            raise SandboxUnavailable("Docker did not report an exit status")
        return exit_code, bytes(buffers[1]), bytes(buffers[2])

    def write_file(self, container, filename, contents):
        code, _, _ = self.exec(
            container, ["sh", "-c", 'umask 077; cat > "$1"', "write", filename], contents,
        )
        if code:
            raise SandboxUnavailable("Could not stage submission")

    def build(self, language, source, function):
        if language == "cpp":
            sources = {"main.cpp": source}
            command = ["g++", "-std=c++17", "-O2", "main.cpp", "-o", "app"]
            artifacts = ["app"]
        else:
            sources = {"Program.cs": source}
            command = ["/usr/local/bin/compile-csharp"]
            artifacts = ["Submission.dll"]
            if function:
                command.append("-main:DriverProgram")

        with self.container("compile") as container:
            for name, contents in sources.items():
                self.write_file(container, name, contents)
            status, stdout, stderr = self.exec(container, command, timeout=15)
            if status:
                return {}, status, stdout, stderr
            files = {}
            for name in artifacts:
                status, contents, stderr = self.exec(container, ["cat", name], limit=ARTIFACT_LIMIT)
                if status:
                    raise SandboxUnavailable("Compiler output is missing")
                files[name.rsplit("/", 1)[-1]] = contents
            if language == "csharp":
                files["Submission.runtimeconfig.json"] = CSHARP_RUNTIME
            return files, 0, b"", b""

    def execute(self, language, source, inputs, *, function=False, timeout=10,
                memory_mib=DEFAULT_RUN_MEMORY, isolate_on_crash=False):
        """Compile once, then consume one runtime container per batch or case."""
        timeout = min(10, max(1, int(timeout)))
        with self.log_execution(language, memory_mib), self.slot():
            files = {"main.py": source.encode("utf-8")}
            command = ["python3", "-I", "/work/main.py"]
            if language != "python":
                with self.compile_slots, self.timed("compile_ms"):
                    files, status, stdout, stderr = self.build(language, source.encode("utf-8"), function)
                if status:
                    return [(status, stdout, stderr, "compile")] * len(inputs)
                command = ["./app"] if language == "cpp" else ["dotnet", "Submission.dll"]

            def run(stdin, nonce):
                with self.container("run", memory_mib) as container:
                    for name, contents in files.items():
                        self.write_file(container, name, contents)
                    if language == "cpp" and self.exec(container, ["chmod", "700", "app"])[0]:
                        raise SandboxUnavailable("Could not stage executable")
                    run_command = command
                    if function:
                        run_command = ["sh", "-c", 'exec 3>&1 1>&2; exec "$@"', "run", *command]
                    try:
                        with self.timed("run_ms"):
                            result = self.exec(
                                container, run_command, stdin, timeout,
                                env={"EXAMIDE_NONCE": nonce} if nonce else None,
                            )
                        return (*result, "run")
                    except OutputLimitExceeded:
                        return 125, b"", b"Output exceeded 1 MiB", "output_limit"
                    except TimeoutError:
                        return 124, b"", b"Execution timed out", "run"

            results = []
            for stdin, nonce in inputs:
                result = run(stdin, nonce)
                if isolate_on_crash and nonce:
                    result = self.recover_batch(run, stdin, nonce, result)
                results.append(result)
            return results

    @staticmethod
    def recover_batch(run, stdin, nonce, result):
        cases = json.loads(stdin)
        if len(cases) <= 1:
            return result
        if result[0] == 0:
            try:
                parse_results(result[1], nonce, len(cases))
                return result
            except (ValueError, RecursionError):
                pass
        rows = []
        for index, case in enumerate(cases):
            isolated_nonce = secrets.token_hex(16)
            status, stdout, stderr, phase = run(json.dumps([case]).encode(), isolated_nonce)
            row = _run_error(status, stdout, stderr, phase)
            if status == 0:
                try:
                    row = parse_results(stdout, isolated_nonce, 1)[0]
                except (ValueError, RecursionError):
                    row = {"status": "error", "error_type": "output_parse",
                           "message": "Fonksiyon sonucu okunamadı."}
            rows.append(dict(row, index=index))
        frame = (nonce + "\n" + json.dumps(rows, ensure_ascii=True) + "\n").encode()
        if len(frame) > OUTPUT_LIMIT:
            for row in rows:
                row.pop("stdout", None)
                row.pop("message", None)
            frame = (nonce + "\n" + json.dumps(rows, ensure_ascii=True) + "\n").encode()
        if len(frame) > OUTPUT_LIMIT:
            return 125, b"", b"Output exceeded 1 MiB", "output_limit"
        return 0, frame, b"", "run"

    def run_code(self, code, language, stdin="", timeout=10, memory_mib=DEFAULT_RUN_MEMORY):
        started = time.monotonic()
        try:
            status, stdout, stderr, _ = self.execute(
                language, code, [(stdin.encode(), None)], timeout=timeout, memory_mib=memory_mib,
            )[0]
        except OutputLimitExceeded:
            status, stdout, stderr = 125, b"", b"Output exceeded 1 MiB"
        if status in (124, 137) and not stderr:
            stderr = b"Execution exceeded a time or memory limit"
        return {"exit_code": status, "stdout": stdout.decode("utf-8", "replace"),
                "stderr": stderr.decode("utf-8", "replace"), "duration": round(time.monotonic() - started, 3)}

    def grade(self, code, language, question, cases, *, final=False):
        if not cases:
            return []
        expected = [case.get("expected", case.get("output", "")) for case in cases]
        results = self.case_outputs(code, language, question, cases, isolate=final)
        for row, target in zip(results, expected):
            error = row["status"] == "error"
            passed = not error and compare_output(row["actual"], target)
            row.update(expected=target, passed=passed)
            if not error:
                row.update(status="passed" if passed else "failed", error_type=None if passed else "wrong_answer")
        return results

    def case_outputs(self, code, language, question, cases, *, isolate=False):
        """Execute input-only cases and decode observed outputs on the host."""
        name = question.get("function_name")
        groups = [[case] for case in cases]
        if name and self.strategy == "warm-batch":
            groups = [cases]
        inputs = []
        for group in groups:
            if name:
                nonce = secrets.token_hex(16)
                inputs.append((json.dumps([{"input": test.get("input", [])} for test in group]).encode(), nonce))
            else:
                value = group[0].get("input", "")
                inputs.append(((value if isinstance(value, str) else json.dumps(value)).encode(), None))
        if name:
            if language == "python":
                code = driver_generator.generate_python_driver(code, name)
            else:
                generate = (driver_generator.generate_cpp_driver if language == "cpp"
                            else driver_generator.generate_csharp_driver)
                code = generate(code, name, question.get("parameters", []), question.get("return_type", ""))

        try:
            runs = self.execute(language, code, inputs, function=bool(name),
                                timeout=question.get("run-time-limit", 10),
                                memory_mib=question.get("memory-limit", DEFAULT_RUN_MEMORY),
                                isolate_on_crash=bool(isolate and name and len(groups) == 1 and len(cases) > 1))
        except OutputLimitExceeded:
            runs = [(125, b"", b"Compiler output exceeded its limit", "output_limit")] * len(groups)
        except Exception as exc:
            raise SandboxUnavailable("Grading service unavailable") from exc

        if len(runs) != len(groups):
            raise SandboxUnavailable("Incomplete execution response")
        results = []
        for group, (_, nonce), (status, stdout, stderr, phase) in zip(groups, inputs, runs):
            if status:
                rows = [_run_error(status, stdout, stderr, phase)] * len(group)
                message = rows[0]["message"]
                if phase == "compile" and name:
                    if language == "cpp" and "main(" in message and "redefinition" in message:
                        rows[0]["message"] = "Bu soruda main() tanımlamayın. Yalnızca istenen fonksiyonu yazın.\n" + message
                    if language == "csharp" and "CS0246" in message and "Solution" in message:
                        rows[0]["message"] = "İstenen metodu Solution sınıfı içinde tanımlayın.\n" + message
            elif nonce:
                try:
                    rows = parse_results(stdout, nonce, len(group))
                except (ValueError, RecursionError):
                    rows = [{"status": "error", "error_type": "output_parse",
                             "message": "Fonksiyon sonucu okunamadı."} for _ in group]
            else:
                rows = [{"status": "success", "output": stdout.decode("utf-8", "replace")}]
            for row in rows:
                results.append({
                    "index": len(results), "actual": row.get("output"), "status": row["status"],
                    "stdout": row.get("stdout", ""), "error_message": row.get("message"),
                    "error_type": row.get("error_type", "runtime") if row["status"] == "error" else None,
                })
        return results


def _run_error(status, stdout, stderr, phase):
    error_type = {"compile": "compilation", "run": "runtime"}.get(phase, phase)
    if phase == "run" and status in (124, 137):
        error_type = "timeout" if status == 124 else "resource_limit"
        if not stderr:
            stderr = "Çalışma süresi veya bellek sınırı aşıldı.".encode()
    return {"status": "error", "error_type": error_type,
            "message": (stderr or stdout).decode("utf-8", "replace")}
