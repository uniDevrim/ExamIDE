let currentQuestion = 0;
let currentLanguage = 'python';
let userCode = {};  // { questionId_lang: code }
const questions = []; // Sorular API'den yüklenecek
let currentExamId = null;
let submitted = false;
let submissionAcknowledgedAt = 0;
let submittingExamId = null;
let pendingPreview = null;
let questionView = 0;
let hydrated = false;
let restoring = false;
let writes = Promise.resolve();
const pendingDrafts = new Map();
const pendingEdits = new Map();
const savedDraftTimes = new Map();
const lastEditTimes = new Map();
const EDIT_BATCH_LIMIT = 128;
const EDIT_BUFFER_LIMIT = 512;
const editStream = crypto.getRandomValues(new Uint32Array(2)).join('-');
let editSequence = 0;
const warnedMinutes = new Set();
let lastExtraSeconds = 0;
let serverClockOffset = 0;
let activeDeadline = null;
let rulesRead = false;

function postJson(path, payload, keepalive = false, preferAsync = false) {
    return fetch(path, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...(preferAsync ? { Prefer: 'respond-async' } : {}) },
        body: JSON.stringify(payload),
        keepalive,
    });
}

let examTimeSeconds = 90 * 60; // 90 minutes
let timerInterval = null;
let monacoEditor = null;
const systemTheme = window.matchMedia('(prefers-color-scheme: dark)');
const fontSizes = [12, 14, 16, 18, 20, 24];
let preferredTheme;
let editorFontSize = 14;
try {
    preferredTheme = localStorage.getItem('examide.theme');
    const storedSize = Number(localStorage.getItem('examide.fontSize'));
    if (fontSizes.includes(storedSize)) editorFontSize = storedSize;
} catch {
    // The current page setting remains available.
}
let currentTheme = ['dark', 'light'].includes(preferredTheme) ? preferredTheme : (systemTheme.matches ? 'dark' : 'light');
document.documentElement.setAttribute('data-theme', currentTheme);

// Language mapping for Monaco
const monacoLanguageMap = {
    'python': 'python',
    'cpp': 'cpp',
    'csharp': 'csharp'
};

// ========================================
// Initialize
// ========================================
document.addEventListener('DOMContentLoaded', () => {
    // Tema ikonunu başlangıçta doğru ayarla
    const themeIcon = document.getElementById('themeIcon');
    if (themeIcon) {
        themeIcon.className = currentTheme === 'dark' ? 'bi bi-moon-fill' : 'bi bi-sun-fill';
    }

    setupResizer();
    setupOutputPanel();
    initMonacoEditor();
    document.getElementById('themeToggle').addEventListener('click', toggleTheme);
    const fontControl = document.getElementById('editorFontSize');
    fontControl.value = editorFontSize;
    fontControl.addEventListener('change', () => {
        editorFontSize = Number(fontControl.value);
        monacoEditor?.updateOptions({ fontSize: editorFontSize });
        storePreference('fontSize', editorFontSize);
    });
    document.getElementById('questionTabs').addEventListener('keydown', event => {
        if (!event.target.matches('.question-tab')) return;
        const targets = { ArrowLeft: Math.max(0, currentQuestion - 1), ArrowRight: Math.min(questions.length - 1, currentQuestion + 1),
            Home: 0, End: questions.length - 1 };
        if (!Object.hasOwn(targets, event.key)) return;
        event.preventDefault();
        switchToQuestion(targets[event.key]);
        document.getElementById(`tab-${targets[event.key]}`).focus();
    });
    document.querySelector('.btn-finish-exam').addEventListener('click', showFinishModal);
    document.getElementById('btnPrev').addEventListener('click', prevQuestion);
    document.getElementById('btnNext').addEventListener('click', nextQuestion);
    document.getElementById('btnRunCode').addEventListener('click', testCode);
    document.querySelector('.btn-confirm-finish').addEventListener('click', confirmFinishExam);
    const customInput = document.getElementById('customInputDialog');
    document.getElementById('btnCustomInput').addEventListener('click', () => {
        customInput.returnValue = '';
        customInput.showModal();
    });
    customInput.addEventListener('close', () => {
        if (customInput.returnValue === 'run') {
            testCode(null, document.getElementById('customStdin').value);
        }
    });
    const rules = document.getElementById('examRulesDialog');
    document.getElementById('openExamRules').addEventListener('click', () => rules.showModal());
    const fullscreen = document.getElementById('examFullscreen');
    fullscreen.hidden = !document.fullscreenEnabled;
    fullscreen.addEventListener('click', () => {
        const change = document.fullscreenElement ? document.exitFullscreen() : document.documentElement.requestFullscreen();
        change.catch(() => showToast('Tam ekran açılamadı.', 'error'));
    });
    document.addEventListener('fullscreenchange', () => {
        fullscreen.textContent = document.fullscreenElement ? 'Tam ekrandan çık' : 'Tam ekran';
        if (document.fullscreenElement && rules.open) return;
        reportProcessEvent(document.fullscreenElement ? 'fullscreen_enter' : 'fullscreen_exit');
    });
    rules.addEventListener('cancel', event => {
        if (!rulesRead) event.preventDefault();
    });
    rules.addEventListener('close', () => {
        if (rules.returnValue !== 'read') return;
        rulesRead = true;
        try {
            sessionStorage.setItem(draftStorageKey() + '.rules', 'read');
        } catch {
            // The acknowledgement is still valid for this page.
        }
        updateExamControls();
        if (document.fullscreenElement) reportProcessEvent('fullscreen_enter');
    });

    // Sistem tema değişikliğini dinle (kullanıcı OS'tan geçiş yaparsa)
    systemTheme.addEventListener('change', event => {
        if (!preferredTheme) setTheme(event.matches ? 'dark' : 'light');
    });

    // Language selector
    document.getElementById('languageSelect').addEventListener('change', (e) => {
        saveCurrentCode();
        currentLanguage = e.target.value;
        loadCodeForCurrentQuestion();
    });

    // Başlatıcı: önce polling ile soru verisi gelsin
    startStatusPolling();

    let away = document.hidden || !document.hasFocus();
    const trackFocus = () => {
        const nowAway = document.hidden || !document.hasFocus();
        if (nowAway === away) return;
        away = nowAway;
        reportProcessEvent(away ? 'focus_lost' : 'focus_returned');
    };
    document.addEventListener('visibilitychange', trackFocus);
    document.addEventListener('visibilitychange', () => {
        if (document.hidden) flushDrafts(true);
    });
    window.addEventListener('pagehide', () => flushDrafts(true));
    window.addEventListener('blur', trackFocus);
    window.addEventListener('focus', trackFocus);
    const editor = document.getElementById('monacoEditorContainer');
    for (const action of ['copy', 'cut', 'paste']) {
        editor.addEventListener(action, e => {
            if (!canEdit()) return;
            e.preventDefault();
            showToast('Sınav sırasında pano kullanımı engellenmiştir.', 'error');
            reportProcessEvent(action);
        }, true);
    }
    for (const kind of ['drop', 'contextmenu']) {
        editor.addEventListener(kind, event => {
            if (!canEdit()) return;
            event.preventDefault();
            reportProcessEvent(kind);
        }, true);
    }
    let smallWindow = false;
    window.addEventListener('resize', () => {
        const small = innerWidth < 900 || innerHeight < 600;
        if (small && !smallWindow) reportProcessEvent('window_small');
        smallWindow = small;
    });
    let lastInput = Date.now();
    let idleReported = false;
    for (const action of ['keydown', 'pointerdown']) {
        document.addEventListener(action, () => {
            lastInput = Date.now();
            idleReported = false;
        });
    }
    setInterval(() => {
        if (!idleReported && canEdit() && !document.hidden && Date.now() - lastInput >= 120000) {
            idleReported = true;
            reportProcessEvent('idle');
        }
    }, 15000);

    const consent = document.getElementById('researchConsent');
    consent.addEventListener('change', async () => {
        consent.disabled = true;
        try {
            const response = await postJson('/api/client/research_consent', {
                exam_id: currentExamId, consent: consent.checked
            });
            if (!response.ok) throw new Error('Kaydedilemedi');
            showToast('Araştırma tercihiniz kaydedildi.', 'success');
        } catch {
            consent.checked = !consent.checked;
            showToast('Araştırma tercihi kaydedilemedi.', 'error');
        } finally {
            consent.disabled = false;
        }
    });
});

