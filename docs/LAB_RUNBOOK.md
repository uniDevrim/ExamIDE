# ExamIDE lab measurement runbook

Run H1 performance on a native Ubuntu Docker host and H2 recovery on an isolated Ubuntu stack and a disposable VM. Use synthetic rosters throughout. Run one experiment at a time on the measurement host. This procedure covers the measurements and acceptance criteria in [PLAN.md](../PLAN.md). Use the [lab setup guide](LAB_SETUP.md) to prepare the host and images.

| Study | Required workload | Evidence |
| --- | --- | --- |
| H1 preview | Three strategies × four client counts × three languages, with 3 warm-ups and 30 measured rounds per cell | 36 cells, 51,300 measured requests, error counts, median and P95, host and container resource samples, pool activity and phase timings |
| H1 grading | Two runs of the same Python fixture with 90 students, 3 questions, 2 public and 10 hidden cases per question | 90 complete results per run, score comparison, per-student timing, close-to-results time, worker times and pool usage |
| H2 process crash | 60 autosaving clients and 30 backend SIGKILL trials in each SQLite mode | 60 aggregate trial rows with recovery counts, observed draft loss and time to HTTP health |
| H2 VM power cut | 60 autosaving clients and 10 hard cuts in each SQLite mode | 20 aggregate trial rows, controller event and acknowledgement logs, VM storage configuration and time to HTTP health |

## 1. Prepare the native Ubuntu host

Run these Bash blocks from a lab checkout with no deployment `.env` file. Use the same Git revision, hardware, Docker runtime and image IDs for both H1 grading conditions. Record any change to that configuration as a separate run.

```bash
set -euo pipefail
umask 077
cd "$(git rev-parse --show-toplevel)"
export LAB_RUN="$(date -u +%Y%m%dt%H%M%Sz)"
export EVIDENCE="$HOME/examide-evidence/$LAB_RUN"
mkdir -p "$EVIDENCE"/{preview,grading,process,vm}
python3 -m venv "$EVIDENCE/venv"
source "$EVIDENCE/venv/bin/activate"
python -m pip install -r backend/requirements.txt

unset COMPOSE_PROJECT_NAME EXAMIDE_GRADER_IMAGE_ID EXAMIDE_GRADER_IMAGE_REF
export EXAMIDE_ADMIN_TOKEN=smoke-only-examide-admin-code
export EXAMIDE_CONTAINER_RUNTIME=runc EXAMIDE_SQLITE_SYNC=FULL
export EXAMIDE_EXECUTION_SLOTS=4 EXAMIDE_COMPILE_SLOTS=4
export EXAMIDE_POOL_SIZE=4 EXAMIDE_RUN_POOL_SIZE=4 EXAMIDE_COMPILE_POOL_SIZE=4
export EXAMIDE_PREVIEW_SLOTS=48 EXAMIDE_GRADING_WORKERS=4
export EXAMIDE_AUTO_PAUSE_ON_RESTART=0 EXAMIDE_BACKUP_DIR=''

wait_for_doctor() {
  local log="$1" attempt
  shift
  for (( attempt=1; attempt<=30; attempt++ )); do
    if "$@" exec -T backend examide doctor --scope service 2>&1 | tee -a "$log"; then
      return 0
    fi
    sleep 2
  done
  return 1
}

{
  date -u --iso-8601=seconds
  git rev-parse HEAD
  git status --short
  uname -a
  cat /etc/os-release
  lscpu
  free -m
  lsblk -o NAME,TYPE,SIZE,ROTA,FSTYPE,MOUNTPOINTS
  df -h "$EVIDENCE"
  timedatectl status
  python --version
  python -m pip freeze
  docker context show
  docker version
  docker compose version
  docker info --format 'cgroups={{.CgroupDriver}}/{{.CgroupVersion}} runtime={{.DefaultRuntime}} storage={{.Driver}} runtimes={{json .Runtimes}}'
  env | LC_ALL=C grep -E '^EXAMIDE_(CONTAINER_RUNTIME|SQLITE_SYNC|EXECUTION_SLOTS|COMPILE_SLOTS|POOL_SIZE|RUN_POOL_SIZE|COMPILE_POOL_SIZE|PREVIEW_SLOTS|GRADING_WORKERS|AUTO_PAUSE_ON_RESTART|BACKUP_DIR)=' | sort
} > "$EVIDENCE/environment.txt" 2>&1
```

