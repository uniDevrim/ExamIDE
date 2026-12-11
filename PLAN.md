# ExamIDE implementation and verification plan

Use this plan to finish the LAN exam platform in priority order. Start by running the baseline and checking outstanding correctness issues. The next major feature is reference-solution variants and question pools. Record results under **Verification**, identifying the commit, environment, workload, and outstanding dependencies.

## Repository and delivery

| Handoff reference | Value |
| --- | --- |
| Repository | https://github.com/uniDevrim/ExamIDE.git |
| Implementation baseline on `varol` and `origin/varol` | `d294e283c51d9fd0ff2c750a29016c879a89d6df` — exam timing controls and process review |
| Previous implementation commits | `0ff3a43` — Docker policy and execution measurement · `4db1b1a` — final drafts and grading hardening |
| Protected `master` at handoff | `8612c8e895ab64c027ddc150419cf70557c72a27` |

Work on the existing `varol` branch. Record the actual local and live remote tips, index and working-tree status, and hashes of `to-do.txt` and `report.md` at the start of each delivery. Inspect intervening commits and carry them forward. Leave `master`, both protected files, and unrelated user edits untouched. Deliver one new conventional commit per requested delivery. Stage explicit paths and push only to `origin/varol` with a normal fast-forward push.

## Scope and baseline

- **Previously verified.** The last implementation recorded 55 passing backend tests, Chromium smoke tests, full Docker exams for all three languages with research export, and a live grader policy audit. Existing features include final-draft recovery, parallel grading, warm pools, personal and class extensions, restart auto-pause, edit-event review, similarity comparison, grade CSV, and the pre-exam consent flow. See the historical results below for limitations.
- **Explicitly open in the earlier plan.** Reference solutions, question pools, instructor regrading, retention tooling, the per-language sandbox suite, the full lab deployment guide, native Linux performance and crash matrices, VM power-cut trials, and the approved pilot.
- **Additional master-prompt requirements.** The detailed instructor, student, export, and operations requirements below also come from the original implementation prompt. Read `README.md` and trace each requirement through its real entry point and tests before marking it complete or scheduling a change. Implement missing behavior and add coverage for verified gaps.
- **Compatibility.** Preserve existing exam JSON, stable question IDs, the `python`, `cpp`, and `csharp` identifiers, roster login and reconnect, admin CSRF, playback, and exam-scoped data. Keep student-facing messages in Turkish with stable machine-readable API error codes. Research participation and integrity signals must never affect marks.

## 1. Correctness, isolated execution, and recovery

- Recheck deadline, pause, question-switch, page-hide, and reconnect saves, including intentional deletions, late/stale save ordering, and each student's final-save grace. Verify deadline warnings, atomic grading claims, retry and stale-claim recovery, batch fallback, Python per-case driver errors, and enforcement of the displayed memory limit. Check public preview, custom input, private grading, and separation of infrastructure failures from student outcomes.
- Preserve single-use containers, bounded pools and queues, isolated compilation, non-root execution, network isolation, dropped capabilities, read-only root, bounded scratch space, PID/CPU limits, 64–512 MiB runtime profiles, and the 512 MiB compiler profile. Keep the Docker control network restricted to the scoped policy proxy and pinned grader image. The host owns scoring, recursive comparison with numeric tolerance, and hidden expectations. A result frame from a process shared with student code cannot authenticate the verdict.
- Complete the defensive sandbox matrix with at least 20 applicable checks per language. Use configuration inspection, bounded fixtures, and host-side assertions for resource limits, isolation, confidentiality, diagnostics, deadlines, and cleanup. Identify any checks requiring specialist lab validation. Track per-language coverage separately from the 23 previously tested proxy profile rejections.
- Verify cold creation, pool refill and hit/miss metrics, compile concurrency, queue position, retry/backoff, and queue/acquisition/compile/run timings through the API and benchmark outputs. Exercise mixed public and hidden cases and repeated runs. Document how the unlimited-rate Compose override changes measurement conditions.
- Preserve SQLite WAL, the 30-second busy timeout, and configurable NORMAL/FULL modes. Verify durable state transitions, the 10-second changed-answer autosave, and the separate optional 60-second verified SQLite backup during an exam. Exercise backup rotation, startup integrity failure on a disposable copy, documented draft recovery, queued local edits on reconnect, and the two restart clock policies.

