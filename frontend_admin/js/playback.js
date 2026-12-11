        /* ─────────────────────────────────────
           Unified Code Viewer (İzle)
           - Live code from TimeMachine snapshots (always works)
           - History slider from JSONL files (when available)
        ───────────────────────────────────── */
        let _pbStudentNo      = null;
        let _pbStudentName    = '';
        let _pbExamId         = null;
        let _pbLiveData       = {};       // { "q1": { code, lang, saved_at }, ... }
        let _pbActiveQuestion = null;
        let _pbRefreshInterval = null;
        let playbackSelection = 0;

        // History slider
        let _pbHistoryData    = {};       // { "q1": [{timestamp, code}, ...], ... }
        let _pbHistoryFrames  = [];       // frames for active question
        let _pbHistoryMode    = false;    // false = live, true = history slider
        let playbackInterval  = null;     // auto-play interval

        /**
         * Called by the "İzle" button in the student list.
         */
        async function loadPlayback(studentNo, studentName, examId = globalExamId, archived = false) {
            if (!examId) return;
            _pbStopRefresh();
            const selection = ++playbackSelection;
            _pbStudentNo   = studentNo;
            _pbStudentName = studentName || studentNo;
            _pbExamId      = examId;
            _pbLiveData    = {};
            _pbHistoryData = {};
            _pbHistoryFrames = [];
            _pbActiveQuestion = null;
            _pbHistoryMode = false;

            // Show & scroll to panel
            const panel = document.getElementById('playbackAccordion');
            panel.style.display = 'block';
            panel.classList.add('open');
            panel.scrollIntoView({ behavior: 'smooth' });

            // Set student info
            document.getElementById('playbackStudentName').textContent = _pbStudentName;
            document.getElementById('playbackStudentNo').textContent = _pbStudentNo;
            document.getElementById('playbackStatus').textContent = 'Yükleniyor...';
            document.getElementById('playbackCode').value = '';
            document.getElementById('playbackFlags').replaceChildren();
            document.getElementById('btnModeLive').disabled = archived;
            if (archived) {
                _pbSetHistoryMode();
                return;
            }

            // Show live mode UI, hide history slider
            _pbSetLiveMode();

            await Promise.all([_pbFetchLiveCode(), _pbFetchHistory()]);
            if (selection !== playbackSelection) return;

            // Start auto-refresh (3 seconds)
            let refreshing = false;
            _pbRefreshInterval = setInterval(async () => {
                if (refreshing || selection !== playbackSelection) return;
                refreshing = true;
                try {
                    await _pbFetchLiveCode();
                    if (selection === playbackSelection && _pbHistoryMode) await _pbFetchHistory(true);
                } finally {
                    refreshing = false;
                }
            }, 3000);
        }

        function resetPlayback() {
            ++playbackSelection;
            _pbStopRefresh();
            _pbStudentNo = null;
            _pbExamId = null;
            document.getElementById('playbackAccordion').style.display = 'none';
            document.getElementById('playbackCode').value = '';
        }

        function _pbStopRefresh() {
            if (_pbRefreshInterval) {
                clearInterval(_pbRefreshInterval);
                _pbRefreshInterval = null;
            }
            if (playbackInterval) {
                clearInterval(playbackInterval);
                playbackInterval = null;
            }
            document.getElementById('playIcon').className = 'bi bi-play-fill';
        }

        // ── Live Code (from TimeMachine snapshots — always works) ──────

        async function _pbFetchLiveCode() {
            if (!_pbStudentNo) return;
            const selection = playbackSelection;
            const query = new URLSearchParams({ exam_id: _pbExamId });
            try {
                const res = await fetch(`/api/admin/student/${encodeURIComponent(_pbStudentNo)}/live_code?${query}`);
                if (!res.ok) return;
                const data = await res.json();
                if (selection !== playbackSelection) return;
                _pbLiveData = data;
                _pbRenderTabs();

                // If in live mode, update the code display
                if (!_pbHistoryMode) {
                    _pbShowLiveCode();
                }
            } catch (err) {
                console.warn('[İzle] live fetch error:', err);
            }
        }

        function _pbRenderTabs() {
            const tabsEl = document.getElementById('playbackQuestionTabs');
            // Combine keys from live data and history data
            const allKeys = new Set([
                ...Object.keys(_pbLiveData),
                ...Object.keys(_pbHistoryData)
            ]);
            const keys = [...allKeys].sort();

            if (keys.length === 0) {
                tabsEl.innerHTML = '<span style="color:var(--text-muted);font-size:0.8rem;padding:4px;">Öğrenci henüz kod yazmadı.</span>';
                return;
            }

            // Pick initial tab
            if (!_pbActiveQuestion || !keys.includes(_pbActiveQuestion)) {
                _pbActiveQuestion = keys[0];
            }

            tabsEl.replaceChildren(...keys.map(key => {
                const button = document.createElement('button');
                button.className = 'live-tab-btn';
                button.classList.toggle('active', key === _pbActiveQuestion);
                button.textContent = key.startsWith('q') ? `Soru ${key.slice(1)}` : key;
                button.addEventListener('click', () => _pbSwitchTab(key));
                return button;
            }));
        }

        function _pbSwitchTab(questionId) {
            _pbActiveQuestion = questionId;
            _pbRenderTabs();
            if (_pbHistoryMode) {
                _pbShowHistoryForQuestion(false);
            } else {
                _pbShowLiveCode();
            }
        }

        function _pbShowLiveCode() {
            if (!_pbActiveQuestion || !_pbLiveData[_pbActiveQuestion]) {
                document.getElementById('playbackCode').value = '';
                document.getElementById('playbackStatus').textContent =
                    `${_pbStudentName} · Bu soru için henüz kod yok`;
                return;
            }
            const entry = _pbLiveData[_pbActiveQuestion];
            document.getElementById('playbackCode').value = entry.code || '';
            const ts = entry.saved_at
                ? new Date(entry.saved_at).toLocaleTimeString('tr-TR')
                : '';
            document.getElementById('playbackStatus').textContent =
                `${_pbStudentName} · Canlı · Son kayıt: ${ts}`;
        }

        // ── History (from JSONL files — for slider/playback) ──────────

        async function _pbFetchHistory(preserveCurrentFrame = false) {
            if (!_pbStudentNo || !_pbExamId) return;
            const student = _pbStudentNo;
            const exam = _pbExamId;
            const selection = playbackSelection;
            try {
                const res = await fetch(`/api/admin/playback/${encodeURIComponent(exam)}/${encodeURIComponent(student)}`);
                if (!res.ok) return;
                const data = await res.json();
                if (selection !== playbackSelection) return;
                _pbHistoryData = data.questions || {};
                renderPlaybackFlags(data.flags || []);
                _pbRenderTabs();
                if (_pbHistoryMode) {
                    _pbShowHistoryForQuestion(preserveCurrentFrame);
                }
            } catch (err) {
                // History not available yet — that's fine
            }
        }

        function playbackFlagLabel(kind) {
            const labels = {
                block_insertion: 'Ani kod ekleme', writing_rate: 'Yüksek yazma hızı',
                post_focus_insertion: 'Odak dönüşü sonrası kod ekleme', focus_gap: 'Odak kaybı',
                paste: 'Yapıştırma girişimi', cut: 'Kesme girişimi', copy: 'Kopyalama girişimi',
                reference: 'Sınav kaynağı açıldı', concurrent_login: 'Yeni giriş eski oturumu kapattı',
                ip_change: 'IP adresi değişti', drop: 'Sürükle ve bırak girişimi',
                contextmenu: 'Sağ tık menüsü girişimi', fullscreen_enter: 'Tam ekran açıldı',
                fullscreen_exit: 'Tam ekrandan çıkıldı', window_small: 'Pencere küçüldü', idle: 'Uzun süre işlem yapılmadı'
            };
            return labels[kind] || kind;
        }

        function renderPlaybackFlags(flags) {
            const list = document.getElementById('playbackFlags');
            list.replaceChildren();
            for (const flag of flags) {
                const item = document.createElement('li');
                const detail = flag.seconds !== undefined ? flag.seconds + ' sn' :
                    flag.characters !== undefined ? flag.characters + ' karakter' : '';
                const button = document.createElement('button');
                button.type = 'button';
                button.className = 'btn btn-sm btn-link p-0';
                button.textContent = [
                    new Date(flag.timestamp).toLocaleTimeString('tr-TR'),
                    flag.question_id, playbackFlagLabel(flag.kind), detail
                ].filter(Boolean).join(' · ');
                button.addEventListener('click', () => seekPlaybackFlag(flag));
                item.append(button);
                list.append(item);
            }
        }

        function seekPlaybackFlag(flag) {
            document.getElementById('playbackReviewFlags').open = true;
            if (_pbHistoryData[flag.question_id]?.length) _pbActiveQuestion = flag.question_id;
            _pbRenderTabs();
            _pbSetHistoryMode(false);
            if (!_pbHistoryFrames.length) return;
            const timestamp = Date.parse(flag.timestamp);
            const index = _pbHistoryFrames.findIndex(frame => Date.parse(frame.timestamp) >= timestamp);
            document.getElementById('playbackSlider').value = index < 0 ? _pbHistoryFrames.length - 1 : index;
            onSliderInput();
        }

        function _pbShowHistoryForQuestion(preserveCurrentFrame = false) {
            const slider = document.getElementById('playbackSlider');
            const oldVal = parseInt(slider.value) || 0;
            const oldMax = parseInt(slider.max) || 0;
            const wasAtEnd = oldVal >= oldMax;

            _pbHistoryFrames = (_pbHistoryData[_pbActiveQuestion] || []);
            const newMax = Math.max(0, _pbHistoryFrames.length - 1);
            slider.max = newMax;

            if (_pbHistoryFrames.length === 0) {
                document.getElementById('playbackCode').value = '';
                document.getElementById('playbackStatus').textContent =
                    `${_pbStudentName} · Geçmiş · Kayıt yok`;
                document.getElementById('playbackTime').textContent = '';
                return;
            }

            if (preserveCurrentFrame && !wasAtEnd) {
                slider.value = Math.min(oldVal, newMax);
            } else {
                slider.value = newMax;
            }
            onSliderInput();
        }

        function onSliderInput() {
            if (_pbHistoryFrames.length === 0) return;
            const idx = parseInt(document.getElementById('playbackSlider').value);
            const frame = _pbHistoryFrames[idx];
            if (!frame) return;
            document.getElementById('playbackCode').value = frame.code;
            document.getElementById('playbackTime').textContent =
                `${idx + 1}/${_pbHistoryFrames.length} · ${new Date(frame.timestamp).toLocaleTimeString('tr-TR')}`;
            document.getElementById('playbackStatus').textContent =
                `${_pbStudentName} · Geçmiş · ${_pbHistoryFrames.length} kayıt`;
        }
        document.getElementById('playbackSlider').addEventListener('input', onSliderInput);

        // ── Mode switching ────────────────────────────────────────────

        function _pbSetLiveMode() {
            _pbHistoryMode = false;
            document.getElementById('playbackSliderRow').style.display = 'none';
            document.getElementById('btnModeLive').classList.add('active');
            document.getElementById('btnModeHistory').classList.remove('active');
            document.getElementById('playbackTime').textContent = '';
            _pbShowLiveCode();
        }

        function _pbSetHistoryMode(refresh = true) {
            _pbHistoryMode = true;
            document.getElementById('playbackSliderRow').style.display = 'flex';
            document.getElementById('btnModeHistory').classList.add('active');
            document.getElementById('btnModeLive').classList.remove('active');
            if (refresh) _pbFetchHistory(false);
            else _pbShowHistoryForQuestion(false);
        }

        /* Auto-play for history mode (post-exam review) */
        function togglePlayback() {
            if (_pbHistoryFrames.length === 0) return;
            const icon = document.getElementById('playIcon');
            if (playbackInterval) {
                clearInterval(playbackInterval);
                playbackInterval = null;
                icon.className = 'bi bi-play-fill';
            } else {
                icon.className = 'bi bi-pause-fill';
                playbackInterval = setInterval(() => {
                    let slider = document.getElementById('playbackSlider');
                    let idx = parseInt(slider.value);
                    if (idx < _pbHistoryFrames.length - 1) {
                        slider.value = idx + 1;
                        onSliderInput();
                    } else {
                        clearInterval(playbackInterval);
                        playbackInterval = null;
                        icon.className = 'bi bi-play-fill';
                    }
                }, 500);
            }
        }