The smoke override uses a loopback HTTP endpoint and synthetic access credentials. The unlimited override disables Nginx request-rate throttling for the single-host load generator. Application queue and capacity limits still apply. Keep any separate rate-limited experiment in a different output file. The blocks below build images on the preparation host. If the measurement host is offline, load the corresponding project-tagged images from that same revision and use `up --no-build --pull never`. The stock process-crash harness performs its own build on startup and needs its build inputs available.

## 2. Run the H1 preview matrix

1. Build the isolated preview project, pin its grader image and record the image IDs. Use port 5084 throughout this matrix.

   ```bash
   export EXAMIDE_SMOKE_PORT=5084 EXAMIDE_SAVE_GRACE_SECONDS=5
   preview_project="examide-preview-$LAB_RUN"
   export EXAMIDE_GRADER_IMAGE_REF="exam-grader-iso:$preview_project"
   preview=(docker compose -p "$preview_project" -f docker-compose.yml
     -f tests/compose.smoke.yml -f tests/compose.unlimited.yml)
   "${preview[@]}" config --quiet
   "${preview[@]}" build 2>&1 | tee "$EVIDENCE/preview/build.log"
   export EXAMIDE_GRADER_IMAGE_ID="$(docker image inspect "$EXAMIDE_GRADER_IMAGE_REF" --format '{{.Id}}')"
   docker image inspect "$EXAMIDE_GRADER_IMAGE_REF" "$preview_project"-{backend,runner,docker-proxy,nginx} \
     --format '{{json .RepoTags}} {{.Id}}' > "$EVIDENCE/preview/images.txt"
   ```

2. Run all 36 cells. Each cell has its own CSV and log. Keep the output files from a failed attempt and record which cells need a fresh run. Use fresh filenames or a new evidence directory on retry. The preview harness checks the configured strategy and rejects warm-pool hits during cold runs.

   ```bash
   for strategy in cold warm-single warm-batch; do
     export EXAMIDE_EXECUTION_STRATEGY="$strategy"
     "${preview[@]}" up --no-build --pull never -d --wait --wait-timeout 90 2>&1 \
       | tee "$EVIDENCE/preview/$strategy-start.log"
     wait_for_doctor "$EVIDENCE/preview/$strategy-doctor.log" "${preview[@]}"
     for clients in 10 30 60 90; do
       for language in python cpp csharp; do
         cell="$EVIDENCE/preview/$strategy-$language-$clients"
         test ! -e "$cell.csv"
         python -u tests/benchmark.py performance http://127.0.0.1:5084 \
           "$language" "$strategy" --clients "$clients" --warmups 3 --repeats 30 \
           --rate-limit off --docker-project "$preview_project" --output "$cell.csv" \
           2>&1 | tee "$cell.log"
       done
     done
     "${preview[@]}" logs --no-color > "$EVIDENCE/preview/$strategy-compose.log"
   done
   ```

   The readiness check gives the pool time to fill before recording samples. If it still fails, keep the doctor log and resolve the reported check before running cells. The preview client sends synchronous requests and records capacity errors, timeouts and unexpected verdicts. Keep those rows in the cell and in the reported error rate. The CSV queue phase measures the runner's execution queue.

