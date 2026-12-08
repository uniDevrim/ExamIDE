        /* ─────────────────────────────────────
           State
        ───────────────────────────────────── */
        let examState = 'idle';   // idle | running | paused | ended
        let loadedFile = null;
        let examActionPending = false;
        let examClosing = false;
        let timerInterval = null;
        let globalExamId = null;


        /* ─────────────────────────────────────
           Button State Manager
        ───────────────────────────────────── */
        function updateButtons() {
            const start = document.getElementById('btnStart');
            const pause = document.getElementById('btnPause');
            const resume = document.getElementById('btnResume');
            const end = document.getElementById('btnEnd');
            const extend = document.getElementById('extendTimeButton');
            const active = examState === 'running' || examState === 'paused';
            document.getElementById('timeExtensionForm').hidden = !active;
            extend.disabled = !active || examActionPending;

            // Reset all
            [start, pause, resume, end].forEach(b => b.disabled = true);

            if (examActionPending) return;
            if (examState === 'idle' || examState === 'ended') {
                start.disabled = examClosing || !loadedFile?.data;
            } else if (examState === 'running') {
                pause.disabled = false;
                end.disabled = false;
            } else if (examState === 'paused') {
                resume.disabled = false;
                end.disabled = false;
            }
        }


        /* ─────────────────────────────────────
           Exam State Badge
        ───────────────────────────────────── */
        function setExamStateBadge(state) {
            const badge = document.getElementById('examStateBadge');
            const text = document.getElementById('examStateText');
            badge.className = `exam-state-badge ${state}`;
            const labels = { idle: 'Bekleniyor', running: 'Devam Ediyor', paused: 'Duraklatıldı', ended: 'Sona Erdi' };
            text.textContent = labels[state] || state;
        }


        /* ─────────────────────────────────────
           Timer
        ───────────────────────────────────── */
        function formatTime(ms) {
            const s = Math.floor(ms / 1000);
            const h = Math.floor(s / 3600);
            const m = Math.floor((s % 3600) / 60);
            const sec = s % 60;
            return [h, m, sec].map(v => String(v).padStart(2, '0')).join(':');
        }

        function startTimer(elapsed, remaining) {
            const timerEl = document.getElementById('elapsedTimer');
            const started = performance.now();
            const limit = remaining >= 0 ? (elapsed + remaining) * 1000 : Infinity;
            timerInterval = setInterval(() => {
                if (examState === 'running') {
                    timerEl.textContent = formatTime(Math.min(limit, elapsed * 1000 + performance.now() - started));
                }
            }, 1000);
        }

        function stopTimer() {
            clearInterval(timerInterval);
            timerInterval = null;
        }