## 2. Reference-solution variants and question pools

- Extend `backend/variants.py`, exam startup/recovery, student routes, the builder, and grading together. Add sandboxed instructor reference solutions and deterministic generators for bounded integers, lists, and strings. Preserve existing integer templates, explicit public cases, and legacy exam defaults.
- Support question pools per slot, deterministic test ordering, and optional per-student subsets of hidden cases. Persist each student's sitting, stable question IDs, generated inputs, selected cases, and reference outputs. Validate cached results before grading. Surface reference failures to instructors and keep affected grades pending for resolution.
- Enforce the same assignment for status, preview, custom input, save, submission, recovery, playback, and grading. Keep reference source and private expectations out of student environments, responses, and diagnostics.
- **Acceptance.** Exercise two students and two sittings, invalid pool/generator definitions, a failed reference run, an unassigned question request, and backend recreation between preview and submission. Compare realized question IDs, inputs, and shared public-case results before and after restart.

## 3. Instructor workflows

- **Regrade and manual override.** Correct a test or expectation and regrade one, selected, or all submissions from retained work. Preserve the original result, version the correction, audit the actor and reason, and make retries idempotent. Support a commented per-question override. Display the effective score and adjustment history in results and exports. Test a regrade following an override.
- **Student actions and live monitor.** Support reopening a submission, forced submission, session lock or revocation, and access-code reset. Integrate with time extensions, deadlines, grade jobs, and audit history. Show online status using the 15-second last-seen threshold, submission status, current question, run/test attempts, flags, and age of the last save.
- **Builder and scoring.** Round-trip public/hidden cases, function and stdin/stdout questions, variables, reference solutions, pools, shuffle and research settings, resources and time limits, points, difficulty, and per-language starter code. Add sandbox dry-run validation before starting a reference-based exam. Support weighted cases, all-or-nothing scoring, zero for compile errors, and manual-review questions. Retain legacy scoring and single-language defaults. Track per-question language selection as optional.
- **Archive and exports.** Make past sittings independently selectable for results, playback, and export. Migrate legacy submission files idempotently and test two sittings with the same student. Verify CSV and add XLSX for student number, given name, surname, per-question scores, total, submission/grading timestamps, and flag count. Reconcile exported scores with stored adjustments.

## 4. Student experience and data lifecycle

- Exercise saved/answered indicators, last-save time, connection status, custom stdin, keyboard navigation, font size, remembered theme, and Turkish diagnostics through the browser. Map reported error lines to student source and give actionable feedback for a conflicting C++ `main()` or missing C# `Solution`.
- Verify versioned, exam-configurable disclosure and voluntary, initially unticked research consent before the exam. Record timestamps and support withdrawal until the export cutoff. Disclose integrity monitoring to all students and preserve access for students who decline research.
- Implement exam-scoped retention with a preview of affected records. Cover snapshots, edit and process events, JSONL mirrors, grade work, roster identities, IPs, backups, and Nginx logs. Support the configured final-grade retention policy, record deletion counts, and document key destruction and the retention clock (the proposal specifies six months after the final report). Prove on synthetic data that purging an eligible sitting preserves another sitting in full.
- Validate ProgSnap2 structure, consent filtering, and absence of direct identifiers and IPs across code and metadata. Preserve HMAC-SHA256 pseudonyms. Support sequential `OGR_01` identifiers ordered by HMAC, and scan code against roster identifiers with documented redaction or warning behavior.

## 5. Deployment and operations

- Write `docs/LAB_SETUP.md` in Turkish. Cover native Ubuntu/Docker, `runc` and `runsc`, rootless or user-namespace configuration, LAN binding, certificate distribution to Windows PCs, kiosk and firewall setup, and offline image build/save/load. Include pool warm-up, backup paths, clock sync, and a pre-exam checklist. Confirm Monaco, Bootstrap, icons, and fonts work offline through same-origin assets and system fallbacks.
- Provide an `examide doctor` entry point for secrets (without printing values), TLS, Docker, pinned image digests, disk space, database integrity, grader health, pool readiness, and local assets. Exercise the documented commands wherever the environment permits.
- Finish request-ID-based structured logging and admin metrics for pool use, queue depth, latency percentiles, database writes, and grading backlog. Support an optional HTTP-to-HTTPS redirect while preserving HTTPS and loopback bind defaults.