3. Verify the CSV shape, compute the pooled successful-request median and P95 in each cell, and run the round-level comparisons. The script below flags the 60-client warm-batch latency thresholds separately from request failures. Also report the 60-client median and P95 for the other two strategies.

   ```bash
   python - "$EVIDENCE/preview" <<'PY' | tee "$EVIDENCE/preview/cells.json"
   import csv
   import itertools
   import json
   import statistics
   import sys
   from collections import Counter
   from pathlib import Path

   directory = Path(sys.argv[1])
   cells = []
   for strategy, language, clients in itertools.product(
       ("cold", "warm-single", "warm-batch"), ("python", "cpp", "csharp"), (10, 30, 60, 90)
   ):
       with (directory / f"{strategy}-{language}-{clients}.csv").open(newline="") as stream:
           rows = list(csv.DictReader(stream))
       expected = Counter(itertools.product(range(1, 31), range(1, clients + 1)))
       assert Counter((int(r["repeat"]), int(r["client"])) for r in rows) == expected
       assert {(r["strategy"], r["language"], int(r["clients"]), r["rate_limit"]) for r in rows} == {
           (strategy, language, clients, "off")
       }
       statuses = Counter(r["status"] for r in rows)
       latency = [float(r["latency_ms"]) for r in rows if r["status"] == "200"]
       p95 = statistics.quantiles(latency, n=20, method="inclusive")[-1] if len(latency) > 1 else next(iter(latency), None)
       row = dict(strategy=strategy, language=language, clients=clients, requests=len(rows),
                  failures=len(rows) - len(latency), statuses=statuses,
                  median_ms=statistics.median(latency) if latency else None, p95_ms=p95)
       if clients == 60 and strategy == "warm-batch":
           row["target_ms"] = 3000 if language == "python" else 5000
           row["p95_below_target"] = p95 is not None and p95 < row["target_ms"]
       cells.append(row)
   assert sum(row["requests"] for row in cells) == 51300
   print(json.dumps(cells, indent=2))
   PY
   python tests/analyze_runs.py "$EVIDENCE"/preview/{cold,warm-single,warm-batch}-*.csv \
     --replicates 5000 > "$EVIDENCE/preview/strategy-comparisons.json"
   "${preview[@]}" down --volumes --rmi all
   ```

   Save the 36 CSVs and logs, `cells.json`, `strategy-comparisons.json`, the environment and image records, and any failure logs. The analyzer compares cold to each warm strategy within the same language and load, using independent rounds for bootstrap intervals, Cliff's delta and Holm–Bonferroni adjusted permutation p-values. CPU, memory, pool deltas and phase averages are repeated on each client's CSV row. Use one copy per cell and round when summarizing these fields. Report successful-request percentiles alongside errors and mark cells without successful requests. Treat Docker stats as sampled observations and the host readings as measurements of the combined server and load generator.

## 3. Compare 90-student final grading

Use Python in both conditions. The harness generates the same question content and answer for each student. Student identifiers are generated separately for each sitting. Each student should receive 30/30 and pass all 36 cases. Keep the 15 s save grace fixed. The comparison changes worker concurrency and batching together.

1. Build a second isolated project, record its image IDs and pin the grader for both grading runs.

   ```bash
   export EXAMIDE_SMOKE_PORT=5086 EXAMIDE_SAVE_GRACE_SECONDS=15
   grading_project="examide-grading-$LAB_RUN"
   unset EXAMIDE_GRADER_IMAGE_ID
   export EXAMIDE_GRADER_IMAGE_REF="exam-grader-iso:$grading_project"
   grading=(docker compose -p "$grading_project" -f docker-compose.yml
     -f tests/compose.smoke.yml -f tests/compose.unlimited.yml)
   "${grading[@]}" config --quiet
   "${grading[@]}" build 2>&1 | tee "$EVIDENCE/grading/build.log"
   export EXAMIDE_GRADER_IMAGE_ID="$(docker image inspect "$EXAMIDE_GRADER_IMAGE_REF" --format '{{.Id}}')"
   docker image inspect "$EXAMIDE_GRADER_IMAGE_REF" "$grading_project"-{backend,runner,docker-proxy,nginx} \
     --format '{{json .RepoTags}} {{.Id}}' > "$EVIDENCE/grading/images.txt"
   ```