// ========================================
// Monaco Editor
// ========================================
function initMonacoEditor() {
    require.config({ paths: { vs: '/vendor/monaco/vs' } });

    require(['vs/editor/editor.main'], function () {
        const q = questions && questions.length > 0 ? questions[currentQuestion] : null;
        const startCode = q && q.starterCode ? (q.starterCode[currentLanguage] || '') : '';

        monacoEditor = monaco.editor.create(document.getElementById('monacoEditorContainer'), {
            value: startCode,
            readOnly: !canEdit(),
            language: monacoLanguageMap[currentLanguage],
            theme: currentTheme === 'dark' ? 'vs-dark' : 'vs',
            fontSize: editorFontSize,
            fontFamily: "'JetBrains Mono', 'Fira Code', 'Consolas', monospace",
            fontLigatures: true,
            minimap: { enabled: false },
            dragAndDrop: false,
            contextmenu: false,
            scrollBeyondLastLine: false,
            automaticLayout: true,
            tabSize: 4,
            insertSpaces: true,
            wordWrap: 'off',
            lineNumbers: 'on',
            renderLineHighlight: 'line',
            cursorBlinking: 'smooth',
            cursorSmoothCaretAnimation: 'on',
            smoothScrolling: true,
            padding: { top: 12, bottom: 12 },
            bracketPairColorization: { enabled: true },
            guides: {
                indentation: true,
                bracketPairs: true
            },
            suggest: {
                showKeywords: true,
                showSnippets: true
            }
        });

        let latestEdits = [];
        monacoEditor.addCommand(monaco.KeyMod.CtrlCmd | monaco.KeyCode.KeyV, () => {
            if (canEdit()) {
                showToast('Sınav sırasında pano kullanımı engellenmiştir.', 'error');
                reportProcessEvent('paste');
            }
        }, 'editorTextFocus');
        monacoEditor.onDidChangeModelContent(event => {
            latestEdits = [];
            if (event.isFlush || !canEdit()) return;
            const id = questions[currentQuestion].id;
            const lastEdit = lastEditTimes.get(id) || 0;
            const editedAt = Math.max(lastEdit + 0.00001, Date.now() / 1000 + serverClockOffset);
            lastEditTimes.set(id, editedAt);
            const code = monacoEditor.getValue();
            userCode[id + '_' + currentLanguage] = code;
            pendingDrafts.set(id, { question_id: 'q' + id, code, edited_at: editedAt });
            updateAnswerIndicators();
            const source = event.isUndoing ? 'undo' : event.isRedoing ? 'redo' : 'input';
            for (const change of event.changes) {
                const editId = editStream + '-' + (++editSequence);
                const entry = {
                    id: editId, question_id: 'q' + id, timestamp: editedAt, source,
                    range_offset: change.rangeOffset, range_length: change.rangeLength,
                    inserted_length: change.text.length,
                    characters: Array.from(change.text.replace(/\s/gu, '')).length,
                };
                pendingEdits.set(editId, entry);
                latestEdits.push(entry);
                if (pendingEdits.size > EDIT_BUFFER_LIMIT) pendingEdits.delete(pendingEdits.keys().next().value);
            }
            const observed = latestEdits;
            queueMicrotask(() => {
                if (latestEdits === observed) latestEdits = [];
                persistDrafts();
            });
        });
        monacoEditor.onDidType(text => {
            for (const event of latestEdits) {
                if (event.source === 'input' && event.inserted_length <= text.length + 2) event.source = 'type';
            }
        });
        // Sadece sorular yüklüyse ilk soruyu göster (aksi halde _loadQuestionsFromApi halledecek)
        if (q) {
            loadQuestion(currentQuestion);
        }
        updateExamControls();
    });
}

function getMonacoTheme() {
    return currentTheme === 'dark' ? 'vs-dark' : 'vs';
}

// ========================================
// Theme Toggle
// ========================================
function toggleTheme() {
    preferredTheme = currentTheme === 'dark' ? 'light' : 'dark';
    storePreference('theme', preferredTheme);
    setTheme(preferredTheme);
    showToast(currentTheme === 'dark' ? '🌙 Koyu tema aktif' : '☀️ Açık tema aktif', 'info');
}

function storePreference(key, value) {
    try {
        localStorage.setItem('examide.' + key, value);
    } catch {
        // A restricted browser can still use the preference until navigation.
    }
}

function setTheme(theme) {
    currentTheme = theme;
    document.documentElement.setAttribute('data-theme', currentTheme);

    // Update icon
    const icon = document.getElementById('themeIcon');
    if (currentTheme === 'dark') {
        icon.className = 'bi bi-moon-fill';
    } else {
        icon.className = 'bi bi-sun-fill';
    }

    // Update Monaco theme
    if (monacoEditor) {
        monaco.editor.setTheme(getMonacoTheme());
    }

}

