let examStatusRequest = 0;
const rosterForm = document.getElementById('rosterForm');

rosterForm.addEventListener('submit', async event => {
    event.preventDefault();
    const button = rosterForm.querySelector('button');
    const status = document.getElementById('rosterStatus');
    button.disabled = true;
    try {
        const response = await fetch('/api/admin/roster', { method: 'POST', body: new FormData(rosterForm) });
        if (!response.ok) throw new Error((await response.json()).error || 'Liste yüklenemedi.');
        const url = URL.createObjectURL(await response.blob());
        const link = document.createElement('a');
        link.href = url;
        link.download = 'access-codes.csv';
        link.click();
        setTimeout(() => URL.revokeObjectURL(url), 1000);
        rosterForm.reset();
        status.textContent = 'Liste hazır. Erişim kodlarını öğrencilere ayrı ayrı iletin.';
    } catch (error) {
        status.textContent = error.message;
    } finally {
        button.disabled = false;
    }
});

const timeExtensionForm = document.getElementById('timeExtensionForm');
timeExtensionForm.addEventListener('submit', async event => {
    event.preventDefault();
    const examId = globalExamId;
    if (!examId) return;
    const student = document.getElementById('extensionStudent').value.trim();
    const minutes = document.getElementById('extraMinutes').valueAsNumber;
    const status = document.getElementById('extensionStatus');
    status.textContent = '';
    const changed = await applyExamAction('exam/' + encodeURIComponent(examId) + '/extend_time', {
        minutes, ...(student && { student_no: student }),
    });
    if (changed && globalExamId === examId) {
        status.textContent = student ? `${student} numaralı öğrenciye ${minutes} dakika eklendi.`
            : `Sınava ${minutes} dakika eklendi.`;
    }
});

async function applyExamAction(action, body) {
    if (examActionPending) return false;
    examActionPending = true;
    ++examStatusRequest;
    updateButtons();
    try {
        const response = await fetch('/api/admin/' + action, {
            method: 'POST',
            headers: body ? { 'Content-Type': 'application/json' } : {},
            body: body ? JSON.stringify(body) : undefined
        });
        const result = await response.json();
        if (!response.ok) throw new Error(result.error || 'İşlem başarısız.');
        await restoreExamState();
        if (action === 'end_exam') loadResults();
        return true;
    } catch (error) {
        showToast(error.message, 'danger');
        return false;
    } finally {
        examActionPending = false;
        updateButtons();
    }
}

async function startExam() {
    const selected = loadedFile;
    if (!selected?.data || (examState !== 'idle' && examState !== 'ended')) return;
    const started = await applyExamAction('start_exam', {
        language: selected.data.language,
        exam_data: selected.data
    });
    if (started) {
        document.getElementById('rosterStatus').textContent = '';
        if (loadedFile === selected) removeFile(false);
    }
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

document.getElementById('confirmModal').addEventListener('click', function (e) {
    if (e.target === this) closeConfirmModal();
});

async function restoreExamState() {
    const request = ++examStatusRequest;
    try {
        const res = await fetch('/api/admin/exam/status');
        if (!res.ok) return;
        const status = await res.json();
        if (request !== examStatusRequest) return;

        examState = status.state;
        examClosing = Boolean(status.pending_close);
        const examId = status.exam?.exam_id || null;
        if (globalExamId !== examId) {
            globalExamId = examId;
            document.getElementById('extensionStatus').textContent = '';
            timeExtensionForm.reset();
            if (document.getElementById('processReviewPanel').open) loadReview();
            if (document.getElementById('similarityPanel').open) loadSimilarity();
            resetPlayback();
            allResults = [];
            renderResultsList();
        }
        setExamStateBadge(examState);
        updateButtons();

        const name = document.getElementById('currentExamName');
        name.textContent = status.exam?.name || '';
        name.hidden = !name.textContent;

        const labels = { idle: '—', running: 'Aktif', paused: 'Duraklatıldı', ended: 'Sona Erdi' };
        const colors = { idle: 'muted', running: 'success', paused: 'warning', ended: 'danger' };
        const timer = document.getElementById('elapsedTimer');
        const stateLabel = document.getElementById('examStatusTimer');
        const elapsed = status.elapsed_seconds || 0;
        stopTimer();
        timer.className = 'timer-value ' + examState;
        timer.textContent = formatTime(elapsed * 1000);
        stateLabel.textContent = labels[examState];
        stateLabel.style.color = 'var(--accent-' + colors[examState] + ')';
        if (examState === 'running') startTimer(elapsed, status.remaining_seconds);
    } catch (error) {
        console.warn('Sınav durumu alınamadı:', error);
    }
}