2. Run serial single-case grading with one worker, then parallel batch grading with four workers. Capture the full result and grade CSV while each sitting is available. The 3600 s timeout gives the serial condition room to finish. Record a timeout as a result if the deadline is reached and retain the logs and partial grades.

   ```bash
   for condition in serial parallel; do
     if [[ "$condition" == serial ]]; then
       export EXAMIDE_EXECUTION_STRATEGY=warm-single EXAMIDE_GRADING_WORKERS=1
     else
       export EXAMIDE_EXECUTION_STRATEGY=warm-batch EXAMIDE_GRADING_WORKERS=4
     fi
     out="$EVIDENCE/grading/$condition"
     mkdir "$out"
     printf 'strategy=%s\nworkers=%s\nsave_grace_s=%s\n' \
       "$EXAMIDE_EXECUTION_STRATEGY" "$EXAMIDE_GRADING_WORKERS" "$EXAMIDE_SAVE_GRACE_SECONDS" > "$out/settings.txt"
     "${grading[@]}" up --no-build --pull never -d --wait --wait-timeout 90
     wait_for_doctor "$out/doctor.log" "${grading[@]}"
     rc=0
     python -u tests/grade_benchmark.py http://127.0.0.1:5086 --clients 90 --timeout 3600 \
       2> "$out/benchmark.stderr" | tee "$out/benchmark.json" || rc=$?
     "${grading[@]}" logs --no-color > "$out/compose.log"
     PYTHONPATH="$PWD/tests" python - "$out" <<'PY'
   import csv
   import json
   import os
   import sys
   from datetime import datetime
   from pathlib import Path
   from live_smoke import admin_session, check

   out = Path(sys.argv[1])
   base = "http://127.0.0.1:5086"
   admin = admin_session(base, os.environ["EXAMIDE_ADMIN_TOKEN"])
   control = base + "/api/admin"
   state = check(admin.get(control + "/exam/status", timeout=10)).json()
   exam_id = state["exam"]["exam_id"]
   assert exam_id.startswith("grading_"), exam_id
   path = f"{control}/exam/{exam_id}"
   for name, url in (
       ("exam-status.json", control + "/exam/status"),
       ("grading-summary.json", path + "/grading"),
       ("results.json", path + "/results"),
       ("grades.csv", path + "/grades.csv"),
       ("metrics-after.json", control + "/metrics"),
   ):
       (out / name).write_bytes(check(admin.get(url, timeout=30)).content)
   results = json.loads((out / "results.json").read_text())
   with (out / "student-timings.csv").open("w", newline="") as stream:
       writer = csv.writer(stream)
       writer.writerow(["student_id", "submitted_at", "grading_started_at", "graded_at", "worker_seconds", "submission_to_grade_seconds"])
       for result in results:
           submitted = result.get("submitted_at")
           finished = result.get("graded_at")
           elapsed = (datetime.fromisoformat(finished) - datetime.fromisoformat(submitted)).total_seconds() if submitted and finished else None
           writer.writerow([result["student_id"], submitted, result.get("grading_started_at"), finished,
                            result.get("grading_seconds"), elapsed])
   PY
     if (( rc != 0 )); then
       printf 'Condition %s ended with exit code %d\n' "$condition" "$rc" >&2
       exit "$rc"
     fi
     "${grading[@]}" down --volumes
   done
   ```

