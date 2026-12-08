        /* ─────────────────────────────────────
           Exam Actions
        ───────────────────────────────────── */
        async function applyExamAction(action, body) {
            try {
                const response = await fetch('/api/admin/' + action, {
                    method: 'POST',
                    headers: body ? { 'Content-Type': 'application/json' } : {},
                    body: body ? JSON.stringify(body) : undefined
                });
                const result = await response.json();
                if (!response.ok) throw new Error(result.error || 'İşlem başarısız.');
                if (result.exam_id) globalExamId = result.exam_id;
                await restoreExamState();
                if (action === 'end_exam') loadResults();
            } catch (error) {
                showToast(error.message, 'danger');
            }
        }

        function startExam() {
            return applyExamAction('start_exam', {
                language: loadedFile?.data?.language || 'python',
                exam_data: loadedFile?.data || null
            });
        }

        function pauseExam() {
            return applyExamAction('pause_exam');
        }

        function resumeExam() {
            return applyExamAction('resume_exam');
        }

        function confirmEndExam() {
            document.getElementById('confirmModal').classList.add('visible');
        }

        function closeConfirmModal() {
            document.getElementById('confirmModal').classList.remove('visible');
        }

        async function endExam() {
            closeConfirmModal();
            await applyExamAction('end_exam');
        }

        // Close modal on overlay click
        document.getElementById('confirmModal').addEventListener('click', function (e) {
            if (e.target === this) closeConfirmModal();
        });


        /* ─────────────────────────────────────
           Sayfa Yenileme: Exam State Geri Yükle
        ───────────────────────────────────── */
        async function restoreExamState() {
            try {
                const res = await fetch('/api/admin/exam/status');
                if (!res.ok) return;
                const status = await res.json();

                const state    = status.state;
                const exam     = status.exam || {};
                const questions = status.questions || {};
                const qCount   = Object.keys(questions).length;

                if (state === 'idle') return; // Geri yüklenecek bir şey yok

                // ── examState'i geri al ──
                examState = state;
                jsonLoaded = true;
                globalExamId = exam.exam_id || 'exam_001';

                // ── Dosya yükleme göstergesini restore et ──
                if (exam.name) {
                    questionCount = qCount;
                    loadedFile = { name: `${exam.name} (sunucudan)`, data: null, questions };

                    document.getElementById('fileLoaded').classList.add('visible');
                    document.getElementById('fileLoadedName').textContent = exam.name;
                    document.getElementById('fileLoadedMeta').textContent =
                        `${qCount} soru • ${exam.language || ''} • Sunucudan yüklendi`;

                    document.getElementById('questionsInfo').style.display = 'flex';
                    document.getElementById('qCount').textContent = qCount;
                }

                // ── Badge & butonlar ──
                setExamStateBadge(state);
                updateButtons();

                // ── Elapsed timer'ı restore et ──
                const timerEl  = document.getElementById('elapsedTimer');
                const statusEl = document.getElementById('examStatusTimer');

                stopTimer();
                if (state === 'running') {
                    // started_at + elapsed hesapla
                    if (status.started_at) {
                        const startedAt  = new Date(status.started_at);
                        examStartTime    = startedAt.getTime();
                        pauseOffset = (Date.now() - examStartTime) - status.elapsed_seconds * 1000;

                        timerEl.className    = 'timer-value running';
                        statusEl.textContent = 'Aktif';
                        statusEl.style.color = 'var(--accent-success)';
                        startTimer();
                    }
                } else if (state === 'paused') {
                    timerEl.className    = 'timer-value paused';
                    statusEl.textContent = 'Duraklatıldı';
                    statusEl.style.color = 'var(--accent-warning)';
                } else if (state === 'ended') {
                    timerEl.className        = 'timer-value';
                    timerEl.style.color      = 'var(--accent-danger)';
                    statusEl.textContent     = 'Sona Erdi';
                    statusEl.style.color     = 'var(--accent-danger)';
                }

                showToast(`Sınav durumu geri yüklendi: ${state === 'running' ? 'Devam ediyor' : state === 'paused' ? 'Duraklatılmış' : 'Sona Erdi'}`, 'info');

            } catch (e) {
                console.warn('restoreExamState hatası:', e);
            }
        }

