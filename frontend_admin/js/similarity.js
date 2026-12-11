const similarityPanel = document.getElementById('similarityPanel');
const similarityQuestion = document.getElementById('similarityQuestion');
const similarityStatus = document.getElementById('similarityStatus');
const similarityPairs = document.getElementById('similarityPairs');
const similarityDiff = document.getElementById('similarityDiff');
let similarityRequest = 0;
let diffRequest = 0;
let selectedPair = null;

function similarityUrl(examId, params = {}) {
    return '/api/admin/exam/' + encodeURIComponent(examId) + '/similarity?' + new URLSearchParams(params);
}

async function loadSimilarity() {
    const examId = globalExamId;
    const request = ++similarityRequest;
    ++diffRequest;
    similarityPairs.replaceChildren();
    similarityDiff.hidden = true;
    similarityStatus.textContent = examId ? 'Benzerlik bilgileri yükleniyor…' : 'Sınav bulunamadı.';
    const previous = similarityQuestion.value;
    similarityQuestion.replaceChildren();
    if (!examId) return;
    try {
        const response = await fetch(similarityUrl(examId));
        const data = await response.json();
        if (!response.ok) throw new Error(data.error);
        if (request !== similarityRequest || examId !== globalExamId) return;
        for (const question of data.questions) {
            similarityQuestion.add(new Option('Soru ' + question.slice(1), question, false, question === previous));
        }
        if (data.questions.length) await loadSimilarPairs();
        else similarityStatus.textContent = 'Karşılaştırılabilecek teslim bulunamadı.';
    } catch (error) {
        if (request === similarityRequest) similarityStatus.textContent = error.message || 'Benzerlik bilgileri alınamadı.';
    }
}

async function loadSimilarPairs() {
    const examId = globalExamId;
    const question = similarityQuestion.value;
    const request = ++similarityRequest;
    ++diffRequest;
    similarityDiff.hidden = true;
    similarityPairs.replaceChildren();
    if (!examId || !question) return;
    try {
        const response = await fetch(similarityUrl(examId, { question }));
        const data = await response.json();
        if (!response.ok) throw new Error(data.error);
        if (request !== similarityRequest || examId !== globalExamId) return;
        similarityStatus.textContent = data.pairs.length ? 'Benzerlik sonuçları öğretim elemanı incelemesine açıktır.'
            : 'Bu soruda eşik üzerinde benzer çift bulunamadı.';
        for (const pair of data.pairs) {
            const row = similarityPairs.insertRow();
            row.insertCell().textContent = pair.left + ' · ' + pair.right;
            row.insertCell().textContent = Math.round(pair.score * 100) + '%';
            row.insertCell().textContent = pair.shared_fingerprints;
            const compare = document.createElement('button');
            compare.type = 'button';
            compare.className = 'btn btn-sm btn-outline-primary';
            compare.textContent = 'Karşılaştır';
            compare.addEventListener('click', () => {
                selectedPair = { examId, question, left: pair.left, right: pair.right };
                loadDiff(0);
            });
            row.insertCell().append(compare);
        }
    } catch (error) {
        if (request === similarityRequest) similarityStatus.textContent = error.message || 'Benzer çiftler alınamadı.';
    }
}

async function loadDiff(offset) {
    const pair = selectedPair;
    const request = ++diffRequest;
    const previous = document.getElementById('diffPrevious');
    const next = document.getElementById('diffNext');
    previous.disabled = true;
    next.disabled = true;
    try {
        const { examId, ...params } = pair;
        const response = await fetch(similarityUrl(examId, { ...params, offset }));
        const data = await response.json();
        if (!response.ok) throw new Error(data.error);
        if (request !== diffRequest || examId !== globalExamId) return;
        document.getElementById('diffLeft').textContent = pair.left;
        document.getElementById('diffRight').textContent = pair.right;
        const body = document.getElementById('diffRows');
        body.replaceChildren();
        for (const source of data.rows) {
            const row = body.insertRow();
            for (const [line, color] of [[source.left, 'table-danger'], [source.right, 'table-success']]) {
                const cell = row.insertCell();
                const code = document.createElement('code');
                code.style.whiteSpace = 'pre-wrap';
                code.textContent = line ? line[0] + '  ' + line[1] : ' ';
                if (source.changed && line) cell.classList.add(color);
                cell.append(code);
            }
        }
        previous.disabled = data.offset === 0;
        previous.dataset.offset = Math.max(0, data.offset - 200);
        next.disabled = data.next_offset === null;
        next.dataset.offset = data.next_offset;
        similarityDiff.hidden = false;
    } catch (error) {
        if (request === diffRequest) similarityStatus.textContent = error.message || 'Karşılaştırma alınamadı.';
    }
}

similarityPanel.addEventListener('toggle', () => { if (similarityPanel.open) loadSimilarity(); });
similarityQuestion.addEventListener('change', loadSimilarPairs);
document.getElementById('refreshSimilarity').addEventListener('click', loadSimilarity);
for (const id of ['diffPrevious', 'diffNext']) {
    document.getElementById(id).addEventListener('click', event => loadDiff(Number(event.currentTarget.dataset.offset)));
}