3. Verify equivalent grades and report the timings. The benchmark's `close_to_results_seconds` includes save grace and polling. `elapsed_seconds` spans the earliest worker start to the latest finish. `grading_seconds` sums worker time across students.

   ```bash
   python - "$EVIDENCE/grading" <<'PY' | tee "$EVIDENCE/grading/comparison.json"
   import json
   import statistics
   import sys
   from pathlib import Path

   root = Path(sys.argv[1])
   comparison = {}
   for mode in ("serial", "parallel"):
       out = root / mode
       results = json.loads((out / "results.json").read_text())
       assert len(results) == len({r["student_id"] for r in results}) == 90
       for result in results:
           assert (result["score"], result["max_points"], result["passed_tests"], result["total_tests"]) == (30, 30, 36, 36)
           assert {q["question_id"] for q in result["questions"]} == {"q1", "q2", "q3"}
           assert all(q["score"] == q["max_points"] == 10 and len(q["tests"]) == 12
                      for q in result["questions"])
       summary = json.loads((out / "benchmark.json").read_text())
       assert summary["strategy"] == ("warm-single" if mode == "serial" else "warm-batch")
       worker_times = [r["grading_seconds"] for r in results]
       comparison[mode] = dict(summary, score_verified=len(results), save_grace_seconds=15,
                               student_worker_median_seconds=statistics.median(worker_times),
                               student_worker_p95_seconds=statistics.quantiles(worker_times, n=20, method="inclusive")[-1])
   print(json.dumps(comparison, indent=2))
   PY
   docker image rm "$EXAMIDE_GRADER_IMAGE_REF" "$grading_project"-{backend,runner,docker-proxy,nginx}
   ```

   Retain the raw JSON and CSV, per-student timing, settings, logs and `comparison.json`. Compare close-to-results time, worker wall time, summed worker time and the runtime-pool hit and miss counts. Use the run as a paired workload comparison and label both conditions with their actual worker and batching settings.

## 4. Run 30 backend process crashes per SQLite mode

1. On the native Ubuntu host, start with port 5085 available and the performance projects stopped. The harness varies the fault delay with a recorded seed. It uses a 3 s save grace and a loopback unlimited-rate project. It kills only the backend process container and tries existing student sessions after restart.

   ```bash
   unset EXAMIDE_GRADER_IMAGE_ID EXAMIDE_GRADER_IMAGE_REF
   export EXAMIDE_EXECUTION_STRATEGY=warm-batch EXAMIDE_GRADING_WORKERS=4
   export EXAMIDE_AUTO_PAUSE_ON_RESTART=0 EXAMIDE_BACKUP_DIR=''
   python -u tests/fault_injection.py --clients 60 --trials 30 --seed 2209 \
     --port 5085 --output "$EVIDENCE/process/trials.csv" \
     2>&1 | tee "$EVIDENCE/process/console.log"
   ```

2. Check `trials.csv` for exactly 30 rows numbered 1–30 in each of NORMAL and FULL, each with 60 clients. Save the CSV, console log and environment record. Keep any partial CSV and traceback. The harness writes only completed trials, so record aborts and retry attempts separately.

3. Report session recovery, exact acknowledged-draft recovery, unmatched snapshots, worst known acknowledged loss and time from the kill request to HTTP health. Report an unmatched draft as unknown loss. The stock process harness retains per-trial aggregates and its seed. It does not export individual acknowledgement histories.

## 5. Run 10 hard cuts per SQLite mode

Use a persistent, disposable KVM/libvirt guest with a private test disk and a known SSH endpoint. Use a controller outside the guest for the autosave clients, evidence and hard-cut commands. The example uses guest port 5083 and controller port 5092 over SSH. Enable Docker at guest boot and confirm the test stack resumes on a normal reboot during setup. Use the same guest, disk cache configuration, image IDs and loopback wiring for NORMAL and FULL.

