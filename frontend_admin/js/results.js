        // ==========================================
        // Results & Grading
        // ==========================================
        let allResults = [];
        let resultsRequest = 0;

        const resultsExamSelect = document.getElementById('resultsExam');
        const resultExamId = () => resultsExamSelect.value || globalExamId;
        const resultPath = examId => '/api/admin/exam/' + encodeURIComponent(examId);
        for (const [id, extension] of [['downloadGrades', 'csv'], ['downloadGradesXlsx', 'xlsx']]) {
            document.getElementById(id).addEventListener('click', event => {
                event.stopPropagation();
                if (resultExamId()) window.location.assign(resultPath(resultExamId()) + '/grades.' + extension);
            });
        }
        resultsExamSelect.addEventListener('change', loadResults);

        async function loadResultSittings() {
            try {
                const response = await fetch('/api/admin/exams');
                if (!response.ok) throw new Error();
                const sittings = await response.json();
                const active = resultsExamSelect.value;
                resultsExamSelect.replaceChildren(new Option('Etkin oturum', ''), ...sittings.map(sitting =>
                    new Option(`${sitting.name} · ${sitting.exam_id}`, sitting.exam_id)));
                if (sittings.some(sitting => sitting.exam_id === active)) resultsExamSelect.value = active;
            } catch {
                showToast('Oturum arşivi alınamadı.', 'danger');
            }
        }

        const adjustmentForm = document.getElementById('gradeAdjustmentForm');
        adjustmentForm.elements.activity.addEventListener('change', () => {
            for (const field of adjustmentForm.querySelectorAll('[data-grade-field]')) {
                field.hidden = field.dataset.gradeField !== adjustmentForm.elements.activity.value;
            }
        });
        let adjustmentFingerprint;
        let adjustmentRequestId;
        adjustmentForm.addEventListener('submit', async event => {
            event.preventDefault();
            const examId = resultExamId();
            if (!examId) return;
            const status = document.getElementById('gradeAdjustmentStatus');
            const button = adjustmentForm.querySelector('button[type=submit]');
            button.disabled = true;
            try {
                const data = new FormData(adjustmentForm);
                const activity = data.get('activity');
                const question = data.get('question').trim();
                const students = data.get('students').split(',').map(number => number.trim()).filter(Boolean);
                let options;
                if (activity === 'override') {
                    if (students.length !== 1 || !data.get('score')) throw new Error('Bir öğrenci ve puan girin.');
                    options = { question_id: 'q' + question, student_no: students[0], score: Number(data.get('score')) };
                } else {
                    options = { question_id: question, students, case_index: Number(data.get('case')) - 1,
                        correction: JSON.parse(data.get('correction')) };
                }
                const payload = { activity, reason: data.get('reason'), ...options };
                const fingerprint = JSON.stringify([examId, payload]);
                if (fingerprint !== adjustmentFingerprint) {
                    adjustmentFingerprint = fingerprint;
                    adjustmentRequestId = Array.from(crypto.getRandomValues(new Uint8Array(16)), byte =>
                        byte.toString(16).padStart(2, '0')).join('');
                }
                const response = await fetch(resultPath(examId) + '/grade_adjustment', {
                    method: 'POST', headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ ...payload, request_id: adjustmentRequestId }),
                });
                const result = await response.json();
                if (!response.ok) throw new Error(result.error);
                status.textContent = `Değişiklik kaydedildi (sürüm ${result.version}).`;
                loadResults();
            } catch (error) {
                status.textContent = error.message;
            } finally {
                button.disabled = false;
            }
        });

        function resultText(value) {
            return String(value ?? '').replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;');
        }

        async function downloadResearchExport() {
            const examId = resultExamId();
            if (!examId) return;
            try {
                const response = await fetch('/api/admin/exam/' + encodeURIComponent(examId) + '/progsnap2');
                if (!response.ok) throw new Error('Export unavailable');
                const blob = await response.blob();
                if (examId !== resultExamId()) return;
                const url = URL.createObjectURL(blob);
                const link = document.createElement('a');
                link.href = url;
                link.download = examId + '-progsnap2.zip';
                link.click();
                setTimeout(() => URL.revokeObjectURL(url), 1000);
            } catch {
                showToast('Bu sınav için araştırma dışa aktarımı kullanılamıyor.', 'danger');
            }
        }

        function loadResults() {
            const examId = resultExamId();
            if (!examId) return;
            const request = ++resultsRequest;
            fetch(`/api/admin/exam/${encodeURIComponent(examId)}/results`)
                .then(r => {
                    if (!r.ok) throw new Error('Sonuçlar alınamadı');
                    return r.json();
                })
                .then(data => {
                    if (examId !== resultExamId() || request !== resultsRequest) return;
                    allResults = data || [];
                    renderResultsList();
                })
                .catch(err => {
                    if (examId === resultExamId() && request === resultsRequest) showToast('❌ Sonuçlar alınamadı', 'danger');
                });
        }

        function renderResultsList() {
            const list = document.getElementById('resultsList');
            const empty = document.getElementById('resultsEmptyState');
            
            if (allResults.length === 0) {
                list.innerHTML = '';
                empty.style.display = 'block';
                return;
            }

            empty.style.display = 'none';
            list.innerHTML = allResults.map((r, i) => `
                <tr>
                    <td><span class="badge bg-secondary">${resultText(r.student_id)}</span></td>
                    <td style="color: var(--text-muted); font-size: 0.9rem;">${resultText(r.submitted_at)}</td>
                    <td>${resultText(r.grading === 'pending' ? 'Puanlanıyor' : r.grading === 'needs_review'
                        ? 'İnceleme gerekli' : r.score === undefined ? '—' : r.score + ' / ' + r.max_points)}</td>
                    <td>
                        <button class="btn btn-sm btn-outline-primary" data-click="viewResultDetail" data-value="${i}" ${r.grading === 'pending' ? 'disabled' : ''}>
                            <i class="bi bi-eye"></i> Kodu İncele
                        </button>
                        <button class="btn btn-sm btn-outline-secondary" data-click="playResult" data-value="${i}">Oynat</button>
                    </td>
                </tr>
            `).join('');
        }

        function playResult(index) {
            if (allResults[index]) loadPlayback(allResults[index].student_id, null, resultExamId(), true);
        }

        function viewResultDetail(index) {
            const r = allResults[index];
            const body = document.getElementById('resultModalBody');
            
            let html = `
                <div style="margin-bottom: 20px; padding: 15px; background: rgba(59,130,246,0.1); border-radius: 8px;">
                    <h5 style="margin:0; color: var(--accent-primary);">Öğrenci: ${resultText(r.student_id)}</h5>
                    <div style="font-size: 0.85rem; color: var(--text-muted); margin-top: 5px;">Teslim: ${resultText(r.submitted_at)}</div>
                    ${r.grading_seconds === undefined ? '' :
                        '<div>Değerlendirme süresi ' + resultText(r.grading_seconds) + ' sn</div>'}
                    ${r.grading === 'needs_review' ? '<div>' + resultText(r.grading_error) + '</div>' : ''}
                    ${(r.adjustments || []).map(change => '<div>' +
                        resultText(`Sürüm ${change.version} · ${change.actor} · ${change.timestamp} · ${change.reason}` +
                            (change.question_id ? ` · ${change.question_id} = ${change.score}` : '')) + '</div>').join('')}
                </div>
            `;

            if (r.questions && r.questions.length > 0) {
                r.questions.forEach(q => {
                    const totalTests = q.tests ? q.tests.length : 0;
                    const passedTests = q.tests ? q.tests.filter(t => (typeof t === 'object' && t !== null) ? t.passed === true : !!t).length : 0;
                    
                    let testHtml = '';
                    if (q.tests && q.tests.length > 0) {
                        testHtml = '<div style="display:flex; flex-direction:column; gap:6px; margin-top:8px;">';
                        q.tests.forEach((t, idx) => {
                            const isObj = typeof t === 'object' && t !== null;
                            const passed = isObj ? (t.passed === true) : !!t;
                            const color = passed ? 'var(--accent-success)' : 'var(--accent-danger)';
                            const icon = passed ? 'bi-check-circle-fill' : 'bi-x-circle-fill';
                            const badgeBg = passed ? 'rgba(34, 197, 94, 0.15)' : 'rgba(239, 68, 68, 0.15)';
                            
                            let details = '';
                            let stdoutHtml = '';
                            if (isObj) {
                                const expStr = t.expected !== undefined ? JSON.stringify(t.expected) : '';
                                const actStr = t.actual !== undefined ? JSON.stringify(t.actual) : '';
                                const errMsg = t.error_message ? `<div style="color:var(--accent-danger); font-size:0.75rem; margin-top:3px;"><i class="bi bi-exclamation-triangle"></i> ${resultText(t.error_message)}</div>` : '';
                                
                                details = `
                                    <div style="font-size:0.8rem; margin-top:3px; font-family: monospace;">
                                        <span style="color:var(--text-muted);">Beklenen:</span> <code style="color:var(--text-primary);">${resultText(expStr)}</code>
                                        ${!passed && actStr ? ` | <span style="color:var(--accent-danger);">Alınan:</span> <code style="color:var(--accent-danger);">${resultText(actStr)}</code>` : ''}
                                        ${errMsg}
                                    </div>
                                `;

                                if (t.stdout && t.stdout.toString().trim()) {
                                    const safeStdout = t.stdout.toString().replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;');
                                    stdoutHtml = `
                                        <div style="margin-top:5px; background:rgba(0,0,0,0.3); border-left:2px solid var(--accent-primary, #3b82f6); border-radius:3px; padding:4px 8px; font-size:0.75rem; font-family:monospace; color:#cbd5e1; white-space:pre-wrap; max-height:100px; overflow-y:auto;">
                                            <span style="color:var(--accent-primary, #3b82f6); font-size:0.7rem; font-weight:600;"><i class="bi bi-terminal"></i> Konsol Çıktısı:</span><br>${safeStdout.trim()}
                                        </div>
                                    `;
                                }
                            }

                            testHtml += `
                                <div style="background:var(--bg-secondary); border:1px solid var(--border-color); border-radius:6px; padding:6px 10px;">
                                    <div style="display:flex; align-items:center; justify-content:space-between;">
                                        <span style="font-weight:600; font-size:0.85rem; color:${color};">
                                            <i class="bi ${icon}"></i> Test ${(t?.case_index ?? idx) + 1}
                                        </span>
                                        ${isObj && t.error_type ? `<span style="font-size:0.75rem; padding:2px 8px; border-radius:4px; background:${badgeBg}; color:${color}; font-weight:500;">${resultText(t.error_type)}</span>` : ''}
                                    </div>
                                    ${details}
                                    ${stdoutHtml}
                                </div>
                            `;
                        });
                        testHtml += '</div>';
                    }

                    html += `
                        <div style="margin-bottom: 30px; border: 1px solid var(--border-color); border-radius: 8px; overflow: hidden;">
                            <div style="background: var(--bg-secondary); padding: 15px; border-bottom: 1px solid var(--border-color); display: flex; justify-content: space-between; align-items: center;">
                                <h6 style="margin: 0; color: var(--text-primary);">Soru ${resultText(q.question_id)}</h6>
                                <span style="font-size: 0.85rem; font-weight: 600; color: ${passedTests === totalTests && totalTests > 0 ? 'var(--accent-success)' : 'var(--accent-danger)'};">
                                    ${passedTests}/${totalTests} Test Başarılı
                                    ${q.score === undefined ? '' : ' · ' + resultText(q.score + ' / ' + q.max_points) + ' puan'}
                                </span>
                            </div>
                            <div style="padding: 15px; background: var(--bg-editor); overflow-x: auto;">
                                <pre style="margin: 0; font-family: 'JetBrains Mono', monospace; font-size: 0.85rem; color: #d4d4d8;"><code>${q.code ? resultText(q.code) : '(Kod yazılmamış)'}</code></pre>
                            </div>
                            <div style="padding: 10px 15px; background: var(--bg-primary); border-top: 1px solid var(--border-color);">
                                <div style="font-size: 0.8rem; color: var(--text-secondary);">Test Sonuçları:</div>
                                ${testHtml}
                            </div>
                        </div>
                    `;
                });
            } else {
                html += `<div class="empty-state"><p>Bu sınav için soru bulunamadı.</p></div>`;
            }

            body.innerHTML = html;
            document.getElementById('resultModal').style.display = 'flex';
        }

        function closeResultModal() {
            document.getElementById('resultModal').style.display = 'none';
        }


