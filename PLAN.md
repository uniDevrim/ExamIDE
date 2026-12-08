# ExamIDE proposal implementation

This plan maps the research proposal to the existing Flask, Nginx, SQLite and Docker prototype. Preserve student login, the exam JSON format, administrator controls, playback and the existing language identifiers.

## 1. Isolated execution and grading

- Give every run a single-use container. Keep a bounded warm pool and expose a cold-start mode for comparison. Bound execution concurrency, queue wait, wall time and combined output.
- Use network-disabled, non-root containers with no Linux capabilities, no new privileges, a read-only root, bounded scratch space, PID and CPU limits, a configurable 64–512 MiB runtime profile and a 512 MiB compiler profile. Keep the Docker socket on a separate network behind the policy proxy and scope its operations to the pinned sandbox image and Compose project.
- Preserve Python, C++ and C# and exercise both function and standard-input questions. Compile separately from execution, and transfer only the build artifacts. Feed cases as input while retaining expected values on the Flask side. Distinguish infrastructure failures from student results and compare structured outputs recursively with the proposal's numeric tolerance.
- Validate the result format and separate it from diagnostic output. The generated function wrapper shares a process with student code, so a descriptor or nonce available inside that process cannot authenticate its behavior. The host must own verdicts, scoring and hidden test expectations. Do not put hidden test results in student responses.
- Verify container configuration, cleanup, repeated runs, timeouts and mixed public/hidden test grading. Record any Linux-only verification that still needs to run.

## 2. Recovery and offline use

- Restore saved exam state and timing on startup. Persist state transitions before acknowledging them, keep SQLite WAL, and allow NORMAL and FULL synchronous modes with a 30-second busy timeout.
- Offer automatic restart pause at the last durable checkpoint and instructor-controlled extensions for the whole class or an individual student. Keep each student's deadline and final-save grace period independent.
- Save changed answers every 10 seconds, including intentional deletions. Flush at the deadline, on pause, on question switches and when the page is hidden. Keep the current JSONL history usable. An optional verified SQLite backup runs every 60 seconds during an active exam.
- Build local assets with locked versions of Monaco, Bootstrap and Bootstrap Icons. Keep runtime browser requests same-origin and use system font fallbacks. Document prebuilding images before disconnecting the lab from the internet.
- Export approved, consenting participants' snapshots as ProgSnap2 archives with keyed pseudonyms and no direct identity or IP fields. Keep research enablement separate from grading. Run format and synthetic-data checks.

## 3. Exam variants and review

- Add opt-in question shuffling with stable question IDs and deterministic per-student variants. Use constrained integer ranges and explicit templates for question text, test inputs and expected values. Render the identical variant for preview and final grading after refresh or restart.
- Record clipboard deterrence and tab/focus events during the exam. Pair these events with server-timestamped snapshots to flag block insertions, typing-rate changes and post-focus jumps in the review interface. Keep signals separate from marks and make the initial 100-character and 400-characters-per-minute thresholds configurable or reviewable.
- Persist edit lengths and times with autosave. Show review flags and completed focus gaps across the exam, with links to playback. Screen final answers for token fingerprint similarity and allow an instructor to compare the original code side by side.
- Make final grading idempotent and expose per-question points through authenticated instructor results.

## 4. Measurement and pilot

- Prepare reproducible performance runs for cold start, warm single-test and warm batch execution at 10, 30, 60 and 90 clients, with three languages. Use three warm-up runs and 30 measured repeats per cell. Capture errors, median/P95, CPU and memory. On native Linux, compare the results with the proposal's 60-client targets of 3 seconds interpreted and 5 seconds compiled.
- Compare NORMAL and FULL with 60 autosaving clients. Measure recovery rate, acknowledged snapshot recovery and timing for 30 process crashes and ten VM power-cut simulations per mode. Report the observed loss window and the limits of simulation.
- Use 40 labeled synthetic coding sessions split between calibration and evaluation. Report precision, recall and F1. On authorized lab hardware, record final grading time and collect the measurements required for bootstrap intervals, Cliff's delta and Holm–Bonferroni correction.
- The research team owns university approval, consent, data retention and disposal, the 30-person rehearsal, the 60–90-person pilot and publication. Keep these milestones open until the team can document completion.

## Development acceptance

- Run automated backend checks, JavaScript syntax checks and a Docker-based smoke test when an engine is available.
- Exercise login, start/pause/resume, public preview, save/restore, submission, instructor playback and research export with synthetic identities.
- Record which checks ran and which require the Linux lab.

## Verification

### Exam timing and process review