1. In the guest, check out the recorded revision and build the dedicated project once. Use the guest's own repo directory. Verify the Docker service starts automatically. Save the grader image ID for both modes.

   ```bash
   set -euo pipefail
   cd "$(git rev-parse --show-toplevel)"
   git rev-parse HEAD
   systemctl is-enabled docker
   unset COMPOSE_PROJECT_NAME EXAMIDE_GRADER_IMAGE_ID
   export EXAMIDE_GRADER_IMAGE_REF=exam-grader-iso:examide-vm-durability
   export EXAMIDE_SMOKE_PORT=5083 EXAMIDE_SAVE_GRACE_SECONDS=3
   export EXAMIDE_EXECUTION_STRATEGY=warm-batch EXAMIDE_GRADING_WORKERS=4
   export EXAMIDE_CONTAINER_RUNTIME=runc EXAMIDE_EXECUTION_SLOTS=4 EXAMIDE_COMPILE_SLOTS=4
   export EXAMIDE_POOL_SIZE=4 EXAMIDE_RUN_POOL_SIZE=4 EXAMIDE_COMPILE_POOL_SIZE=4
   export EXAMIDE_AUTO_PAUSE_ON_RESTART=0 EXAMIDE_BACKUP_DIR=''
   vm=(docker compose -p examide-vm-durability -f docker-compose.yml
     -f tests/compose.smoke.yml -f tests/compose.unlimited.yml)
   "${vm[@]}" config --quiet
   "${vm[@]}" build
   export EXAMIDE_GRADER_IMAGE_ID="$(docker image inspect "$EXAMIDE_GRADER_IMAGE_REF" --format '{{.Id}}')"
   docker image inspect "$EXAMIDE_GRADER_IMAGE_REF" examide-vm-durability-{backend,runner,docker-proxy,nginx} \
     --format '{{json .RepoTags}} {{.Id}}'
   ```

   Save the guest revision, disk and filesystem configuration, Docker version and image IDs in the controller's evidence directory. Retain the `EXAMIDE_*` exports and `vm` array in the guest setup shell or reapply them after a reboot. Set the mode below before each series. Run this once with `NORMAL`, then again with `FULL` after the controller finishes the first ten trials. Keeping the same named volume between modes is sufficient because the harness checks a fresh exam ID every trial.

   ```bash
   export EXAMIDE_SQLITE_SYNC=NORMAL
   "${vm[@]}" up --no-build --pull never -d --wait --wait-timeout 90
   "${vm[@]}" exec -T backend examide doctor --scope service
   curl --fail --silent --show-error --output /dev/null http://127.0.0.1:5083/healthz
   ```

