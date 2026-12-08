// Run with Playwright against the disposable ExamIDE stack and synthetic data.
const assert = require('node:assert/strict');
const { execFileSync } = require('node:child_process');
const { randomUUID } = require('node:crypto');
const { chromium } = require(process.env.EXAMIDE_PLAYWRIGHT_PACKAGE || 'playwright-core');

const base = (process.argv[2] || 'http://127.0.0.1:5083').replace(/\/$/, '');
const examId = 'browser_' + randomUUID();
const studentId = () => 's' + randomUUID().slice(0, 8);
const description = 'Array <values>\nKeep this second line.';
const firstCode = 'print(input())';
const secondCode = 'print(input())  # second student';
const exam = {
    exam_id: examId, time: 15, language: 'python', name: 'Synthetic browser regression',
    description: 'Browser smoke fixture', research_opt_in: true, questions: {
        '1': { title: 'Array <values>', description, points: 50, 'run-time-limit': 5, 'memory-limit': 128,
            'test-cases': [{ input: 'hello\n', expected: 'hello' }] },
        '2': { title: 'Second question', description: 'Echo again.', points: 50,
            'run-time-limit': 5, 'memory-limit': 128,
            'test-cases': [{ input: null, expected: null }, { input: '', expected: '' }] },
    },
};

async function waitForBackend() {
    for (let attempt = 0; attempt < 30; attempt++) {
        try {
            if ((await fetch(base + '/login', { signal: AbortSignal.timeout(2000) })).ok) return;
        } catch {
            // Nginx may accept the connection before Gunicorn is ready.
        }
        await new Promise(resolve => setTimeout(resolve, 500));
    }
    throw new Error('The smoke-test backend did not return');
}

async function waitForRequest(signal, label) {
    let timeout;
    try {
        await Promise.race([signal.promise, new Promise((_, reject) => {
            timeout = setTimeout(() => reject(new Error(label + ' request did not arrive')), 10000);
        })]);
    } finally {
        clearTimeout(timeout);
    }
}

async function waitForPage(page, condition, argument) {
    // Playwright's waitForFunction compiles a string in the page, which strict CSP blocks.
    const deadline = Date.now() + 30000;
    while (Date.now() < deadline) {
        if (await page.evaluate(condition, argument)) return;
        await new Promise(resolve => setTimeout(resolve, 100));
    }
    throw new Error('Browser condition timed out: ' + condition);
}