- Fifty-five backend tests passed. They cover durable class and student extensions, personal deadline grace and grading while another student continues, preservation of paused time after a restart, deduplicated edit metadata, exam-scoped thresholds, timed review flags and authorized similarity comparisons.
- Chromium on the Docker Desktop smoke stack verified class and personal extensions, automatic pause and draft recovery after backend recreation, an edit flag linked to playback, and side-by-side comparison of two final submissions.
- Full Docker smoke exams passed for Python, C++ and C# with research export enabled. The live grader audit also passed.
- The 40-session edit simulator used 20 calibration and 20 validation sessions. The combined rules detected 10 of 10 simulated assisted sessions with zero alerts for the 10 normal validation sessions. Per-rule validation recall was 0.60 for block insertion, 0.20 for post-focus insertion, 0.40 for writing rate, and 0.10 for clipboard paste. These figures describe synthetic scenarios and need validation on pilot data.
- Still open are native Linux performance and crash matrices, VM power-cut verification, the full per-language sandbox suite, reference-solution variants and question pools, instructor regrade and retention tooling, the full lab deployment guide and the approved pilot.

### Docker policy, sessions, performance and recovery

- Forty-nine backend tests passed. New coverage includes the policy allowlist and image pin, administrator and student session revocation, administrator login backoff, review events, CSP, authenticated metrics, concurrent pool refill and shutdown, cold-mode behavior and the preview overflow queue.
- On Docker Desktop, the live policy audit rejected 23 altered create profiles, including privileged and bind-mount requests. It verified four actual resource profiles, streamed input/output and container cleanup. A graceful grader stop drained all eight warm containers. Full synthetic exams in Python, C++ and C# passed through Nginx with research export. Chromium passed the browser smoke with strict CSP, queue status, custom input, reconnect, consent, final draft flush and playback.
- Three fresh C# compile-stage runs per compiler on Docker Desktop gave a 5.38 s median for MSBuild and a 1.44 s median for direct Roslyn. Both used the same small synthetic console program and the policy-controlled compiler profile. This is a local comparison of compile stages.
- The 90-student Python final grading run on Docker Desktop used three questions per student with ten hidden and two public cases each. All 90 results were correct. From exam close to complete results took 66.9 s, including the save grace. The grading workers took 60.9 s from first start to final completion. The runtime pool supplied 226 of 270 containers. On the same three-question fixture for one student, serial single-case grading took 19.17 s and batched grading took 1.53 s, excluding the save grace. The full serial comparison remains open.
- In one four-client Python warm-batch round all four previews succeeded and all four runtime containers came from the ready pool. A reduced factorial smoke ran one Python client for one round per strategy, recorded per-container CPU and memory, and observed two fresh containers with zero pool hits in cold mode. The factorial script defaults to all 36 cells on an isolated stack.
- In one SIGKILL trial per SQLite mode, two out of two sessions and acknowledged drafts recovered in both NORMAL and FULL. From kill initiation to HTTP health, recovery was 3.14 s and 3.08 s respectively on Docker Desktop.
- The local `report.md` copy was empty. Native Linux verification remained open.

### Final-draft implementation

- This implementation passed 37 backend tests, JavaScript syntax checks, and Compose configuration validation. The new tests cover a final draft arriving during the save grace period after restart, stale-save ordering, migration of exam-scoped drafts, atomic grading claims, batch fallback, Python driver error isolation, verified backup rotation, public-test selection, and grade CSV access.
- Headless Chromium passed the browser smoke test against Flask with a stub grader and external browser requests blocked. It verified deadline flush through the recorded result, reconnect messaging, custom input, rules and consent, retry, reload, submission and playback.

### Earlier verification

- Twenty-seven backend tests cover authorization, roster-based reconnect, exam transitions, draft ordering and recovery, grading boundaries, review signals, and the consent-scoped ProgSnap2 v8 archive.
- Docker Desktop integration tests completed Python, C++ and C# exams through Nginx and the separate grader. They covered function and standard-input questions, public previews, private grading, pause/resume, history, local assets and research export. The Python test also exercised the 1 MiB output limit.
- Docker inspection confirmed the backend's separation from the Docker control network, both grader memory profiles, network isolation, non-root execution, read-only roots, PID/CPU limits and the proxy's unprivileged mode.
- Headless Chromium loaded the instructor dashboard, downloaded roster codes, signed in a student, ran a Python preview and restored the answer after the backend was recreated. All external browser requests were blocked. A separate loopback test verified certificate trust and secure cookies over HTTPS, then confirmed that Nginx reached a new backend IP without restarting.
- A grading service outage returned 503 for a preview while autosave and submission stayed available. The queued submission was graded after the service restarted.
- One 30-client Python warm-batch round per condition on Docker Desktop returned 30 successes with throttling disabled (P95 6.77 s). With throttling enabled, all clients shared one source IP and Nginx returned nine 429 responses (P95 4.86 s across 21 successes). These are smoke results on Docker Desktop. The native Linux capacity experiment remains open.
- A process-stop smoke test recovered six out of six acknowledged drafts in each of SQLite FULL and NORMAL mode. This check used synthetic data and one stop per mode.
- One ten-client Python warm-batch smoke round returned zero errors. Its median was 1.33 s and its P95 was 2.03 s on Docker Desktop. It is outside the proposed 60-client native Linux performance experiment.
- The 40-scenario synthetic review check produced validation precision 0.89, recall 0.80 and F1 0.84. Real pilot results require institutional approval and participation.
- The full native Linux speed and sandbox assessments, VM power-cut experiments, institutional approvals, full lab deployment guide and real-student pilot remain open.
