# ExamIDE proposal implementation

This plan maps the research proposal to the existing Flask, Nginx, SQLite and Docker prototype. Preserve student login, the exam JSON format, administrator controls, playback and the existing language identifiers.

## 1. Isolated execution and grading

- Give every run a single-use container. Keep a bounded warm pool and expose a cold-start mode for comparison. Bound execution concurrency, queue wait, wall time and combined output.
- Use network-disabled, non-root containers with no Linux capabilities, no new privileges, a read-only root, bounded scratch space, PID and CPU limits, a configurable 64–512 MiB runtime profile and a 512 MiB compiler profile. Keep the Docker socket on a separate network and remove privileged mode from its proxy.
- Preserve Python, C++ and C# and exercise both function and standard-input questions. Compile separately from execution, and transfer only the build artifacts. Feed cases as input while retaining expected values on the Flask side. Distinguish infrastructure failures from student results and compare structured outputs recursively with the proposal's numeric tolerance.
- Validate the result format and separate it from diagnostic output. The generated function wrapper shares a process with student code, so a descriptor or nonce available inside that process cannot authenticate its behavior. The host must own verdicts, scoring and hidden test expectations. Do not put hidden test results in student responses.
- Verify container configuration, cleanup, repeated runs, timeouts and mixed public/hidden test grading. Record any Linux-only verification that still needs to run.

## 2. Recovery and offline use

- Restore saved exam state and timing on startup. Persist state transitions before acknowledging them, keep SQLite WAL, and allow NORMAL and FULL synchronous modes with a 30-second busy timeout.
- Save changed answers every 10 seconds, including intentional deletions. Flush at the deadline, on pause, on question switches and when the page is hidden. Keep the current JSONL history usable. An optional verified SQLite backup runs every 60 seconds during an active exam.
- Build local assets with locked versions of Monaco, Bootstrap and Bootstrap Icons. Keep runtime browser requests same-origin and use system font fallbacks. Document prebuilding images before disconnecting the lab from the internet.
- Export approved, consenting participants' snapshots as ProgSnap2 archives with keyed pseudonyms and no direct identity or IP fields. Keep research enablement separate from grading. Run format and synthetic-data checks.

## 3. Exam variants and review

- Add opt-in question shuffling with stable question IDs and deterministic per-student variants. Use constrained integer ranges and explicit templates for question text, test inputs and expected values. Render the identical variant for preview and final grading after refresh or restart.
- Record clipboard deterrence and tab/focus events during the exam. Pair these events with server-timestamped snapshots to flag block insertions, typing-rate changes and post-focus jumps in the review interface. Keep signals separate from marks and make the initial 100-character and 400-characters-per-minute thresholds configurable or reviewable.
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

- This implementation passed 37 backend tests, JavaScript syntax checks, and Compose configuration validation. The new tests cover a final draft arriving during the save grace period after restart, stale-save ordering, migration of exam-scoped drafts, atomic grading claims, batch fallback, Python driver error isolation, verified backup rotation, public-test selection, and grade CSV access.
- Headless Chromium passed the browser smoke test against Flask with a stub grader and external browser requests blocked. It verified deadline flush through the recorded result, reconnect messaging, custom input, rules and consent, retry, reload, submission and playback.
- Pending lab runs include live Docker verification of the updated runner, gVisor, 90-student final grading, 60–90-client throughput, C# compilation timings, automated kill/restart and VM power-cut experiments. The Docker Desktop Linux engine was unavailable for this implementation run.
- The policy proxy and adversarial sandbox suite, session hardening, pool metrics, reference solutions and question pools, edit-level review and similarity, instructor regrade and time controls, retention tooling and the full lab deployment guide remain open. The source `report.md` was absent from this checkout.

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
- The full native Linux speed and sandbox assessments, VM power-cut experiments, institutional approvals and real-student pilot remain open.