async function main() {
    assert(process.env.EXAMIDE_ADMIN_TOKEN, 'Set EXAMIDE_ADMIN_TOKEN for the disposable stack');
    const browser = await chromium.launch();
    const external = [];
    const errors = [];
    async function pageFor() {
        const context = await browser.newContext();
        await context.route('**/*', route => {
            const url = route.request().url();
            if (url.startsWith(base + '/')) return route.continue();
            external.push(url);
            return route.abort();
        });
        const page = await context.newPage();
        page.on('pageerror', error => errors.push(error.message));
        await page.addInitScript(() => {
            window.cspViolations = [];
            document.addEventListener('securitypolicyviolation', event => {
                window.cspViolations.push([event.violatedDirective, event.blockedURI]);
            });
        });
        return page;
    }

    const operator = await pageFor();
    const student = await pageFor();
    const firstId = studentId();
    const secondId = studentId();
    const firstName = "O'Reilly <Lab>";
    const secondName = 'Second Lab';
    try {
        await operator.goto(base + '/admin/login');
        await operator.locator('[name="access_code"]').fill(process.env.EXAMIDE_ADMIN_TOKEN);
        await operator.locator('form button[type="submit"]').click();
        await waitForPage(operator, () => typeof restoreExamState === 'function');
        const start = async definition => {
            await operator.locator('#rosterFile').setInputFiles({
                name: 'roster.csv', mimeType: 'text/csv',
                buffer: Buffer.from('student_no,first_name,last_name\n' +
                    firstId + ",O'Reilly,<Lab>\n" + secondId + ',Second,Lab\n'),
            });
            const [download] = await Promise.all([
                operator.waitForEvent('download'),
                operator.locator('#rosterForm button').click(),
            ]);
            const chunks = [];
            for await (const chunk of await download.createReadStream()) chunks.push(chunk);
            const codes = Object.fromEntries(Buffer.concat(chunks).toString('utf8').trim().split(/\r?\n/).slice(1)
                .map(row => row.split(',')));
            assert.deepEqual(Object.keys(codes), [firstId, secondId]);
            await operator.locator('#jsonFileInput').setInputFiles({
                name: 'synthetic.json', mimeType: 'application/json',
                buffer: Buffer.from(JSON.stringify(definition)),
            });
            const [started] = await Promise.all([
                operator.waitForResponse(response => response.url().endsWith('/api/admin/start_exam')),
                operator.locator('#btnStart').click(),
            ]);
            assert.equal(started.status(), 200, await started.text());
            await waitForPage(operator, id => globalExamId === id && examState === 'running', definition.exam_id);
            return codes;
        };
        const codes = await start(exam);
        await student.goto(base + '/login');
        for (const [name, value] of Object.entries({ ogrenci_no: firstId, access_code: codes[firstId] })) {
            await student.locator('[name="' + name + '"]').fill(value);
        }
        await student.locator('form').evaluate(form => form.submit());
        await student.locator('#examRulesDialog').waitFor({ state: 'visible' });
        assert((await student.locator('#integrityDisclosure').textContent()).includes('IP'));
        if (process.env.EXAMIDE_RESEARCH_KEY) {
            assert(await student.locator('#researchConsent').isVisible());
            assert.equal(await student.locator('#researchConsent').isChecked(), false);
        }
        await student.locator('#acknowledgeExamRules').click();
        await waitForPage(student, () => window.monaco && canEdit() && monacoEditor);
        const edit = (page, code) => page.evaluate(value => {
            monacoEditor.executeEdits('smoke', [{ range: monacoEditor.getModel().getFullModelRange(), text: value }]);
        }, code);
        const prompt = student.locator('.question-description');
        assert.equal(await prompt.textContent(), description);
        assert.equal(await prompt.locator('values').count(), 0);
        assert.equal(await prompt.evaluate(node => getComputedStyle(node).whiteSpace), 'pre-wrap');

        let saveAttempts = 0;
        await student.route('**/api/client/save_code', route => {
            saveAttempts++;
            if (saveAttempts === 1) return route.fulfill({ status: 503, json: { error: 'Synthetic save failure' } });
            return route.continue();
        });
        await edit(student, firstCode);
        await student.locator('#draftSaveError').waitFor({ state: 'visible', timeout: 15000 });
        await student.locator('#draftSaveError').waitFor({ state: 'hidden', timeout: 15000 });
        assert(saveAttempts >= 2);
        const drafts = await student.request.get(base + '/api/client/my_codes?exam_id=' + examId);
        assert.equal((await drafts.json()).q1.code, firstCode);
        await student.unroute('**/api/client/save_code');
        console.log('Failed autosave shown and retried successfully.');

        const override = process.env.EXAMIDE_SMOKE_COMPOSE_OVERRIDE;
        if (override) {
            execFileSync('docker', ['compose', '-p', process.env.EXAMIDE_SMOKE_PROJECT || 'examide-repair-smoke',
                '-f', 'docker-compose.yml', '-f', override, 'up', '-d', '--no-deps', '--no-build',
                '--force-recreate', 'backend'], { stdio: 'inherit' });
            await waitForBackend();
        }
        await student.reload();
        await waitForPage(student, code => typeof canEdit === 'function' && canEdit()
            && monacoEditor?.getValue() === code, firstCode);
        console.log(override ? 'Draft restored after backend restart.' : 'Draft restored after reload.');

        const previewStarted = Promise.withResolvers();
        const releasePreview = Promise.withResolvers();
        await student.route('**/api/client/test', async route => {
            previewStarted.resolve();
            await releasePreview.promise;
            await route.fulfill({ status: 503, json: { error: 'Stale preview response' } });
        });
        await student.locator('#btnRunCode').click();
        try {
            await waitForRequest(previewStarted, 'Preview');
            await student.locator('#tab-1').click();
        } finally {
            releasePreview.resolve();
        }
        await waitForPage(student, () => pendingPreview === null);
        assert(!(await student.locator('#outputBody').innerText()).includes('Stale preview response'));
        assert.deepEqual(await student.locator('#questionBody .example-content code').allTextContents(),
            ['null', 'null', '', '']);
        await student.unroute('**/api/client/test');
        await student.locator('#tab-0').click();
        await student.locator('#btnRunCode').click();
        await waitForPage(student, () => document.getElementById('outputBody').innerText.includes('hello'));
        const ticket = 'synthetic-browser-queue';
        let queuedResult;
        await student.route('**/api/client/test', async route => {
            assert.equal(route.request().headers().prefer, 'respond-async');
            queuedResult = await (await route.fetch()).json();
            await route.fulfill({ status: 202, json: { ticket, status: 'queued', queue_position: 2 } });
        });
        await student.route('**/api/client/preview/' + ticket, route => route.fulfill({ json: queuedResult }));
        await student.locator('#btnRunCode').click();
        await student.locator('#outputBody').getByText('Sırada: 2').waitFor();
        await waitForPage(student, () => document.getElementById('outputBody').innerText.includes('hello'));
        await student.unroute('**/api/client/test');
        await student.unroute('**/api/client/preview/' + ticket);

        await student.locator('#btnCustomInput').click();
        await student.locator('#customStdin').fill('custom input\n');
        await student.locator('#customInputDialog button[value=run]').click();
        await waitForPage(student, () => document.getElementById('outputBody').innerText.includes('custom input'));
        const heartbeat = '**/api/client/exam/heartbeat?*';
        await student.route(heartbeat, route => route.abort());
        await student.evaluate(() => doPoll());
        await student.locator('#reconnectBanner').waitFor({ state: 'visible' });
        assert(await student.evaluate(() => canEdit()));
        await student.unroute(heartbeat);
        await student.evaluate(() => doPoll());
        await student.locator('#reconnectBanner').waitFor({ state: 'hidden' });

        const submitStarted = Promise.withResolvers();
        const releaseSubmit = Promise.withResolvers();
        await student.route('**/api/client/submit', async route => {
            submitStarted.resolve();
            await releaseSubmit.promise;
            await route.continue();
        });
        await student.locator('.btn-finish-exam').click();
        await student.locator('.btn-confirm-finish').click();
        try {
            await waitForRequest(submitStarted, 'Submission');
            await student.evaluate(() => doPoll());
            assert(await student.locator('.btn-finish-exam').isDisabled());
            assert(await student.evaluate(() => monacoEditor.getRawOptions().readOnly));
        } finally {
            releaseSubmit.resolve();
        }
        await student.locator('#overlayEnded').waitFor({ state: 'visible' });
        console.log('Stale preview discarded and editor stayed locked through submission.');

        const second = await browser.newContext();
        await second.request.post(base + '/login', {
            form: { ogrenci_no: secondId, access_code: codes[secondId] },
        });
        const secondSave = await second.request.post(base + '/api/client/save_code', {
            data: { exam_id: examId, question_id: 'q1', code: secondCode },
        });
        assert.equal(secondSave.status(), 200);
        await operator.evaluate(() => fetchStudents());
        await operator.locator('#tableAccordion > .accordion-header').click();
        const firstRow = operator.locator('#studentList tr').filter({ hasText: firstId });
        const secondRow = operator.locator('#studentList tr').filter({ hasText: secondId });
        assert.equal(await firstRow.locator('.student-name').textContent(), firstName);
        assert.equal(await firstRow.locator('.student-name lab').count(), 0);

        const playbackStarted = Promise.withResolvers();
        const releasePlayback = Promise.withResolvers();
        await operator.route('**/student/' + firstId + '/live_code?*', async route => {
            playbackStarted.resolve();
            await releasePlayback.promise;
            await route.fulfill({ json: { q1: { code: 'stale playback response' } } });
        });
        await firstRow.locator('button').click();
        try {
            await waitForRequest(playbackStarted, 'Playback');
            await secondRow.locator('button').click();
            await waitForPage(operator, code => document.getElementById('playbackCode').value === code, secondCode);
        } finally {
            releasePlayback.resolve();
        }
        await waitForPage(operator, name => document.getElementById('playbackStatus').textContent.includes(name), secondName);
        await operator.waitForTimeout(100);
        assert.equal(await operator.locator('#playbackCode').inputValue(), secondCode);
        await operator.locator('#btnModeHistory').click();
        await waitForPage(operator, code => document.getElementById('playbackCode').value === code
            && document.getElementById('playbackStatus').textContent.includes('Geçmiş'), secondCode);

        await operator.evaluate(() => endExam());
        await waitForPage(operator, () => examState === 'ended');
        await waitForPage(operator, () => !examClosing);
        const nextId = examId + '_next';
        const nextCodes = await start({ ...exam, exam_id: nextId, name: 'Second sitting', time: '0:24' });
        assert(await operator.locator('#playbackAccordion').isHidden());
        await student.goto(base + '/login');
        await student.locator('[name="ogrenci_no"]').fill(firstId);
        await student.locator('[name="access_code"]').fill(nextCodes[firstId]);
        await student.locator('form').evaluate(form => form.submit());
        await student.locator('#acknowledgeExamRules').click();
        await waitForPage(student, () => window.monaco && canEdit() && monacoEditor);
        await student.evaluate(() => clearInterval(_autosaveInterval));
        await waitForPage(student, () => examTimeSeconds <= 4);
        const finalCode = 'print(input())  # final unflushed edit';
        const finalSave = student.waitForResponse(response =>
            response.url().endsWith('/api/client/save_code') && response.ok());
        await edit(student, finalCode);
        await student.locator('#overlayEnded').waitFor({ state: 'visible' });
        await finalSave;
        const finalDraft = await student.request.get(base + '/api/client/my_codes?exam_id=' + nextId);
        assert.equal((await finalDraft.json()).q1.code, finalCode);
        await waitForPage(operator, () => !examClosing && examState === 'ended');
        const gradingDeadline = Date.now() + 15000;
        let finalResult;
        while (!finalResult && Date.now() < gradingDeadline) {
            const response = await operator.request.get(base + '/api/admin/exam/' + nextId + '/results');
            assert(response.ok());
            finalResult = (await response.json()).find(result => result.student_id === firstId && result.graded_at);
            if (!finalResult) await new Promise(resolve => setTimeout(resolve, 500));
        }
        assert.equal(finalResult?.questions.find(question => question.question_id === 'q1').code, finalCode);
        assert.deepEqual(await operator.evaluate(() => window.cspViolations), []);
        assert.deepEqual(await student.evaluate(() => window.cspViolations), []);
        assert.deepEqual(external, []);
        assert.deepEqual(errors, []);
        console.log('Browser regressions passed: strict CSP, queue status, consent, custom input, reconnect, autosave, deadline flush, submission and playback.');
    } finally {
        await operator.evaluate(() => fetch('/api/admin/end_exam', { method: 'POST' })).catch(() => {});
        await browser.close();
    }
}

main().catch(error => {
    console.error(error);
    process.exitCode = 1;
});