// ========================================
// Tab System
// ========================================
function initializeTabs() {
    const tabsContainer = document.getElementById('questionTabs');
    tabsContainer.innerHTML = '';

    questions.forEach((q, index) => {
        const tab = document.createElement('button');
        tab.className = 'question-tab' + (index === 0 ? ' active' : '');
        tab.id = `tab-${index}`;
        tab.setAttribute('role', 'tab');
        tab.textContent = String(index + 1);
        tab.title = `Soru ${index + 1}: ${q.title}`;
        tab.addEventListener('click', () => switchToQuestion(index));
        tabsContainer.appendChild(tab);
    });

    updateProgressDots();
    updateAnswerIndicators();
}

function switchToQuestion(index) {
    if (index === currentQuestion) return;

    saveCurrentCode();
    if (canEdit()) flushDrafts();

    // Update tabs
    document.querySelectorAll('.question-tab').forEach(t => t.classList.remove('active'));
    document.getElementById(`tab-${index}`).classList.add('active');

    currentQuestion = index;
    loadQuestion(index);
    updateNavButtons();
    updateProgressDots();
    updateAnswerIndicators();
}

// ========================================
// Question Loading
// ========================================
function loadQuestion(index) {
    const q = questions[index];
    if (!q) return;
    ++questionView;

    // Header
    document.getElementById('questionTitle').innerHTML = `
        <span class="question-number">Soru ${index + 1}</span>
        ${escapeHtml(q.title)}
        ${q.difficulty ? `<span class="difficulty-badge difficulty-${q.difficulty}">
            ${q.difficulty === 'easy' ? 'Kolay' : q.difficulty === 'medium' ? 'Orta' : 'Zor'}
        </span>` : ''}
    `;

    document.getElementById('questionMeta').innerHTML = `
        <span><i class="bi bi-tag"></i> ${escapeHtml(q.category || 'Fonksiyon')}</span>
        <span><i class="bi bi-star"></i> ${escapeHtml(q.points)} Puan</span>
    `;

    // Body
    let bodyHTML = `<p class="question-description">${escapeHtml(q.description)}</p>`;

    // Fonksiyon imzası (eğer fonksiyon tabanlı bir soruysa)
    if (q.functionName) {
        const paramStr = (q.parameters || []).map(p => `${p.name}: ${p.type || 'any'}`).join(', ');
        const sig = `${q.functionName}(${paramStr}) -> ${q.returnType || 'void'}`;
        bodyHTML += `
            <div style="background: rgba(99, 102, 241, 0.08); border: 1px solid rgba(99, 102, 241, 0.25); border-radius: 8px; padding: 10px 14px; margin: 15px 0;">
                <div style="font-size: 0.75rem; text-transform: uppercase; letter-spacing: 0.5px; color: var(--text-muted); font-weight: 600; margin-bottom: 4px;">
                    <i class="bi bi-code-square"></i> Beklenen Fonksiyon İmzası
                </div>
                <div style="font-family: monospace; font-size: 0.9rem; color: var(--accent-primary, #6366f1); font-weight: 600;">
                    <code>${escapeHtml(sig)}</code>
                </div>
            </div>
        `;
    }

    // Examples
    q.examples.forEach((ex, i) => {
        bodyHTML += `
            <div class="example-block">
                <div class="example-label">Örnek ${i + 1}</div>
                <div class="example-content">
                    <div><span class="input-label">${q.functionName ? 'Parametreler:' : 'Girdi:'}</span> <code>${escapeHtml(ex.input)}</code></div>
                    <div><span class="output-label">${q.functionName ? 'Dönüş Değeri:' : 'Çıktı:'}</span> <code>${escapeHtml(ex.output)}</code></div>
                    ${ex.explanation ? `<div class="explanation">Açıklama: ${escapeHtml(ex.explanation)}</div>` : ''}
                </div>
            </div>
        `;
    });

    // Gizli test senaryosu uyarısı
    if (q.hiddenTests > 0) {
        bodyHTML += `
            <div style="background: rgba(245, 158, 11, 0.1); border: 1px solid rgba(245, 158, 11, 0.3); border-radius: 8px; padding: 10px 14px; margin: 15px 0; font-size: 0.82rem; color: #f59e0b; display: flex; align-items: center; gap: 8px;">
                <i class="bi bi-lock-fill" style="font-size: 1.1rem;"></i>
                <div>
                    Bu soruda <strong>${q.hiddenTests} adet gizli test senaryosu</strong> daha bulunmaktadır. "Test Et" butonu sadece yukarıdaki örnek senaryoları çalıştırır; tüm testler sınav gönderildiğinde değerlendirilir.
                </div>
            </div>
        `;
    }

    // Constraints
    bodyHTML += `
        <div class="constraints-section">
            <h5><i class="bi bi-exclamation-circle"></i> Kısıtlamalar</h5>
            <ul class="constraints-list">
                ${q.constraints.map(c => `<li>${escapeHtml(c)}</li>`).join('')}
            </ul>
        </div>
    `;

    document.getElementById('questionBody').innerHTML = bodyHTML;

    // Load code into Monaco
    loadCodeForCurrentQuestion();

    // Update nav buttons
    updateNavButtons();

    // Clear output
    const outputBody = document.getElementById('outputBody');
    outputBody.className = 'output-body';
    outputBody.textContent = 'Henüz çıktı yok. Kodunuzu test edin veya çalıştırın.';
}

function loadCodeForCurrentQuestion() {
    const q = questions[currentQuestion];
    const key = `${q.id}_${currentLanguage}`;
    const code = userCode[key] ?? q.starterCode[currentLanguage] ?? '';

    if (monacoEditor) {
        // Set the language model
        const model = monacoEditor.getModel();
        monaco.editor.setModelLanguage(model, monacoLanguageMap[currentLanguage]);

        // Set value
        monacoEditor.setValue(code);
    }
}

function saveCurrentCode() {
    const q = questions[currentQuestion];
    if (!q || !hydrated) return;
    const key = `${q.id}_${currentLanguage}`;
    if (monacoEditor) {
        userCode[key] = monacoEditor.getValue();
    }
}