## 6. Measurements and research handoff

| Study | Required run | Evidence to retain |
| --- | --- | --- |
| H1 preview latency | Cold, warm single-case, and warm batch × 10/30/60/90 clients × three languages. Run 3 warm-ups and 30 measured repeats in each of the 36 cells. | Errors, median/P95, CPU, memory, pool hits and phase timings. Compare native Linux 60-client P95 against <3 s interpreted and <5 s compiled. |
| H1 final grading | Compare serial and parallel/batched grading on the same 90-student × 3-question × 10-hidden-case fixture, with the same public cases and hardware. | Correct results, per-student and total time, worker time, save grace, and pool usage. The historical one-student serial result uses a different workload. |
| H2 durability | For each of NORMAL and FULL, use 60 autosaving synthetic clients, 30 process crashes, and 10 power cuts on a disposable VM. | Recovered sessions and acknowledged drafts, worst observed loss window, and time to health. Report process and VM trials separately. |
| H3 process review | Rerun 40 labeled edit streams with separate calibration and validation sets. | Per-rule and combined precision, recall, and F1. Label synthetic results and assess real-world validity during the approved pilot. |

Use the existing `tests/factorial.py`, `tests/benchmark.py`, `tests/grade_benchmark.py`, `tests/fault_injection.py`, `tests/review_scenarios.py`, and `tests/analyze_runs.py`. Prepare reproducible analysis for bootstrap intervals, Cliff's delta, and Holm–Bonferroni correction where applicable.

The research team owns advisor confirmation, institutional approval and consent, the 30-person rehearsal, the 60–90-person pilot, data disposal, and publication. For each external milestone still pending, record the prerequisite, procedure, expected output, and acceptance criterion. Keep report consistency notes here or in the delivery handoff, covering offline assets, sandbox guarantees, HTTPS, load generation, SQLite/JSONL roles, HMAC pseudonyms, and which measurements have actually run. Leave the local `report.md` untouched.

## 7. Acceptance and delivery checks

1. **Application.** Run `python -m unittest discover -s tests -v` at baseline and after behavioral changes. The Windows checkout has `.test-venv\env\Scripts\python.exe`. Run JavaScript syntax checks on changed scripts and validate Compose configuration against the final tree.
2. **Live workflows.** Use an isolated disposable Compose project and synthetic identities. Run `tests/browser_smoke.cjs`, `tests/live_smoke.py` for all three languages with research export, and `tests/audit_sandbox.py`. Exercise login, exam transitions, preview, save/restore, submission, playback, restart, and new instructor workflows. Check archive and retention isolation. Verify cleanup of resources created for the run.
3. **Evidence.** Record the environment, commands, workloads, test counts, observed results and pending external checks. Distinguish a runnable harness, a desktop smoke result, and a completed native Linux experiment.
4. **Git.** Inspect the full diff and staged paths, run `git diff --cached --check`, compare protected-file hashes, and create one commit on `varol`. Verify its parent and the one-commit range. Push with `git push --no-follow-tags origin refs/heads/varol:refs/heads/varol`. Confirm the live remote tip equals local HEAD, both master tips retain their starting values, and protected-file content and Git status match the baseline. Return the full commit hash, delivered changes, checks run, and outstanding evidence.

## Verification

### Reference solutions, instructor workflow and data lifecycle

