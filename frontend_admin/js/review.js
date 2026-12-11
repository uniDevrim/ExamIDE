const reviewPanel = document.getElementById('processReviewPanel');
const reviewSort = document.getElementById('reviewSort');
const reviewBlock = document.getElementById('reviewBlockSize');
const reviewRate = document.getElementById('reviewRate');
const reviewSave = document.getElementById('saveReviewThresholds');
const reviewStatus = document.getElementById('reviewStatus');
const reviewTable = document.getElementById('reviewStudents');
let reviewRows = [];
let reviewRequest = 0;

function renderReview() {
    const key = reviewSort.value;
    const compare = (a, b) => key === 'student_no'
        ? a.student_no.localeCompare(b.student_no)
        : b[key] - a[key] || a.student_no.localeCompare(b.student_no);

    reviewTable.replaceChildren(...[...reviewRows].sort(compare).map(item => {
        const row = document.createElement('tr');
        const student = [item.first_name, item.last_name].filter(Boolean).join(' ');
        const counts = Object.entries(item.counts).map(([kind, count]) => `${playbackFlagLabel(kind)} × ${count}`);
        for (const value of [[item.student_no, student].filter(Boolean).join(' · '),
            item.priority, `${item.focus_away_seconds} sn`, counts.join(' · ') || '—']) {
            row.insertCell().textContent = value;
        }
        const open = document.createElement('button');
        open.type = 'button';
        open.className = 'btn btn-sm btn-outline-primary';
        open.textContent = item.latest_flag ? 'Son olayı izle' : 'Geçmişi aç';
        open.addEventListener('click', async () => {
            const examId = globalExamId;
            await loadPlayback(item.student_no, student);
            if (globalExamId === examId && _pbStudentNo === item.student_no && item.latest_flag) {
                seekPlaybackFlag(item.latest_flag);
            }
        });
        row.insertCell().append(open);
        return row;
    }));
}

async function loadReview() {
    const examId = globalExamId;
    const request = ++reviewRequest;
    reviewRows = [];
    renderReview();
    reviewSave.disabled = true;
    reviewStatus.textContent = examId ? 'İnceleme yükleniyor…' : 'Etkin bir sınav bulunamadı.';
    if (!examId) return;
    try {
        const response = await fetch('/api/admin/exam/' + encodeURIComponent(examId) + '/review');
        if (!response.ok) throw new Error();
        const report = await response.json();
        if (request !== reviewRequest || examId !== globalExamId) return;
        reviewRows = report.students;
        reviewBlock.value = report.thresholds.block_size;
        reviewRate.value = report.thresholds.chars_per_minute;
        reviewSave.disabled = false;
        reviewStatus.textContent = 'İnceleme işaretleri notları etkilemez.';
        renderReview();
    } catch {
        if (request === reviewRequest) reviewStatus.textContent = 'İnceleme bilgileri alınamadı.';
    }
}

document.getElementById('reviewThresholdsForm').addEventListener('submit', async event => {
    event.preventDefault();
    const examId = globalExamId;
    if (!examId) return;
    reviewSave.disabled = true;
    try {
        const response = await fetch('/api/admin/exam/' + encodeURIComponent(examId) + '/review/thresholds', {
            method: 'POST', headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ block_size: reviewBlock.valueAsNumber, chars_per_minute: reviewRate.valueAsNumber }),
        });
        if (!response.ok) throw new Error((await response.json()).error);
        if (examId === globalExamId) await loadReview();
    } catch (error) {
        if (examId === globalExamId) {
            reviewSave.disabled = false;
            reviewStatus.textContent = error.message || 'Eşikler kaydedilemedi.';
        }
    }
});
reviewPanel.addEventListener('toggle', () => { if (reviewPanel.open) loadReview(); });
reviewSort.addEventListener('change', renderReview);
document.getElementById('refreshReview').addEventListener('click', loadReview);