// ========================================
// Panel Resizer
// ========================================
function setupResizer() {
    const resizer = document.getElementById('panelResizer');
    const leftPanel = document.querySelector('.question-panel');
    const rightPanel = document.querySelector('.editor-panel');
    const container = document.querySelector('.main-content');

    let isResizing = false;

    resizer.addEventListener('mousedown', (e) => {
        isResizing = true;
        resizer.classList.add('dragging');
        document.body.style.cursor = 'col-resize';
        document.body.style.userSelect = 'none';
        e.preventDefault();
    });

    document.addEventListener('mousemove', (e) => {
        if (!isResizing) return;

        const containerRect = container.getBoundingClientRect();
        const percentage = ((e.clientX - containerRect.left) / containerRect.width) * 100;

        if (percentage > 25 && percentage < 75) {
            leftPanel.style.flex = `0 0 ${percentage}%`;
            rightPanel.style.flex = `0 0 ${100 - percentage}%`;
        }
    });

    document.addEventListener('mouseup', () => {
        if (isResizing) {
            isResizing = false;
            resizer.classList.remove('dragging');
            document.body.style.cursor = '';
            document.body.style.userSelect = '';
            // Trigger Monaco layout recalculation
            if (monacoEditor) {
                monacoEditor.layout();
            }
        }
    });
}

// ========================================
// Timer
// ========================================

function startTimer() {
    if (timerInterval) clearInterval(timerInterval); // öncekini temizle
    updateTimerDisplay();
    timerInterval = setInterval(() => {
        const previous = examTimeSeconds;
        examTimeSeconds = Math.max(0, Math.ceil(activeDeadline - Date.now() / 1000 - serverClockOffset));
        warnRemaining(previous);
        updateTimerDisplay();

        if (examTimeSeconds <= 0) {
            flushDrafts(true);
            clearInterval(timerInterval);
            timerInterval = null;
            updateExamControls();
            doPoll();
        }
    }, 250);
}

function warnRemaining(previous) {
    if (submitted || _lastExamState !== 'running' || examTimeSeconds <= 0) return;
    for (const minutes of [1, 5, 10]) {
        if (previous > minutes * 60 && examTimeSeconds <= minutes * 60 && !warnedMinutes.has(minutes)) {
            warnedMinutes.add(minutes);
            showToast(`Sınavın bitmesine ${minutes} dakika kaldı.`);
            break;
        }
    }
}

function updateTimerDisplay() {
    const hours = Math.floor(examTimeSeconds / 3600);
    const minutes = Math.floor((examTimeSeconds % 3600) / 60);
    const seconds = examTimeSeconds % 60;

    const timerEl = document.getElementById('examTimer');
    const timeStr = `${String(hours).padStart(2, '0')}:${String(minutes).padStart(2, '0')}:${String(seconds).padStart(2, '0')}`;

    document.getElementById('timerDisplay').textContent = timeStr;

    // Danger mode when less than 5 minutes
    if (examTimeSeconds <= 300) {
        timerEl.classList.add('danger');
    } else {
        timerEl.classList.remove('danger');
    }
}

// ========================================
// Output Panel
// ========================================
function setupOutputPanel() {
    const header = document.querySelector('.output-header');
    const panel = document.querySelector('.output-panel');

    header.addEventListener('click', () => {
        panel.classList.toggle('collapsed');
    });
}

// ========================================
// Run & Submit
// ========================================
async function testCode(event, stdin = null) {
    if (event) event.preventDefault();

    const q = questions[currentQuestion];
    if (!q || !monacoEditor || !canEdit() || pendingPreview) return;

    const code = monacoEditor.getValue();
    const language = currentLanguage || document.getElementById('languageSelect').value.toLowerCase();
    const outputElement = document.getElementById('outputBody');
    const panel = document.querySelector('.output-panel');
    const preview = { examId: currentExamId, view: questionView };
    pendingPreview = preview;
    updateExamControls();

    panel.classList.remove('collapsed');
    outputElement.className = 'output-body';
    outputElement.innerHTML = `
        <div style="display:flex; align-items:center; gap:8px; color:var(--text-muted); padding: 8px;">
            <div class="spinner-border spinner-border-sm" role="status"></div>
            <span>Kod çalıştırılıyor...</span>
        </div>
    `;

    // Açık olan test senaryolarını backend /api/client/test endpoint'inde çalıştır
    const examId = preview.examId;
    const draft = pendingDrafts.get(q.id);
    const snapshot = { exam_id: examId, code, question_id: 'q' + q.id, edited_at: draft?.edited_at };
    const save = writes.then(async () => {
        if (examId !== currentExamId || !canEdit()) return false;
        const response = await postJson('/api/client/save_code', snapshot);
        if (!response.ok) throw new Error('Kod kaydedilemedi.');
        const result = await response.json();
        if (examId === currentExamId) acknowledgeDrafts([snapshot], [], result.saved_at);
        return true;
    });
    writes = save.catch(() => {});
    const stillViewing = () => preview === pendingPreview
        && currentExamId === examId && questionView === preview.view;
    try {
        if (!await save || !stillViewing() || !canEdit()) return;
        const custom = stdin !== null;
        const path = custom ? '/api/client/run' : '/api/client/test';
        const payload = {
            ...snapshot, language, already_saved: true, ...(custom ? { stdin_input: stdin } : {}),
        };
        const request = () => postJson(path, payload, false, true);
        let res = await request();
        let data = await res.json();
        let ticket = data.ticket;
        for (let attempt = 0; attempt < 4 && res.status === 503 && data.code === 'execution_busy'; attempt++) {
            const seconds = Math.max(Number(res.headers.get('Retry-After')) || 2, 2 ** attempt);
            await new Promise(resolve => setTimeout(resolve, seconds * 1000));
            if (!stillViewing() || !canEdit()) return;
            res = await request();
            data = await res.json();
            ticket = data.ticket;
        }
        const deadline = Date.now() + 95000;
        while (res.status === 202 && Date.now() < deadline) {
            preview.position = data.queue_position;
            updateExamControls();
            if (preview.position) outputElement.textContent = `Sırada: ${preview.position}`;
            const second = Number(res.headers.get('Retry-After')) || 1;
            await new Promise(resolve => setTimeout(resolve, second * 1000));
            if (!stillViewing() || !canEdit()) return;
            res = await fetch('/api/client/preview/' + encodeURIComponent(ticket));
            data = await res.json();
        }
        if (res.status === 202) throw new Error('Çalıştırma sırası zaman aşımına uğradı.');
        if (!res.ok) {
            throw new Error(data.error || 'Sunucu hatası');
        }
        if (stillViewing() && canEdit()) {
            if (custom) {
                const output = document.createElement('pre');
                output.textContent = [data.stdout, data.stderr].filter(Boolean).join('\n') || 'Çıktı yok.';
                outputElement.replaceChildren(output);
            } else {
                renderTestResults(data);
            }
        }
    } catch (err) {
        if (stillViewing() && canEdit()) outputElement.innerHTML = `
            <div style="color:var(--accent-danger, #ef4444); padding: 8px;">
                <i class="bi bi-exclamation-octagon-fill"></i> <strong>Hata:</strong> ${escapeHtml(err.message)}
            </div>
        `;
    } finally {
        if (pendingPreview === preview) {
            pendingPreview = null;
            updateExamControls();
        }
    }
}