2. On the controller, use the same repository revision and prepare the Python environment and evidence directory as in section 1. Set these two site-specific values to your disposable domain and SSH login. Verify the domain UUID and its attached disks before running the script, and ensure controller port 5092 is free. Save the actual domain XML, including cache mode and disk backing.

   ```bash
   export VM_NAME=examide-powercut-test
   export VM_SSH=lab@examide-powercut.test
   export VM_UUID="$(virsh -c qemu:///system domuuid "$VM_NAME")"
   virsh -c qemu:///system dominfo "$VM_UUID" | tee "$EVIDENCE/vm/domain.txt"
   virsh -c qemu:///system domblklist "$VM_UUID" --details | tee "$EVIDENCE/vm/disks.txt"
   virsh -c qemu:///system dumpxml "$VM_UUID" --inactive > "$EVIDENCE/vm/domain.xml"
   virsh -c qemu:///system version > "$EVIDENCE/vm/hypervisor.txt"
   ssh -o BatchMode=yes "$VM_SSH" 'hostname; uname -a; lsblk -f; docker version; docker compose version' \
     > "$EVIDENCE/vm/guest.txt"
   ```

   The controller issues `virsh destroy` followed by `virsh start --force-boot` on that UUID. This removes guest power without an OS shutdown while preserving the persistent disk. The hypervisor and physical storage stay powered. Keep virtualization and storage-cache parameters with the results. [libvirt virsh documentation](https://www.libvirt.org/manpages/virsh.html#destroy)

3. Save this controller helper outside the checkout. It reuses the repository crash trial's 60-client, 10-second autosave workload. A local SSH forward keeps the app on guest loopback. The event log records fault and boot times, the first HTTP 204, acknowledged revisions and the results of recovery reads with the original sessions.

   ```bash
   cat > "$EVIDENCE/vm/powercut.py" <<'PY'
   import json
   import os
   import random
   import subprocess
   import sys
   import time
   from datetime import datetime, timezone
   from pathlib import Path

   import requests
   import fault_injection as faults

   mode = sys.argv[1]
   assert mode in ("NORMAL", "FULL")
   output = Path(os.environ["EVIDENCE"]) / "vm"
   base = "http://127.0.0.1:5092"
   target, uuid = os.environ["VM_SSH"], os.environ["VM_UUID"]
   virsh = ["virsh", "-c", "qemu:///system"]
   assert subprocess.check_output([*virsh, "domname", uuid], text=True).strip() == os.environ["VM_NAME"]
   trial_number = 0
   tunnel = None

   def event(kind, **details):
       with (output / f"{mode}-{trial_number:02d}-events.jsonl").open("a") as stream:
           print(json.dumps(dict(kind=kind, utc=datetime.now(timezone.utc).isoformat(),
                                 monotonic_s=time.monotonic(), **details)), file=stream)

   def disconnect():
       global tunnel
       if tunnel is not None and tunnel.poll() is None:
           tunnel.terminate()
           tunnel.wait(timeout=10)
       tunnel = None

   def wait_for_health(url):
       global tunnel
       deadline = time.monotonic() + 180
       while time.monotonic() < deadline:
           if tunnel is None or tunnel.poll() is not None:
               tunnel = subprocess.Popen([
                   "ssh", "-NT", "-o", "BatchMode=yes", "-o", "ConnectTimeout=3",
                   "-o", "ExitOnForwardFailure=yes", "-L", "127.0.0.1:5092:127.0.0.1:5083", target,
               ], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
               time.sleep(0.25)
           try:
               if tunnel.poll() is None and requests.get(url + "/healthz", timeout=1).status_code == 204:
                   event("http_health")
                   return
           except requests.RequestException:
               pass
           time.sleep(0.25)
       raise RuntimeError("Guest HTTP did not return within 180 seconds")

   def power_control(*command):
       if command == ("kill", "-s", "SIGKILL", "backend"):
           event("cut_requested", domain_uuid=uuid)
           subprocess.run([*virsh, "destroy", uuid], check=True, timeout=30)
           event("cut_completed")
           disconnect()
       elif command == ("start", "backend"):
           event("boot_requested")
           subprocess.run([*virsh, "start", uuid, "--force-boot"], check=True, timeout=60)
       else:
           raise ValueError(command)

   create_student_session = faults.student_session

   def student_session(url, student, code):
       session = create_student_session(url, student, code)
       post, get = session.post, session.get

       def recording_post(path, **kwargs):
           response = post(path, **kwargs)
           if path.endswith("/save_code") and response.ok:
               event("ack", student=student, draft=kwargs["json"]["code"])
           return response

       def recording_get(path, **kwargs):
           response = get(path, **kwargs)
           if path.endswith("/exam/status"):
               exam = (response.json().get("exam") or {}).get("exam_id") if response.ok else None
               event("session", student=student, status=response.status_code, exam_id=exam)
           elif path.endswith("/my_codes"):
               draft = response.json().get("q1", {}).get("code") if response.ok else None
               event("recovered_draft", student=student, status=response.status_code, draft=draft)
           return response

       session.post, session.get = recording_post, recording_get
       return session

   faults.wait_for_health = wait_for_health
   faults.student_session = student_session
   delays = random.Random(2209)
   try:
       with (output / f"{mode}-trials.jsonl").open("x", buffering=1) as summaries:
           wait_for_health(base)
           for trial_number in range(1, 11):
               admin = faults.admin_session(base, faults.ADMIN_CODE)
               status = faults.check(admin.get(base + "/api/admin/exam/status", timeout=10)).json()
               assert status["sqlite_sync"] == mode and status["state"] in ("idle", "ended"), status
               delay = delays.uniform(0, 10.5)
               event("trial_started", sqlite_sync=mode, delay_s=delay)
               result = dict(mode=mode, trial=trial_number, fault="vm_power_cut",
                             **faults.trial(base, power_control, 60, delay))
               line = json.dumps(result)
               print(line, file=summaries)
               print(line, flush=True)
   finally:
       disconnect()
   PY

   PYTHONPATH="$PWD/tests" python -u "$EVIDENCE/vm/powercut.py" NORMAL \
     2>&1 | tee "$EVIDENCE/vm/NORMAL-console.log"
   ```

4. In the guest, reapply the settings from step 1 with `EXAMIDE_SQLITE_SYNC=FULL` and recreate the backend using the same `up` command. Run the doctor and health checks again. Then run the controller for FULL.

   ```bash
   PYTHONPATH="$PWD/tests" python -u "$EVIDENCE/vm/powercut.py" FULL \
     2>&1 | tee "$EVIDENCE/vm/FULL-console.log"
   for mode in NORMAL FULL; do
     test "$(wc -l < "$EVIDENCE/vm/$mode-trials.jsonl")" -eq 10
   done
   ```

   Retain both JSONL summaries, the per-trial event files, the console logs and the saved VM configuration. For an aborted trial, preserve its controller logs and capture guest Docker logs and `journalctl -b -u docker` after restart. Inspect the durable state before restoring from a backup or discarding the guest volume. Record the failed attempt separately. Time to health for these trials includes guest boot and SSH tunnel recovery. Use the event timestamps to report cut-to-boot and boot-to-HTTP intervals separately if needed.

## 6. Close out the evidence

1. Check the trial counts and account for every failed request and incomplete run. Generate the H2 summary on the controller after the native process CSV and VM results are in the same evidence directory.

   ```bash
   python - "$EVIDENCE" <<'PY' | tee "$EVIDENCE/recovery-summary.json"
   import csv
   import json
   import statistics
   import sys
   from pathlib import Path

   root = Path(sys.argv[1])
   with (root / "process/trials.csv").open(newline="") as stream:
       process = list(csv.DictReader(stream))
   summary = []
   for mode in ("NORMAL", "FULL"):
       process_rows = [row for row in process if row["mode"] == mode]
       vm_rows = [json.loads(line) for line in (root / f"vm/{mode}-trials.jsonl").read_text().splitlines()]
       for fault, rows, count in (("process_SIGKILL", process_rows, 30), ("vm_power_cut", vm_rows, 10)):
           assert sorted(int(row["trial"]) for row in rows) == list(range(1, count + 1))
           assert all(row["mode"] == mode and int(row["clients"]) == 60 for row in rows)
           exact = sum(int(row["exact_acknowledged_drafts"]) for row in rows)
           sessions = sum(int(row["sessions_recovered"]) for row in rows)
           unmatched = sum(int(row["unmatched_drafts"]) for row in rows)
           losses = [float(row["max_acknowledged_loss_seconds"]) for row in rows
                     if row["max_acknowledged_loss_seconds"] not in ("", None)]
           health = [float(row["backend_recovery_ms"]) for row in rows]
           summary.append(dict(
               fault=fault, mode=mode, trials=count, eligible_acknowledged_drafts=60 * count,
               exact_drafts=exact, original_sessions=sessions, unmatched_drafts_or_sessions=unmatched,
               worst_known_loss_seconds=max(losses, default=None), loss_unknown_for_unmatched=bool(unmatched),
               health_ms=dict(min=min(health), median=statistics.median(health), max=max(health)),
           ))
   print(json.dumps(summary, indent=2))
   PY
   ```

   Report NORMAL and FULL separately for each fault type. The denominator includes all 60 clients because the trial requires an acknowledged baseline draft from every client before injecting a fault. A trial with unmatched data has an unknown worst-case loss. Keep failed and incomplete attempts alongside the completed-trial summary.
2. Save the command settings, UTC run times, Git SHA, image IDs and test-host details with the raw files and summaries. Compare H1's 60-client preview percentiles with the `<3 s` Python and `<5 s` compiled targets. Include failure counts alongside the percentiles. Label the VM storage and hypervisor configuration and keep process crashes and guest hard cuts in separate result series.
3. After collecting evidence, run `"${vm[@]}" down --volumes --rmi all` in the guest setup shell. Verify the remaining test resources by project or policy scope on each Docker host. Use the project name from `process/console.log` for the process harness.

   ```bash
   project=examide-vm-durability # Set this to the specific experiment project on this host.
   docker ps -a --filter "label=com.docker.compose.project=$project"
   docker ps -a --filter "label=examide.policy.scope=$project"
   docker network ls --filter "label=com.docker.compose.project=$project"
   docker volume ls --filter "label=com.docker.compose.project=$project"
   ```