- The delivery started on `varol` at `8ec58160883b08d54da67869bae1fb0e235d0453`, one plan-only commit after the implementation baseline. Local and live `varol` agreed. Both `master` tips were `8612c8e895ab64c027ddc150419cf70557c72a27`. The index was empty, `to-do.txt` was modified, and `report.md` was untracked. Their starting SHA-256 digests were `17f349921c455be2625cd852a70880ec3bd1885b1ea0e982701c8d23676d3b48` and `e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855`.
- `python -m unittest discover -s tests -v` had 55 baseline tests and the delivery suite had 62 passing tests on Python 3.12.13 for Windows. New coverage includes two students over two sittings, restart-stable generated inputs and public results, refusal of unassigned answers, reference failure without a mark, regrade after override, archive selection and exports, consent cutoff and redaction, corrupt SQLite startup, and retention with a shared backup. The synthetic purge preserved the other sitting's draft and the current-session pointer.
- Headless Chromium exercised a reference preview on both sides of a backend recreation, restart auto-pause, save retry and final flush, keyboard question navigation, saved and answered indicators, remembered theme and font size, custom stdin, consent, and past-sitting playback. External browser requests were blocked. Separate complete Docker exams used all three languages with a sandboxed hidden reference and research export. The host and service doctor checks passed with a synthetic certificate and pinned test image. Compose configuration checks passed with the redirect and unlimited-rate overrides.
- The Docker policy proxy independently rejected 23 modified profiles. The per-language audit on Docker Desktop checked 24 configuration properties for each of Python, C++ and C#, plus bounded execution deadlines, the 1 MiB output cap, input streaming, the private-expectation boundary, host verdicts and container removal. Linux cgroup enforcement under contention and the lab's `runsc` and namespace configurations still need native verification.
- The Docker Desktop process-crash smoke used 60 synthetic clients and one backend SIGKILL per SQLite mode. Both modes recovered all 60 sessions and acknowledged drafts with a maximum observed acknowledged loss of 0 s. Time to HTTP health was 3.093 s in NORMAL and 3.110 s in FULL.
- The reduced Docker Desktop factorial used two clients, one warm-up and one measured round for each combination of three languages and three strategies. All 18 measured requests succeeded. With the unlimited-rate override, cold used four fresh runtime containers per cell, warm single-case hit four pooled runtime containers, and warm batch hit two. The CSV recorded Docker container CPU and memory samples and queue, acquisition, compile and run phases wherever applicable. Native host CPU and memory samples require Linux.
- `python -m tests.review_scenarios` used 20 calibration and 20 validation sessions. On validation, the combined synthetic results were precision 1.00, recall 1.00 and F1 1.00. Individual precision / recall / F1 were block insertion 1.00 / 0.60 / 0.75, paste 1.00 / 0.10 / 0.18, post-focus insertion 1.00 / 0.20 / 0.33, and writing rate 1.00 / 0.40 / 0.57.
- New Nginx access logs omit IPs and raw paths. Request IDs connect edge, app and runner events. SQLite remains the source for state and acknowledged drafts. JSONL is a recovery mirror. ProgSnap2 uses HMAC-SHA256 or sequential labels ordered by HMAC and scans source for roster identifiers and IP literals. The first successful export closes consent changes. Laboratory operation still requires reviewing exported free text and disposing of legacy logs, external backups and encryption keys under the institutional policy.
- Public reference cases display their generated input in the question and their expected output after a public preview. The pre-exam dry run uses one generated input per authored reference. A failure on another input leaves that submission pending instructor review. Per-question language selection remains optional future work.

#### Required lab evidence

| Milestone | Prerequisite and procedure | Output and acceptance |
| --- | --- | --- |
| Native deployment and sandbox | Provision an isolated Ubuntu host and Windows clients using [the Turkish lab guide](docs/LAB_SETUP.md). Exercise the deployment runtime and namespace, verify HTTPS trust and offline assets over the student VLAN, then rerun the three-language audit with cgroup observation. | Record hardware, runtime, namespace, image digest, Windows/browser versions and actual memory, PID and CPU enforcement. Confirm the default bind, selected redirect, and disposal and restore procedures. |
| H1 previews and grading | Run the 36-cell preview matrix with the specified repeats on the native Linux host. Benchmark the same 90-student fixture in serial single-case and parallel batch modes, retaining identical public cases and hardware. The unlimited-rate override is for synthetic load generators sharing one source IP. | Publish errors, phase timings, CPU, memory, pool activity, bootstrap intervals, Cliff's delta and Holm-adjusted results. Check the 60-client P95 thresholds and identical final grades across grading modes. |
| H2 recovery | Run 30 backend crashes and 10 disposable VM power cuts per SQLite mode with 60 autosaving clients. Keep the recorded save acknowledgements and time-to-health measurements. | Publish separate process and power-cut recovery rates and worst acknowledged loss windows for NORMAL and FULL. |
| H3 and human-subject milestones | Obtain advisor confirmation, institutional approval and approved consent materials. Rehearse with 30 participants, then run the approved 60–90-person pilot and apply the approved retention schedule. | Retain rehearsal issue records, de-identified pilot metrics, measured review validity and a disposal record. Compare actual review precision, recall and F1 with synthetic results before publication. |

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