function escapeHtml(str) {
    if (str === null || str === undefined) return '';
    return String(str)
        .replace(/&/g, '&amp;')
        .replace(/</g, '&lt;')
        .replace(/>/g, '&gt;')
        .replace(/"/g, '&quot;')
        .replace(/'/g, '&#039;');
}

function renderTestResults(data) {
    const outputElement = document.getElementById('outputBody');
    const results = data.results || [];
    const passedCount = data.passed_count ?? 0;
    const hiddenCount = data.hidden_count ?? 0;

    if (results.length === 0) {
        outputElement.innerHTML = `
            <div style="color:var(--text-muted); padding: 8px;">
                <i class="bi bi-info-circle"></i> Test senaryosu bulunamadı.
            </div>
        `;
        return;
    }

    let html = `
        <div style="margin-bottom: 12px; display: flex; justify-content: space-between; align-items: center; border-bottom: 1px solid var(--border-color); padding-bottom: 8px;">
            <div style="font-weight: 600; font-size: 0.95rem; color: ${passedCount === results.length && results.length > 0 ? 'var(--accent-success, #22c55e)' : 'var(--accent-danger, #ef4444)'};">
                <i class="bi ${passedCount === results.length && results.length > 0 ? 'bi-check-all' : 'bi-x-circle'}"></i> 
                ${passedCount}/${results.length} Açık Test Başarılı
            </div>
            ${hiddenCount > 0 ? `
                <div style="font-size: 0.8rem; color: #f59e0b; background: rgba(245, 158, 11, 0.1); padding: 2px 8px; border-radius: 4px; display: flex; align-items: center; gap: 4px;">
                    <i class="bi bi-lock-fill"></i> ${hiddenCount} Gizli Test
                </div>
            ` : ''}
        </div>
        <div style="display: flex; flex-direction: column; gap: 10px;">
    `;

    results.forEach((r, idx) => {
        const passed = r.passed === true;
        const color = passed ? 'var(--accent-success, #22c55e)' : 'var(--accent-danger, #ef4444)';
        const icon = passed ? 'bi-check-circle-fill' : 'bi-x-circle-fill';
        const badgeBg = passed ? 'rgba(34, 197, 94, 0.15)' : 'rgba(239, 68, 68, 0.15)';
        const expStr = r.expected !== undefined ? escapeHtml(JSON.stringify(r.expected)) : '';
        const actStr = r.actual !== undefined && r.actual !== null ? escapeHtml(JSON.stringify(r.actual)) : '';

        let badgeText = 'Başarılı';
        if (!passed) {
            if (r.error_type === 'timeout') badgeText = '⏰ Zaman Aşımı';
            else if (r.error_type === 'compilation') badgeText = '⚠️ Derleme Hatası';
            else if (r.error_type === 'wrong_answer') badgeText = '❌ Hatalı Sonuç';
            else badgeText = r.error_type || 'Hata';
        }

        const stdout = String(r.stdout ?? '').trim();
        const hasStdout = stdout.length > 0;
        const stdoutBlock = hasStdout ? `
            <div class="test-stdout-box">
                <div class="test-stdout-header">
                    <i class="bi bi-terminal"></i> Konsol Çıktısı (stdout / print)
                </div>
                <pre class="test-stdout-content">${escapeHtml(stdout)}</pre>
            </div>
        ` : '';

        html += `
            <div style="background: rgba(255,255,255,0.03); border: 1px solid var(--border-color); border-radius: 6px; padding: 10px 12px;">
                <div style="display: flex; justify-content: space-between; align-items: center; margin-bottom: 6px;">
                    <span style="font-weight: 600; font-size: 0.85rem; color: ${color};">
                        <i class="bi ${icon}"></i> Test ${idx + 1}
                    </span>
                    <span style="font-size: 0.75rem; padding: 2px 8px; border-radius: 4px; background: ${badgeBg}; color: ${color}; font-weight: 500;">
                        ${escapeHtml(badgeText)}
                    </span>
                </div>
                <div style="font-family: monospace; font-size: 0.82rem; line-height: 1.5;">
                    <div><span style="color: var(--text-muted);">Beklenen:</span> <code style="color: var(--text-primary);">${expStr}</code></div>
                    ${!passed && actStr ? `<div><span style="color: var(--accent-danger, #ef4444);">Alınan:</span> <code style="color: var(--accent-danger, #ef4444);">${actStr}</code></div>` : ''}
                    ${r.error_message ? `
                        <div style="margin-top: 4px; color: var(--accent-danger, #ef4444); font-size: 0.78rem;">
                            <i class="bi bi-info-circle"></i> ${escapeHtml(r.error_message)}
                        </div>
                    ` : ''}
                </div>
                ${stdoutBlock}
            </div>
        `;
    });

    html += '</div>';
    outputElement.innerHTML = html;
}


// ========================================
// Navigation
// ========================================
function prevQuestion() {
    if (currentQuestion > 0) {
        switchToQuestion(currentQuestion - 1);
    }
}

function nextQuestion() {
    if (currentQuestion < questions.length - 1) {
        switchToQuestion(currentQuestion + 1);
    }
}

function updateNavButtons() {
    const prevBtn = document.getElementById('btnPrev');
    const nextBtn = document.getElementById('btnNext');

    prevBtn.disabled = currentQuestion === 0;
    nextBtn.disabled = currentQuestion === questions.length - 1;
}




function updateProgressDots() {
    const dotsContainer = document.getElementById('progressDots');
    dotsContainer.innerHTML = '';

    questions.forEach((q, i) => {
        const dot = document.createElement('div');
        dot.className = 'progress-dot';
        if (i === currentQuestion) dot.classList.add('active');
        dotsContainer.appendChild(dot);
    });

    document.getElementById('progressText').textContent = `${questions.length} Soru`;
}

function updateAnswerIndicators() {
    let answeredCount = 0;
    questions.forEach((question, index) => {
        const code = userCode[question.id + '_' + currentLanguage];
        const answered = Boolean(code?.trim() && code !== question.starterCode[currentLanguage]);
        const tab = document.getElementById(`tab-${index}`);
        if (!tab) return;
        const pending = pendingDrafts.has(question.id);
        const state = pending ? 'Kayıt bekliyor' : answered ? 'Cevaplandı' : 'Cevaplanmadı';
        tab.setAttribute('aria-selected', String(index === currentQuestion));
        tab.tabIndex = index === currentQuestion ? 0 : -1;
        tab.setAttribute('aria-label', `Soru ${index + 1}, ${state}`);
        tab.title = `Soru ${index + 1}: ${question.title} · ${state}`;
        tab.textContent = `${index + 1}${pending ? ' ·' : answered ? ' ✓' : ''}`;
        if (answered) answeredCount++;
    });
    document.getElementById('progressText').textContent = `${answeredCount} / ${questions.length} cevaplandı`;
    const question = questions[currentQuestion];
    const lastSave = savedDraftTimes.get(question?.id);
    document.getElementById('draftStatus').textContent = pendingDrafts.has(question?.id)
        ? 'Kayıt bekliyor' : lastSave ? 'Son kayıt ' + new Date(lastSave).toLocaleTimeString('tr-TR') : '';
}

// ========================================
// Exam Finish
// ========================================
function showFinishModal() {
    if (!canEdit() || !monacoEditor) return;
    const summaryEl = document.getElementById('examSummary');
    
    let summaryHTML = '<div style="margin-bottom: 15px; color: var(--text-secondary);">Sınavı bitirdiğinizde cevaplarınız değerlendirmeye gönderilir.</div>';
    questions.forEach((q, index) => {
        summaryHTML += `
            <div class="exam-summary-item">
                <span class="label">Soru ${index + 1}: ${escapeHtml(q.title)}</span>
            </div>
        `;
    });

    summaryEl.innerHTML = summaryHTML;

    const modal = new bootstrap.Modal(document.getElementById('finishModal'));
    modal.show();
}

async function confirmFinishExam() {
    if (!canEdit() || !monacoEditor) return;
    saveCurrentCode();
    const examId = currentExamId;
    const answers = questions.flatMap(q => {
        const code = userCode[q.id + '_' + currentLanguage];
        return code === undefined ? [] : [{ question_id: 'q' + q.id, code }];
    });
    flushDrafts();
    submittingExamId = examId;
    updateExamControls();
    bootstrap.Modal.getInstance(document.getElementById('finishModal'))?.hide();
    try {
        await writes;
        const response = await postJson('/api/client/submit', {
            exam_id: examId, questions: answers, edit_events: [...pendingEdits.values()].slice(0, EDIT_BATCH_LIMIT),
        });
        const result = await response.json();
        if (!response.ok) throw new Error(result.error || 'Teslim başarısız.');
        if (examId === currentExamId) {
            submitted = true;
            submissionAcknowledgedAt = performance.now();
            pendingDrafts.clear();
            pendingEdits.clear();
            persistDrafts();
            updateAnswerIndicators();
            document.getElementById('draftSaveError').hidden = true;
            document.getElementById('overlayEnded').classList.add('active');
            showToast('Cevaplarınız teslim edildi.', 'success');
        }
    } catch (error) {
        if (examId === currentExamId && !submitted) showToast(error.message, 'error');
    } finally {
        if (submittingExamId === examId) {
            submittingExamId = null;
            updateExamControls();
        }
    }
}

function showToast(message, type = 'info') {
    const container = document.getElementById('toastContainer');
    const toast = document.createElement('div');
    toast.className = `custom-toast ${type}`;

    let icon = 'info-circle';
    if (type === 'success') icon = 'check-circle';
    if (type === 'error') icon = 'x-circle';

    toast.innerHTML = `
        <i class="bi bi-${icon}" style="font-size: 1.1rem; color: var(--accent-${type === 'error' ? 'danger' : type === 'success' ? 'success' : 'primary'});"></i>
        <span style="font-size: 0.85rem; color: var(--text-primary);">${escapeHtml(message)}</span>
    `;

    container.appendChild(toast);

    setTimeout(() => {
        toast.style.animation = 'slideOut 0.3s ease forwards';
        setTimeout(() => toast.remove(), 300);
    }, 3000);
}

let _lastExamState = null;   // önceki state (ilk yüklemeyi tetiklemek için)
let pollPending = false;
let processEvents = Promise.resolve();

function canEdit() {
    return _lastExamState === 'running' && hydrated && rulesRead && !submitted
        && submittingExamId !== currentExamId && activeDeadline > Date.now() / 1000 + serverClockOffset;
}

function reportProcessEvent(kind) {
    if (!canEdit()) return;
    const question = questions[currentQuestion];
    const payload = { exam_id: currentExamId, question_id: question && 'q' + question.id, kind };
    processEvents = processEvents.then(() => postJson('/api/client/process_event', payload)).catch(() => {});
}

function startStatusPolling() {
    doPoll();
    setInterval(doPoll, 3000);
}

async function doPoll() {
    if (pollPending) return;
    pollPending = true;
    try {
        const question = questions[currentQuestion];
        const query = question ? '?' + new URLSearchParams({
            exam_id: currentExamId, question_id: 'q' + question.id
        }) : '';
        const requestedAt = Date.now() / 1000;
        const pollStarted = performance.now();
        const endpoint = questions.length ? 'heartbeat' : 'status';
        const res = await fetch('/api/client/exam/' + endpoint + query);
        if (res.status === 401) {
            window.location.href = '/login';
            return;
        }
        if (!res.ok) throw new Error('Sınav durumu alınamadı.');
        const status = await res.json();
        const reconnecting = !document.getElementById('reconnectBanner').hidden;
        if (Number.isFinite(status.server_time)) {
            serverClockOffset = status.server_time - (requestedAt + Date.now() / 1000) / 2;
        }
        document.getElementById('reconnectBanner').hidden = true;
        handleExamStatus(status, pollStarted);
        if (reconnecting && hydrated) flushDrafts();
    } catch {
        document.getElementById('reconnectBanner').hidden = false;
    } finally {
        pollPending = false;
    }
}

function handleExamStatus(status, pollStarted = performance.now()) {
    const examData = status.exam || {};
    const nextExamId = examData.exam_id || null;
    if (nextExamId !== currentExamId) {
        currentExamId = nextExamId;
        hydrated = false;
        restoring = false;
        submitted = false;
        submissionAcknowledgedAt = 0;
        submittingExamId = null;
        pendingPreview = null;
        writes = Promise.resolve();
        userCode = {};
        pendingDrafts.clear();
        pendingEdits.clear();
        savedDraftTimes.clear();
        lastEditTimes.clear();
        warnedMinutes.clear();
        lastExtraSeconds = 0;
        rulesRead = false;
        try {
            rulesRead = sessionStorage.getItem(draftStorageKey() + '.rules') === 'read';
        } catch {
            // Ask for acknowledgement when session storage is unavailable.
        }
        questions.length = 0;
        document.getElementById('researchConsent').checked = false;
        document.getElementById('draftSaveError').hidden = true;
    }
    const previous = examTimeSeconds;
    if (_lastExamState === 'running' && (status.state === 'paused' || status.state === 'ended')) {
        flushDrafts(true);
    }
    _lastExamState = status.state;
    const extraSeconds = status.extra_seconds || 0;
    if (hydrated && extraSeconds > lastExtraSeconds && !submitted && status.state !== 'ended') {
        const minutes = (extraSeconds - lastExtraSeconds) / 60;
        warnedMinutes.clear();
        showToast(`Sınav sürenize ${minutes} dakika eklendi.`, 'success');
    }
    lastExtraSeconds = extraSeconds;
    activeDeadline = status.state === 'running'
        ? status.deadline ?? Date.now() / 1000 + serverClockOffset + status.remaining_seconds
        : null;
    if (status.submitted || pollStarted >= submissionAcknowledgedAt) {
        const reopened = submitted && !status.submitted && status.state !== 'ended';
        submitted = Boolean(status.submitted);
        if (reopened) {
            hydrated = false;
            showToast('Tesliminiz yeniden açıldı.', 'info');
        }
    }
    if (status.remaining_seconds >= 0) examTimeSeconds = Math.ceil(status.remaining_seconds);
    warnRemaining(previous);
    const recoverable = status.state === 'running' || status.state === 'paused' || status.pending_close;
    if (recoverable && !submitted && !questions.length && status.question_order?.length) {
        _loadQuestionsFromApi(status.questions, examData, status.question_order);
    }
    if (recoverable && !submitted && !hydrated && !restoring && questions.length) {
        restoreCodesFromTimeMachine();
    }
    if (submitted || (status.state === 'ended' && !status.pending_close)) {
        pendingDrafts.clear();
        pendingEdits.clear();
        persistDrafts();
        updateAnswerIndicators();
    } else if (hydrated && status.pending_close) {
        flushDrafts(true);
    }

    document.getElementById('overlayWaiting').classList.toggle('active', status.state === 'idle');
    document.getElementById('overlayPaused').classList.toggle('active', status.state === 'paused' && !submitted);
    document.getElementById('overlayEnded').classList.toggle('active', status.state === 'ended' || submitted);
    document.getElementById('researchConsentRow').hidden = !status.research_opt_in;
    document.getElementById('integrityDisclosure').textContent =
        status.integrity_disclosure || 'Sınav güvenliği için kod geçmişi, düzenleme ölçümleri, odak, pano ve pencere olayları ile IP adresiniz kaydedilir. İnceleme işaretleri öğretim elemanı tarafından değerlendirilir.';
    document.getElementById('researchDisclosure').textContent =
        status.research_disclosure || 'Araştırmaya katılım gönüllüdür ve notunuzu etkilemez. Veriler dışa aktarılana kadar tercihinizi değiştirebilirsiniz.';
    const consent = document.getElementById('researchConsent');
    if (!consent.disabled) consent.checked = Boolean(status.research_consent);
    const resources = document.getElementById('examResources');
    if (status.state === 'running' && status.resources && !submitted) {
        resources.replaceChildren(...Object.entries(status.resources).map(([id, title]) => {
            const button = document.createElement('button');
            button.type = 'button';
            button.className = 'dropdown-item';
            button.textContent = title;
            button.onclick = () => showExamResource(id);
            return button;
        }));
    } else {
        resources.replaceChildren();
    }
    resources.hidden = resources.childElementCount === 0;
    const rules = document.getElementById('examRulesDialog');
    if (!rulesRead && recoverable && status.state !== 'ended' && !submitted && !rules.open) {
        rules.showModal();
    }
    updateExamControls();

    if (status.state === 'running' && !submitted && examTimeSeconds > 0) {
        if (!timerInterval) startTimer();
    } else if (timerInterval) {
        clearInterval(timerInterval);
        timerInterval = null;
    }
    updateTimerDisplay();
}

async function showExamResource(id) {
    try {
        const query = new URLSearchParams({ exam_id: currentExamId });
        const response = await fetch('/api/client/resource/' + encodeURIComponent(id) + '?' + query);
        if (!response.ok) throw new Error('Kaynak yüklenemedi.');
        const resource = await response.json();
        document.getElementById('examResourceTitle').textContent = resource.title;
        document.getElementById('examResourceText').textContent = resource.text;
        document.getElementById('examResourceDialog').showModal();
    } catch (error) {
        showToast(error.message, 'error');
    }
}

function updateExamControls() {
    _setEditorReadOnly(!canEdit());
    const enabled = Boolean(monacoEditor) && canEdit();
    document.querySelector('.btn-finish-exam').disabled = !enabled;
    const run = document.getElementById('btnRunCode');
    run.disabled = !enabled || Boolean(pendingPreview);
    document.getElementById('btnCustomInput').disabled = run.disabled;
    run.innerHTML = pendingPreview
        ? '<i class="bi bi-hourglass-split"></i> ' + (pendingPreview.position
            ? `Sırada: ${escapeHtml(pendingPreview.position)}` : 'Çalıştırılıyor...')
        : '<i class="bi bi-play-fill"></i> Çalıştır';
}

/** Editörü read-only veya yazılabilir yapar */
function _setEditorReadOnly(readonly) {
    if (monacoEditor) {
        monacoEditor.updateOptions({ readOnly: readonly });
    }
}

/**
 * API'dan gelen soruları yerel `questions` dizisine çevirir
 * ve mevcut soru sistemini çalıştırır.
 */
function _loadQuestionsFromApi(questionsObj, examData, order) {
    // Dil: API'dan gelen language alanı
    const lang = (examData.language || 'python').toLowerCase();
    if (['python', 'cpp', 'csharp'].includes(lang)) {
        currentLanguage = lang;
        const sel = document.getElementById('languageSelect');
        if (sel) {
            sel.value = currentLanguage;
            sel.disabled = true; // Sınav dili kilitli — öğrenci değiştiremez
            sel.title = 'Sınav dili: ' + lang.toUpperCase();
        }
    }

    // soruları yeniden oluştur
    questions.length = 0;  // dizini temizle
    order.forEach(key => {
        const q = questionsObj[key];
        const funcName = q.function_name || '';
        const parameters = Array.isArray(q.parameters) ? q.parameters : [];
        const returnType = q.return_type || '';
        const visibleTests = q['test-cases'] || [];
        const totalTests = q.total_tests !== undefined ? q.total_tests : visibleTests.length;
        const hiddenTests = Math.max(0, totalTests - visibleTests.length);

        const examples = visibleTests.map((tc, i) => {
            let inVal = tc.input;
            if (typeof inVal === 'object') {
                inVal = JSON.stringify(inVal);
            }
            let outVal = tc.expected !== undefined ? tc.expected : tc.output;
            if (typeof outVal === 'object') {
                outVal = JSON.stringify(outVal);
            }
            return {
                input: inVal !== undefined ? inVal : '',
                output: outVal !== undefined ? outVal : '',
                explanation: ''
            };
        });

        const defaults = {
            python: '# Kodunuzu buraya yazın\n',
            cpp: '#include <iostream>\nusing namespace std;\n\nint main() {\n    // Kodunuzu buraya yazın\n    return 0;\n}\n',
            csharp: 'using System;\n\npublic class Program {\n    public static void Main() {\n        // Kodunuzu buraya yazın\n    }\n}\n',
        };
        const supplied = q.starter_code ?? q['starter-code'];
        const starter = typeof supplied === 'object' ? supplied?.[lang] : supplied;
        if (typeof starter === 'string') defaults[lang] = starter;

        questions.push({
            id: key,
            title: q.title || `Soru ${key}`,
            difficulty: ['easy', 'medium', 'hard'].includes(q.difficulty) ? q.difficulty : null,
            points: q.points || 0,
            category: funcName ? 'Fonksiyon' : '',
            description: q.description || '',
            functionName: funcName,
            parameters: parameters,
            returnType: returnType,
            totalTests: totalTests,
            hiddenTests: hiddenTests,
            examples,
            constraints: [
                `Çalışma süresi sınırı: ${q['run-time-limit']} saniye`,
                `Bellek sınırı: ${q['memory-limit']} MB`,
            ],
            starterCode: defaults,
        });
    });

    // Tab + soru panelini güncelle
    currentQuestion = 0;
    initializeTabs();
    loadQuestion(0);

    // TimeMachine: sorular yüklendikten sonra öğrenci kodlarını restore et
    startTimeMachineAutosave();
}


// ========================================
// TimeMachine — Autosave & Restore
// ========================================

let _autosaveInterval = null;

function startTimeMachineAutosave() {
    if (_autosaveInterval) return;
    _autosaveInterval = setInterval(() => {
        if (canEdit()) flushDrafts();
    }, 10000);
}

function draftStorageKey() {
    return 'examide.drafts.' + document.body.dataset.studentNo + '.' + currentExamId;
}

function persistDrafts() {
    try {
        const key = draftStorageKey();
        if (pendingDrafts.size || pendingEdits.size) localStorage.setItem(key, JSON.stringify({
            answers: [...pendingDrafts.values()], edits: [...pendingEdits.values()],
        }));
        else localStorage.removeItem(key);
    } catch {
        // Saving to the server still works when browser storage is unavailable.
    }
}

function acknowledgeDrafts(answers, edits = [], savedAt = {}) {
    for (const answer of answers) {
        const id = answer.question_id.slice(1);
        if (pendingDrafts.get(id)?.edited_at === answer.edited_at) pendingDrafts.delete(id);
        const savedTime = savedAt[answer.question_id];
        if (savedTime && (!savedDraftTimes.has(id) || savedTime > savedDraftTimes.get(id))) {
            savedDraftTimes.set(id, savedTime);
        }
    }
    for (const edit of edits) pendingEdits.delete(edit.id);
    persistDrafts();
    updateAnswerIndicators();
}

function flushDrafts(urgent = false) {
    if (!hydrated || (!pendingDrafts.size && !pendingEdits.size) || submitted) return;
    const examId = currentExamId;
    const answers = [...pendingDrafts.values()];
    const send = async () => {
        if (examId !== currentExamId || submitted) return;
        const edits = [...pendingEdits.values()].slice(0, EDIT_BATCH_LIMIT);
        if (!answers.length && !edits.length) return;
        const body = { exam_id: examId, answers, edit_events: edits };
        try {
            const size = new TextEncoder().encode(JSON.stringify(body)).length;
            const response = await postJson('/api/client/save_code', body, urgent && size <= 60 * 1024);
            if (!response.ok) throw new Error('Kaydedilemedi');
            const result = await response.json();
            if (examId === currentExamId) {
                acknowledgeDrafts(answers, edits, result.saved_at);
                document.getElementById('draftSaveError').hidden = true;
            }
        } catch {
            if (examId === currentExamId) document.getElementById('draftSaveError').hidden = false;
        }
    };
    if (urgent) send();
    else writes = writes.then(send);
}

async function restoreCodesFromTimeMachine() {
    const examId = currentExamId;
    restoring = true;
    try {
        const res = await fetch('/api/client/my_codes?' + new URLSearchParams({ exam_id: examId }));
        if (!res.ok) return;
        const saved = await res.json();
        if (examId !== currentExamId) return;
        for (const [key, snapshot] of Object.entries(saved)) {
            const id = key.slice(1);
            userCode[id + '_' + (snapshot.lang || currentLanguage)] = snapshot.code;
            savedDraftTimes.set(id, snapshot.saved_at);
            if (Number.isFinite(snapshot.edited_at)) lastEditTimes.set(id, snapshot.edited_at);
        }
        try {
            const stored = JSON.parse(localStorage.getItem(draftStorageKey()) || '[]');
            const drafts = Array.isArray(stored) ? stored : stored.answers || [];
            for (const draft of drafts) {
                const id = draft.question_id.slice(1);
                if (!questions.some(q => q.id === id) || typeof draft.code !== 'string'
                    || !Number.isFinite(draft.edited_at) || draft.edited_at <= (saved[draft.question_id]?.edited_at || 0)) continue;
                pendingDrafts.set(id, draft);
                lastEditTimes.set(id, draft.edited_at);
                userCode[id + '_' + currentLanguage] = draft.code;
            }
            for (const entry of (stored.edits || []).slice(-EDIT_BUFFER_LIMIT)) {
                if (typeof entry?.id === 'string') pendingEdits.set(entry.id, entry);
            }
            persistDrafts();
        } catch {
            // An invalid local draft does not prevent the server draft from loading.
        }
        hydrated = true;
        loadCodeForCurrentQuestion();
        updateAnswerIndicators();
        updateExamControls();
        flushDrafts();
    } catch {
        // Retry on the next status poll.
    } finally {
        if (examId === currentExamId) restoring = false;
    }
}
