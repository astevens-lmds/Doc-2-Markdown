// Run with: node --test tests/frontend.test.js. No browser or external requests.
const assert = require('node:assert/strict');
const test = require('node:test');
const path = require('node:path');

const frontend = require(path.join(__dirname, '../frontend/app.js'));

function makeMockEnv(fetchHandler) {
    class MockClassList {
        constructor(el) {
            this.el = el;
            this.set = new Set();
        }
        add(...names) { names.forEach(n => this.set.add(n)); }
        remove(...names) { names.forEach(n => this.set.delete(n)); }
        toggle(name, force) {
            if (force === undefined) {
                if (this.set.has(name)) this.set.delete(name);
                else this.set.add(name);
            } else if (force) this.set.add(name);
            else this.set.delete(name);
        }
        contains(name) { return this.set.has(name); }
    }

    class MockElement {
        constructor(tag = 'div', id = '') {
            this.tagName = tag.toUpperCase();
            this.id = id;
            this.value = '';
            this.textContent = '';
            this.className = '';
            this.checked = false;
            this.disabled = false;
            this.style = {};
            this.dataset = {};
            this.attrs = {};
            this.children = [];
            this.listeners = {};
            this.classList = new MockClassList(this);
            this.clicked = 0;
            this.focused = false;
        }
        addEventListener(ev, fn) {
            (this.listeners[ev] ||= []).push(fn);
        }
        async trigger(ev, eventObj = {}) {
            const payload = { preventDefault() {}, stopPropagation() {}, target: this, ...eventObj };
            for (const fn of this.listeners[ev] || []) {
                await fn(payload);
            }
        }
        setAttribute(k, v) { this.attrs[k] = String(v); }
        getAttribute(k) { return this.attrs[k] ?? null; }
        removeAttribute(k) { delete this.attrs[k]; }
        appendChild(child) { this.children.push(child); return child; }
        replaceChildren(...kids) { this.children = [...kids]; }
        click() { this.clicked++; return this.trigger('click'); }
        focus() { this.focused = true; }
    }

    const elements = new Map();
    const docListeners = {};
    const get = id => {
        if (!elements.has(id)) elements.set(id, new MockElement('div', id));
        return elements.get(id);
    };
    const meta = new MockElement('meta');
    meta.content = 'test-session-token';

    global.document = {
        getElementById: get,
        querySelector: sel => sel === 'meta[name="session-token"]' ? meta : get(sel),
        querySelectorAll: () => [],
        createElement: tag => new MockElement(tag),
        createTextNode: txt => ({ nodeType: 3, textContent: txt }),
        addEventListener: (ev, fn) => { (docListeners[ev] ||= []).push(fn); },
        async dispatch(ev, eventObj = {}) {
            const payload = { preventDefault() {}, stopPropagation() {}, target: { tagName: 'BODY' }, ...eventObj };
            for (const fn of docListeners[ev] || []) await fn(payload);
        },
    };
    global.fetch = async (url, options = {}) => {
        assert.equal(options.headers['X-Session-Token'], 'test-session-token');
        assert.equal(options.mode, 'same-origin');
        return fetchHandler(url, options);
    };
    global.FormData = class MockFormData {
        constructor() { this.entries = []; }
        append(k, v) { this.entries.push([k, v]); }
    };
    global.confirm = () => true;
    const revoked = [];
    global.URL = {
        createObjectURL: () => 'blob:mock-' + Math.random().toString(36).slice(2),
        revokeObjectURL: u => revoked.push(u),
    };
    global.navigator = { clipboard: { writeText: async () => {} } };
    global.setTimeout = () => 1;
    global.clearTimeout = () => {};

    return { get, elements, revoked };
}

test('presets toggle between Fast and Accurate and sync Force OCR', async () => {
    const { get } = makeMockEnv(async url => {
        if (url === '/api/status') return { ok: true, json: async () => ({ status: 'online', supported_extensions: ['.pdf', '.docx'] }) };
        if (url === '/api/config') return { ok: true, json: async () => ({ local_base_url: 'http://127.0.0.1:11434/v1', local_model: '', local_acknowledged: false, retention_days: 7, input_roots: [] }) };
        if (url === '/api/about') return { ok: true, json: async () => ({ version: '3.2.0a1', licences: [] }) };
        return { ok: true, json: async () => [] };
    });

    const app = frontend.initDoc2MdApp();
    await new Promise(setImmediate);

    assert.equal(app.state.preset, 'fast');
    assert.equal(get('opt-force-ocr').checked, false);

    await get('preset-accurate').trigger('click');
    assert.equal(app.state.preset, 'accurate');
    assert.equal(get('opt-force-ocr').checked, true);
    assert.equal(get('preset-accurate').getAttribute('aria-pressed'), 'true');
    assert.equal(get('preset-fast').getAttribute('aria-pressed'), 'false');

    get('opt-force-ocr').checked = false;
    await get('opt-force-ocr').trigger('change');
    assert.equal(app.state.preset, 'fast');
});

test('drop handling traverses folders recursively and skips AppleDouble ._ files', async () => {
    const fileEntry = name => ({
        isFile: true,
        isDirectory: false,
        file: cb => cb({ name }),
    });
    const dirEntry = (children) => {
        let done = false;
        return {
            isFile: false,
            isDirectory: true,
            createReader: () => ({
                readEntries: cb => {
                    if (done) cb([]);
                    else { done = true; cb(children); }
                },
            }),
        };
    };

    const nested = dirEntry([
        fileEntry('brief.pdf'),
        fileEntry('._brief.pdf'),
        fileEntry('.DS_Store'),
        dirEntry([fileEntry('exhibit.docx')]),
    ]);

    const files = await frontend.collectDroppedFiles({
        items: [{ webkitGetAsEntry: () => nested }],
    });
    assert.deepEqual(files.map(f => f.name), ['brief.pdf', 'exhibit.docx']);
});

test('queue states and partial marking never present partial as complete', () => {
    assert.deepEqual(frontend.deriveJobStatus({ status: 'queued' }), { key: 'queued', label: 'Queued' });
    assert.deepEqual(frontend.deriveJobStatus({ status: 'running' }), { key: 'running', label: 'Running' });
    assert.deepEqual(frontend.deriveJobStatus({ status: 'done', needs_review_count: 0 }), { key: 'done', label: 'Done' });
    assert.deepEqual(frontend.deriveJobStatus({ status: 'done', needs_review_count: 2 }), { key: 'review', label: 'Needs review' });
    assert.deepEqual(frontend.deriveJobStatus({ status: 'partial', failed_pages: [3] }), { key: 'partial', label: 'Partial · .partial.md' });
    assert.deepEqual(frontend.deriveJobStatus({ status: 'error', resumable: true }), { key: 'failed', label: 'Paused' });
    assert.deepEqual(frontend.deriveJobStatus({ status: 'error', resumable: false }), { key: 'failed', label: 'Failed' });
});

test('plain English error messages never expose tracebacks and suggest next steps', () => {
    const pw = frontend.plainEnglishError('PDF is password-protected.');
    assert.match(pw, /Preview/);
    const rootErr = frontend.plainEnglishError('Choose a regular file inside an allowed folder');
    assert.match(rootErr, /Settings/);
    const paused = frontend.plainEnglishError('Cancelled. Resume to continue.', { resumable: true });
    assert.match(paused, /Resume/);
    const tb = frontend.plainEnglishError('Traceback (most recent call last):\n  File "app.py", line 1');
    assert.doesNotMatch(tb, /Traceback/);
    const unv = frontend.plainEnglishError('unverified', { unverified: true });
    assert.match(unv, /\.partial\.md/);
});

test('keyboard shortcuts: Cmd+O opens file picker, Cmd+V pastes path, Enter converts, Esc closes review', async () => {
    const requests = [];
    const { get } = makeMockEnv(async (url, options) => {
        requests.push([url, options.method || 'GET']);
        if (url === '/api/status') return { ok: true, json: async () => ({ status: 'online', supported_extensions: ['.pdf'] }) };
        if (url === '/api/config') return { ok: true, json: async () => ({ local_base_url: 'http://127.0.0.1:11434/v1', local_model: '', local_acknowledged: false, retention_days: 7, input_roots: [] }) };
        if (url === '/api/about') return { ok: true, json: async () => ({ version: '3.2.0a1', licences: [] }) };
        if (url === '/api/inspect') return { ok: true, json: async () => ({ name: 'case.pdf', supported: true, pages: 4, looks_like: 'digital', est_seconds: 1 }) };
        if (url === '/api/convert') return { ok: true, json: async () => ({ job_id: 'a'.repeat(32), status: 'queued' }) };
        return { ok: true, json: async () => [] };
    });

    const app = frontend.initDoc2MdApp();
    await new Promise(setImmediate);

    // Cmd+O opens file input
    await global.document.dispatch('keydown', { key: 'o', metaKey: true });
    assert.equal(get('file-input').clicked, 1);

    // Paste a path focuses input and triggers inspect
    await global.document.dispatch('paste', {
        clipboardData: { getData: () => '/Volumes/Records/case.pdf' },
    });
    assert.equal(get('local-path').value, '/Volumes/Records/case.pdf');
    assert.equal(requests.some(([u]) => u === '/api/inspect'), true);

    // Enter converts staged item
    await global.document.dispatch('keydown', { key: 'Enter' });
    assert.equal(requests.some(([u]) => u === '/api/convert'), true);

    // Esc closes review modal
    app.state.review.open = true;
    get('review-modal').classList.remove('hidden');
    await global.document.dispatch('keydown', { key: 'Escape' });
    assert.equal(app.state.review.open, false);
    assert.equal(get('review-modal').classList.contains('hidden'), true);
});

test('LRU cache caps page images and revokes evicted Blob URLs for 16 GB Macs', () => {
    const map = new Map();
    const evicted = [];
    for (let p = 1; p <= frontend.IMAGE_CACHE_MAX + 3; p++) {
        frontend.lruSet(map, p, `blob:page-${p}`, frontend.IMAGE_CACHE_MAX, url => evicted.push(url));
    }
    assert.equal(map.size, frontend.IMAGE_CACHE_MAX);
    assert.deepEqual(evicted, ['blob:page-1', 'blob:page-2', 'blob:page-3']);
});

test('renderSafeMarkdown preserves line breaks and handles pipe lines safely', () => {
    makeMockEnv(async () => ({ ok: true, json: async () => ({}) }));
    const root = global.document.createElement('div');
    frontend.renderSafeMarkdown(root, 'Line one\nLine two\nLine three\n\n| Patient ID | 0000\nNext line');
    const paras = root.children.filter(c => c.tagName === 'P');
    assert.equal(paras.length, 2);
    const textOf = node => (node.textContent || '') + (node.children || []).map(textOf).join('');
    assert.equal(textOf(paras[0]), 'Line one\nLine two\nLine three');
    assert.equal(textOf(paras[1]), '| Patient ID | 0000\nNext line');
});

test('review header matches queue status and zoom has a single Fit control', async () => {
    const fs = require('node:fs');
    const html = fs.readFileSync(path.join(__dirname, '../frontend/index.html'), 'utf8');
    assert.ok(html.includes('href="/favicon.svg"'));
    assert.ok(!html.includes('id="zoom-label"'), 'duplicated Fit label should be removed');
    assert.equal((html.match(/>Fit</g) || []).length, 1);

    const jobId = 'b'.repeat(32);
    let rerunCalled = 0;
    const { get } = makeMockEnv(async (url, options) => {
        if (url === '/api/status') return { ok: true, json: async () => ({ status: 'online', supported_extensions: ['.pdf'], features: { rerun_page: true, reveal_in_finder: true, ocr_models: false } }) };
        if (url === '/api/config') return { ok: true, json: async () => ({ local_base_url: 'http://127.0.0.1:11434/v1', local_model: '', local_acknowledged: false, retention_days: 7, input_roots: [] }) };
        if (url === '/api/about') return { ok: true, json: async () => ({ version: '3.2.0a1', licences: [] }) };
        if (url === '/api/jobs') return {
            ok: true,
            json: async () => [{
                job_id: jobId, status: 'done', input_name: 'redacted.pdf', filename: 'redacted.md',
                needs_review_count: 1, screen_findings: { warning_count: 1, summary: { POSSIBLE_FAILED_REDACTION: [1] }, warnings: [{ code: 'POSSIBLE_FAILED_REDACTION', page: 1 }] },
                accounting: '2 pages: ok 1, blank 1, failed 0, skipped 0',
            }],
        };
        if (url === `/api/jobs/${jobId}/pages`) return {
            ok: true,
            json: async () => ({
                job_id: jobId, filename: 'redacted.pdf', status: 'done', total_pages: 2,
                trust_summary: { lost_chars: 12, first_bates: 'LMDS-000123', last_bates: 'LMDS-000123',
                    pages_with_bates: 1, bates_total_pages: 2, bates_range_incomplete: true },
                has_source_preview: true, accounting: '2 pages: ok 1, blank 1, failed 0, skipped 0',
                screen_findings: { warning_count: 1, summary: { POSSIBLE_FAILED_REDACTION: [1] }, warnings: [{ code: 'POSSIBLE_FAILED_REDACTION', page: 1 }] },
                page_details: [{ number: 1, status: 'ok', needs_review: true, reasons: ['Possible failed redaction'], reason_codes: ['ocr_numeric_cells'] },
                    { number: 2, status: 'blank' }],
            }),
        };
        if (url.startsWith(`/api/jobs/${jobId}/pages?page=1`)) return {
            ok: true,
            json: async () => ({ markdown: '[[PAGE_START: 1]]\n\nSynthetic text', detail: { number: 1, status: 'ok', needs_review: true, bates: ['LMDS-000123'] } }),
        };
        if (url.startsWith(`/api/jobs/${jobId}/page/1/image`)) return { ok: true, blob: async () => ({}) };
        if (url === `/api/jobs/${jobId}/page/1/rerun`) {
            rerunCalled++;
            const body = JSON.parse(options.body || '{}');
            assert.equal(body.force_ocr, undefined, 'default rerun should defer to job original mode');
            return {
                ok: true,
                json: async () => ({
                    force_ocr: false,
                    job: {
                        job_id: jobId, status: 'partial', input_name: 'redacted.pdf', filename: 'redacted.md',
                        failed_pages: [1], needs_review_count: 1,
                        accounting: '2 pages: ok 0, blank 1, failed 1, skipped 0 (failed: 1)',
                        page_details: [{ number: 1, status: 'failed', needs_review: true }, { number: 2, status: 'blank' }],
                    },
                }),
            };
        }
        return { ok: true, json: async () => [] };
    });

    const app = frontend.initDoc2MdApp();
    await new Promise(setImmediate);
    await new Promise(setImmediate);

    // Open review via clicking Inspect/Review button in history or calling click on generated card
    const cards = get('history-list').children;
    assert.ok(cards.length === 1);
    const findBtn = (node, label) => {
        if (node.tagName === 'BUTTON' && node.textContent && node.textContent.startsWith(label)) return node;
        for (const c of node.children || []) {
            const found = findBtn(c, label);
            if (found) return found;
        }
        return null;
    };
    const reviewBtn = findBtn(cards[0], 'Review');
    await reviewBtn.click();
    await new Promise(setImmediate);
    await new Promise(setImmediate);

    // Header pill must say "Needs review" (matching queue), NOT "Done"
    assert.equal(get('review-status-pill').textContent, 'Needs review');

    assert.match(get('review-accounting').textContent, /12 missing characters/);
    assert.match(get('review-accounting').textContent, /Bates LMDS-000123/);
    assert.match(get('review-accounting').textContent, /\(incomplete\), detected on 1 of 2 pages/);
    assert.deepEqual(get('review-page-badges').children.map(el => el.textContent), ['LMDS-000123']);
    assert.match(get('review-ocr-banner').textContent, /unreliable on 1 page\./);
    assert.ok(!get('review-ocr-banner').classList.contains('hidden'));

    // Re-running a page refreshes the header pill to Partial when status becomes partial
    get('rerun-mode').value = 'auto';
    await get('btn-rerun-page').click();
    await new Promise(setImmediate);
    await new Promise(setImmediate);
    assert.equal(rerunCalled, 1);
    assert.equal(get('review-status-pill').textContent, 'Partial · .partial.md');
    assert.match(get('review-accounting').textContent, /failed 1/);
    assert.ok(get('review-ocr-banner').classList.contains('hidden'));
});

test('review shows separate ranges and counts for combined productions', async () => {
    const job = { job_id: 'd'.repeat(32), status: 'done', input_name: 'records.pdf', filename: 'records.md' };
    const { get } = makeMockEnv(async url => {
        if (url === '/api/status') return { ok: true, json: async () => ({ supported_extensions: ['.pdf'] }) };
        if (url === '/api/jobs') return { ok: true, json: async () => [job] };
        if (url.endsWith('/pages')) return { ok: true, json: async () => ({
            ...job, total_pages: 5, page_details: [],
            warnings: ['Bates references in table columns were excluded from stamp detection.'],
            trust_summary: {
                first_bates: 'DEF_000101', last_bates: 'PLTF000002', pages_with_bates: 5, bates_total_pages: 5,
                bates_ranges: [
                    { first_bates: 'DEF_000101', last_bates: 'DEF_000103', pages_with_bates: 3 },
                    { first_bates: 'PLTF000001', last_bates: 'PLTF000002', pages_with_bates: 2 },
                ],
            },
        }) };
        return { ok: true, json: async () => ({}) };
    });
    frontend.initDoc2MdApp();
    await new Promise(setImmediate);
    const findReview = node => node.tagName === 'BUTTON' && node.textContent?.startsWith('Review')
        ? node : (node.children || []).map(findReview).find(Boolean);
    await findReview(get('history-list')).click();
    await new Promise(setImmediate);
    assert.equal(get('review-conversion-warnings').textContent,
        'Bates references in table columns were excluded from stamp detection.');
    assert.ok(!get('review-conversion-warnings').classList.contains('hidden'));
    assert.match(get('review-accounting').textContent,
        /DEF_000101 – DEF_000103 \(3 pages\), PLTF000001 – PLTF000002 \(2 pages\), detected on 5 of 5 pages/);
});

test('forced click on hidden Re-run sends no request when the feature is off', async () => {
    const jobId = 'c'.repeat(32);
    let rerunCalled = 0;
    const { get } = makeMockEnv(async (url) => {
        if (url === '/api/status') return { ok: true, json: async () => ({ status: 'online', supported_extensions: ['.pdf'], features: { rerun_page: false, reveal_in_finder: true, ocr_models: false } }) };
        if (url === '/api/config') return { ok: true, json: async () => ({ local_base_url: 'http://127.0.0.1:11434/v1', local_model: '', local_acknowledged: false, retention_days: 7, input_roots: [] }) };
        if (url === '/api/about') return { ok: true, json: async () => ({ version: '3.2.0a1', licences: [] }) };
        if (url === '/api/jobs') return { ok: true, json: async () => [{ job_id: jobId, status: 'done', input_name: 'a.pdf', filename: 'a.md', needs_review_count: 0, accounting: '1 pages: ok 1, blank 0, failed 0, skipped 0' }] };
        if (url === `/api/jobs/${jobId}/pages`) return { ok: true, json: async () => ({ job_id: jobId, filename: 'a.pdf', status: 'done', total_pages: 1, has_source_preview: true, accounting: '1 pages: ok 1', page_details: [{ number: 1, status: 'ok' }] }) };
        if (url.startsWith(`/api/jobs/${jobId}/pages?page=1`)) return { ok: true, json: async () => ({ markdown: '[[PAGE_START: 1]]\n\nSynthetic text', detail: { number: 1, status: 'ok' } }) };
        if (url.startsWith(`/api/jobs/${jobId}/page/1/image`)) return { ok: true, blob: async () => ({}) };
        if (url.includes('/rerun')) { rerunCalled++; return { ok: false, json: async () => ({}) }; }
        return { ok: true, json: async () => [] };
    });
    frontend.initDoc2MdApp();
    await new Promise(setImmediate);
    await new Promise(setImmediate);
    const findBtn = (node, label) => {
        if (node.tagName === 'BUTTON' && node.textContent && node.textContent.startsWith(label)) return node;
        for (const c of node.children || []) { const f = findBtn(c, label); if (f) return f; }
        return null;
    };
    await findBtn(get('history-list').children[0], 'Review').click();
    await new Promise(setImmediate);
    await new Promise(setImmediate);
    assert.ok(get('btn-rerun-page').classList.contains('hidden'));
    await get('btn-rerun-page').click();
    await new Promise(setImmediate);
    assert.equal(rerunCalled, 0);
});

test('upload preflight switches estimates without uploading a second time', async () => {
    let requests = 0;
    const { get } = makeMockEnv(async url => {
        if (url === '/api/status') return { ok: true, json: async () => ({ supported_extensions: ['.pdf'] }) };
        if (url === '/api/inspect') {
            requests++;
            return { ok: true, json: async () => ({
                pages: 300, name: 'scan.pdf', workers: 2, est_seconds: 134,
                low_memory_estimate: { workers: 1, est_seconds: 197 },
            }) };
        }
        return { ok: true, json: async () => [] };
    });
    frontend.initDoc2MdApp();
    await new Promise(setImmediate);
    get('file-input').files = [{ name: 'scan.pdf' }];
    await get('file-input').trigger('change');
    await new Promise(setImmediate);
    const meta = get('preflight-meta');
    assert.match(meta.textContent, /2 workers/);
    await get('btn-apply-low-mem').trigger('click');
    assert.match(meta.textContent, /1 worker/);
    assert.ok(meta.textContent.includes(frontend.formatDuration(197)));
    get('opt-low-memory').checked = false;
    await get('opt-low-memory').trigger('change');
    assert.ok(meta.textContent.includes(frontend.formatDuration(134)));
    assert.equal(requests, 1);
});

test('unavailable re-run hides button, sets tooltip reason, and ignores clicks', async () => {
    const cases = [
        {
            name: 'older job without page map',
            metaReason: 'This job has no page map (older conversion). Convert the file again to re-run pages.',
            pageStatus: 'ok',
            pageAvailable: false,
            pageReason: 'This job has no page map (older conversion). Convert the file again to re-run pages.',
        },
        {
            name: 'split-volume job',
            metaReason: 'Single-page re-run is not available for split-volume jobs. Convert the file again to update a page.',
            pageStatus: 'ok',
            pageAvailable: false,
            pageReason: 'Single-page re-run is not available for split-volume jobs. Convert the file again to update a page.',
        },
        {
            name: 'DOCX output format',
            metaReason: 'Single-page re-run is only available for Markdown output, not DOCX.',
            pageStatus: 'ok',
            pageAvailable: false,
            pageReason: 'Single-page re-run is only available for Markdown output, not DOCX.',
        },
        {
            name: 'skipped page in range job',
            metaAvailable: true,
            metaReason: null,
            pageStatus: 'skipped',
            pageAvailable: false,
            pageReason: 'Page 1 was skipped (outside the converted page range).',
        },
        {
            name: 'record changed outside doc2md',
            metaReason: "This job's record was changed outside Doc-2-Markdown. Convert the file again.",
            pageStatus: 'ok',
            pageAvailable: false,
            pageReason: "This job's record was changed outside Doc-2-Markdown. Convert the file again.",
        },
    ];

    for (const tc of cases) {
        const jobId = 'd'.repeat(32);
        let rerunCalled = 0;
        const { get } = makeMockEnv(async (url) => {
            if (url === '/api/status') return { ok: true, json: async () => ({ status: 'online', supported_extensions: ['.pdf'], features: { rerun_page: true, reveal_in_finder: true, ocr_models: false } }) };
            if (url === '/api/config') return { ok: true, json: async () => ({ local_base_url: 'http://127.0.0.1:11434/v1', local_model: '', local_acknowledged: false, retention_days: 7, input_roots: [] }) };
            if (url === '/api/about') return { ok: true, json: async () => ({ version: '3.2.0a2', licences: [] }) };
            if (url === '/api/jobs') return { ok: true, json: async () => [{ job_id: jobId, status: 'done', input_name: 'a.pdf', filename: 'a.md', needs_review_count: 0, accounting: '1 pages: ok 1, blank 0, failed 0, skipped 0' }] };
            if (url === `/api/jobs/${jobId}/pages`) return {
                ok: true,
                json: async () => ({
                    job_id: jobId, filename: 'a.pdf', status: 'done', total_pages: 1,
                    has_source_preview: true,
                    rerun_available: Boolean(tc.metaAvailable),
                    rerun_unavailable_reason: tc.metaReason,
                    accounting: '1 pages',
                    page_details: [{ number: 1, status: tc.pageStatus }],
                }),
            };
            if (url.startsWith(`/api/jobs/${jobId}/pages?page=1`)) return {
                ok: true,
                json: async () => ({
                    markdown: tc.pageStatus === 'skipped' ? '' : '[[PAGE_START: 1]]\n\nSynthetic text',
                    skipped: tc.pageStatus === 'skipped',
                    detail: { number: 1, status: tc.pageStatus },
                    rerun_available: tc.pageAvailable,
                    rerun_unavailable_reason: tc.pageReason,
                }),
            };
            if (url.startsWith(`/api/jobs/${jobId}/page/1/image`)) return { ok: true, blob: async () => ({}) };
            if (url.includes('/rerun')) { rerunCalled++; return { ok: false, json: async () => ({}) }; }
            return { ok: true, json: async () => [] };
        });

        frontend.initDoc2MdApp();
        await new Promise(setImmediate);
        await new Promise(setImmediate);

        const findBtn = (node, label) => {
            if (node.tagName === 'BUTTON' && node.textContent && node.textContent.startsWith(label)) return node;
            for (const c of node.children || []) { const f = findBtn(c, label); if (f) return f; }
            return null;
        };
        await findBtn(get('history-list').children[0], 'Review').click();
        await new Promise(setImmediate);
        await new Promise(setImmediate);
        await new Promise(setImmediate);

        assert.ok(get('btn-rerun-page').classList.contains('hidden'), `${tc.name}: button should be hidden`);
        assert.ok(get('rerun-mode').classList.contains('hidden'), `${tc.name}: mode select should be hidden`);
        assert.equal(get('btn-rerun-page').getAttribute('title'), tc.pageReason, `${tc.name}: button title`);
        assert.ok(!get('rerun-unavailable').classList.contains('hidden'), `${tc.name}: unavailable hint visible`);
        assert.equal(get('rerun-unavailable').getAttribute('title'), tc.pageReason, `${tc.name}: tooltip reason`);

        await get('btn-rerun-page').click();
        await new Promise(setImmediate);
        assert.equal(rerunCalled, 0, `${tc.name}: forced click must not call rerun`);
    }
});

test('review filter is rebuilt after a page repair (shifts to newly flagged page)', async () => {
    const jobId = 'e'.repeat(32);
    const rows = [
        { number: 1, status: 'failed', needs_review: true },
        { number: 2, status: 'ok', needs_review: false },
        { number: 3, status: 'ok', needs_review: false },
        { number: 4, status: 'ok', needs_review: false },
    ];
    const repaired = rows.map(row => ({ ...row, status: 'ok', needs_review: row.number === 2 }));
    const job = {
        job_id: jobId, status: 'done', needs_review_count: 1, filename: 'test.md',
        page_details: repaired, failed_pages: [],
    };
    const loadedPages = [];
    const { get } = makeMockEnv(async url => {
        const ok = obj => ({ ok: true, json: async () => obj });
        if (url === '/api/status') return ok({ status: 'online', features: { rerun_page: true } });
        if (url === '/api/jobs') return ok([]);
        if (url.endsWith('/page/1/rerun')) return ok({ job });
        if (url.includes('/pages?page=')) {
            const m = url.match(/page=(\d+)/);
            if (m) loadedPages.push(Number(m[1]));
            return ok({ markdown: 'page', detail: repaired[0], rerun_available: true });
        }
        return ok({});
    });
    const { state } = frontend.initDoc2MdApp();
    await new Promise(setImmediate);
    Object.assign(state.review, {
        jobId, open: true, meta: { total_pages: 4, page_details: rows, rerun_available: true },
    });
    await get('review-filter-needs').click();
    await new Promise(setImmediate);
    assert.deepEqual(state.review.pageList, [1]);
    await get('btn-rerun-page').click();
    assert.deepEqual(state.review.meta.page_details, repaired);
    assert.deepEqual(state.review.pageList, [2]);
    assert.equal(state.review.filter, 'needs');
    assert.equal(state.review.pageNum, 2);
    assert.equal(loadedPages.at(-1), 2);
});

test('review filter after re-run retains qualifying page, wraps to earlier flagged page, or returns to All pages', async () => {
    const jobId = 'f'.repeat(32);

    // Case 1: current page still qualifies while a new page is also flagged -> stays on current page with updated list.
    {
        const rows = [
            { number: 1, status: 'failed', needs_review: true },
            { number: 2, status: 'ok', needs_review: false },
            { number: 3, status: 'ok', needs_review: false },
        ];
        const repaired = [
            { number: 1, status: 'ok', needs_review: true },
            { number: 2, status: 'ok', needs_review: true },
            { number: 3, status: 'ok', needs_review: false },
        ];
        const { get } = makeMockEnv(async url => {
            const ok = obj => ({ ok: true, json: async () => obj });
            if (url === '/api/status') return ok({ status: 'online', features: { rerun_page: true } });
            if (url === '/api/jobs') return ok([]);
            if (url.endsWith('/page/1/rerun')) return ok({ job: { job_id: jobId, status: 'done', needs_review_count: 2, page_details: repaired, failed_pages: [] } });
            if (url.includes('/pages?page=')) return ok({ markdown: 'page', detail: repaired[0], rerun_available: true });
            return ok({});
        });
        const { state } = frontend.initDoc2MdApp();
        await new Promise(setImmediate);
        Object.assign(state.review, { jobId, open: true, meta: { total_pages: 3, page_details: rows, rerun_available: true } });
        await get('review-filter-needs').click();
        await new Promise(setImmediate);
        await get('btn-rerun-page').click();
        assert.deepEqual(state.review.pageList, [1, 2]);
        assert.equal(state.review.pageNum, 1);
        assert.equal(state.review.filter, 'needs');
    }

    // Case 2: current page 3 clears and only earlier page 1 remains flagged -> wraps to page 1.
    {
        const rows = [
            { number: 1, status: 'ok', needs_review: true },
            { number: 2, status: 'ok', needs_review: false },
            { number: 3, status: 'failed', needs_review: true },
        ];
        const repaired = [
            { number: 1, status: 'ok', needs_review: true },
            { number: 2, status: 'ok', needs_review: false },
            { number: 3, status: 'ok', needs_review: false },
        ];
        const { get } = makeMockEnv(async url => {
            const ok = obj => ({ ok: true, json: async () => obj });
            if (url === '/api/status') return ok({ status: 'online', features: { rerun_page: true } });
            if (url === '/api/jobs') return ok([]);
            if (url.endsWith('/page/3/rerun')) return ok({ job: { job_id: jobId, status: 'done', needs_review_count: 1, page_details: repaired, failed_pages: [] } });
            if (url.includes('/pages?page=')) return ok({ markdown: 'page', detail: repaired[0], rerun_available: true });
            return ok({});
        });
        const { state } = frontend.initDoc2MdApp();
        await new Promise(setImmediate);
        Object.assign(state.review, { jobId, open: true, meta: { total_pages: 3, page_details: rows, rerun_available: true } });
        await get('review-filter-needs').click();
        await new Promise(setImmediate);
        await get('btn-page-next').click();
        await new Promise(setImmediate);
        assert.equal(state.review.pageNum, 3);
        await get('btn-rerun-page').click();
        assert.deepEqual(state.review.pageList, [1]);
        assert.equal(state.review.pageNum, 1);
        assert.equal(state.review.filter, 'needs');
    }

    // Case 3: last flagged page clears (0 remain) -> returns to All pages while staying on repaired page.
    {
        const rows = [
            { number: 1, status: 'ok', needs_review: false },
            { number: 2, status: 'failed', needs_review: true },
            { number: 3, status: 'ok', needs_review: false },
        ];
        const repaired = rows.map(r => ({ ...r, status: 'ok', needs_review: false }));
        const { get } = makeMockEnv(async url => {
            const ok = obj => ({ ok: true, json: async () => obj });
            if (url === '/api/status') return ok({ status: 'online', features: { rerun_page: true } });
            if (url === '/api/jobs') return ok([]);
            if (url.endsWith('/page/2/rerun')) return ok({ job: { job_id: jobId, status: 'done', needs_review_count: 0, page_details: repaired, failed_pages: [] } });
            if (url.includes('/pages?page=')) return ok({ markdown: 'page', detail: repaired[1], rerun_available: true });
            return ok({});
        });
        const { state } = frontend.initDoc2MdApp();
        await new Promise(setImmediate);
        Object.assign(state.review, { jobId, open: true, meta: { total_pages: 3, page_details: rows, rerun_available: true } });
        await get('review-filter-needs').click();
        await new Promise(setImmediate);
        assert.deepEqual(state.review.pageList, [2]);
        await get('btn-rerun-page').click();
        assert.equal(state.review.filter, 'all');
        assert.deepEqual(state.review.pageList, [1, 2, 3]);
        assert.equal(state.review.pageNum, 2);
        assert.ok(get('review-filter-all').classList.contains('active'));
        assert.ok(!get('review-filter-needs').classList.contains('active'));
    }
});

test('failed re-run (500 recovery pending or 409) refreshes job, clears cache, and never leaves Done/enabled re-run', async () => {
    // Case 1: 500 with recovery_pending -> refreshes status, switches pill to Recovery pending,
    // clears cached markdown, hides/disables re-run, and shows restart instruction.
    {
        const jobId = '1'.repeat(32);
        const recoveryMsg = 'Could not replace output file; recovery is pending and will retry on restart.';
        let statusFetches = 0;
        const { get } = makeMockEnv(async (url) => {
            const ok = obj => ({ ok: true, status: 200, json: async () => obj });
            if (url === '/api/status') return ok({ status: 'online', features: { rerun_page: true, reveal_in_finder: true } });
            if (url === '/api/config') return ok({ local_base_url: 'http://127.0.0.1:11434/v1', local_model: '', local_acknowledged: false, retention_days: 7, input_roots: [] });
            if (url === '/api/about') return ok({ version: '3.2.0a2', licences: [] });
            if (url === '/api/jobs') return ok([{
                job_id: jobId, status: 'done', input_name: 'case.pdf', filename: 'case.md',
                needs_review_count: 0, accounting: '2 pages: ok 2',
            }]);
            if (url === `/api/jobs/${jobId}/pages`) return ok({
                job_id: jobId, filename: 'case.pdf', status: 'done', total_pages: 2,
                has_source_preview: true, rerun_available: true, accounting: '2 pages: ok 2',
                page_details: [
                    { number: 1, status: 'ok', needs_review: false },
                    { number: 2, status: 'ok', needs_review: false },
                ],
            });
            if (url.startsWith(`/api/jobs/${jobId}/pages?page=`)) return ok({
                markdown: '[[PAGE_START: 1]]\n\nCached page 1 text.',
                detail: { number: 1, status: 'ok', needs_review: false },
                rerun_available: true,
            });
            if (url.startsWith(`/api/jobs/${jobId}/page/1/image`)) return { ok: true, status: 200, blob: async () => ({}) };
            if (url === `/api/jobs/${jobId}/page/1/rerun`) {
                return {
                    ok: false,
                    status: 500,
                    json: async () => ({ error: recoveryMsg, recovery_pending: true }),
                };
            }
            if (url === `/api/convert/status/${jobId}`) {
                statusFetches++;
                return ok({
                    job_id: jobId, status: 'error', recovery_pending: true,
                    input_name: 'case.pdf', filename: 'case.md', error: recoveryMsg,
                });
            }
            return ok({});
        });

        const { state } = frontend.initDoc2MdApp();
        await new Promise(setImmediate);
        await new Promise(setImmediate);
        const findBtn = (node, label) => {
            if (node.tagName === 'BUTTON' && node.textContent && node.textContent.startsWith(label)) return node;
            for (const c of node.children || []) { const f = findBtn(c, label); if (f) return f; }
            return null;
        };
        await findBtn(get('history-list').children[0], 'Review').click();
        await new Promise(setImmediate);
        await new Promise(setImmediate);
        assert.equal(get('review-status-pill').textContent, 'Done');
        assert.ok(!get('btn-rerun-page').classList.contains('hidden'));
        assert.ok(state.review.mdCache.size > 0);

        await get('btn-rerun-page').click();
        await new Promise(setImmediate);
        await new Promise(setImmediate);

        assert.equal(statusFetches, 1);
        assert.equal(state.review.mdCache.size, 0);
        assert.equal(state.jobs.get(jobId).status, 'error');
        assert.equal(state.jobs.get(jobId).recovery_pending, true);
        assert.equal(get('review-status-pill').textContent, 'Recovery pending');
        assert.ok(get('btn-rerun-page').classList.contains('hidden'));
        assert.match(get('review-md-raw').textContent, /restart/i);
        assert.match(get('review-accounting').textContent, /restart/i);
    }

    // Case 2: 409 conflict (e.g. record damaged externally) -> refreshes job & pages meta and disables re-run.
    {
        const jobId = '2'.repeat(32);
        const reason = "This job's record was changed outside Doc-2-Markdown. Convert the file again.";
        let pagesCalls = 0;
        const { get } = makeMockEnv(async (url) => {
            const ok = obj => ({ ok: true, status: 200, json: async () => obj });
            if (url === '/api/status') return ok({ status: 'online', features: { rerun_page: true } });
            if (url === '/api/config') return ok({ local_base_url: 'http://127.0.0.1:11434/v1', local_model: '', local_acknowledged: false, retention_days: 7, input_roots: [] });
            if (url === '/api/about') return ok({ version: '3.2.0a2', licences: [] });
            if (url === '/api/jobs') return ok([{
                job_id: jobId, status: 'done', input_name: 'case.pdf', filename: 'case.md', needs_review_count: 0,
            }]);
            if (url === `/api/jobs/${jobId}/pages`) {
                pagesCalls++;
                return ok({
                    job_id: jobId, filename: 'case.pdf', status: 'done', total_pages: 1,
                    has_source_preview: true,
                    rerun_available: pagesCalls === 1,
                    rerun_unavailable_reason: pagesCalls === 1 ? null : reason,
                    page_details: [{ number: 1, status: 'ok', needs_review: false }],
                });
            }
            if (url.startsWith(`/api/jobs/${jobId}/pages?page=`)) return ok({
                markdown: 'Cached page 1', detail: { number: 1, status: 'ok' }, rerun_available: true,
            });
            if (url.startsWith(`/api/jobs/${jobId}/page/1/image`)) return { ok: true, status: 200, blob: async () => ({}) };
            if (url === `/api/jobs/${jobId}/page/1/rerun`) {
                return { ok: false, status: 409, json: async () => ({ error: reason }) };
            }
            if (url === `/api/convert/status/${jobId}`) {
                return ok({ job_id: jobId, status: 'done', input_name: 'case.pdf', filename: 'case.md' });
            }
            return ok({});
        });

        const { state } = frontend.initDoc2MdApp();
        await new Promise(setImmediate);
        await new Promise(setImmediate);
        const findBtn = (node, label) => {
            if (node.tagName === 'BUTTON' && node.textContent && node.textContent.startsWith(label)) return node;
            for (const c of node.children || []) { const f = findBtn(c, label); if (f) return f; }
            return null;
        };
        await findBtn(get('history-list').children[0], 'Review').click();
        await new Promise(setImmediate);
        await new Promise(setImmediate);
        assert.ok(!get('btn-rerun-page').classList.contains('hidden'));

        await get('btn-rerun-page').click();
        await new Promise(setImmediate);
        await new Promise(setImmediate);

        assert.equal(state.review.mdCache.size, 0);
        assert.ok(get('btn-rerun-page').classList.contains('hidden'));
        assert.equal(get('rerun-unavailable').getAttribute('title'), reason);
    }
});

test('read-only mismatched job card offers Review and Download (.partial.md), never Done', async () => {
    const jobId = '3'.repeat(32);
    assert.deepEqual(
        frontend.deriveJobStatus({ status: 'error', record_invalid: true, verified_output_available: true }),
        { key: 'failed', label: 'Read-only · Verify' },
    );
    assert.deepEqual(
        frontend.deriveJobStatus({ status: 'error', recovery_pending: true }),
        { key: 'failed', label: 'Recovery pending' },
    );
    const { get } = makeMockEnv(async (url) => {
        const ok = obj => ({ ok: true, status: 200, json: async () => obj });
        if (url === '/api/status') return ok({ status: 'online', features: { rerun_page: true } });
        if (url === '/api/config') return ok({ local_base_url: 'http://127.0.0.1:11434/v1', local_model: '', local_acknowledged: false, retention_days: 7, input_roots: [] });
        if (url === '/api/about') return ok({ version: '3.2.0a2', licences: [] });
        if (url === '/api/jobs') return ok([{
            job_id: jobId, status: 'error', record_invalid: true, read_only: true,
            verified_output_available: true, input_name: 'damaged.pdf', filename: 'damaged.md',
            error: "This job's record could not be verified, so re-run is disabled.",
        }]);
        return ok({});
    });
    frontend.initDoc2MdApp();
    await new Promise(setImmediate);
    await new Promise(setImmediate);
    const card = get('history-list').children[0];
    const buttons = [];
    const walk = node => {
        if (node.tagName === 'BUTTON') buttons.push(node.textContent);
        for (const c of node.children || []) walk(c);
    };
    walk(card);
    assert.ok(buttons.includes('Review'));
    assert.ok(buttons.includes('Download (.partial.md)'));
    assert.ok(buttons.includes('Delete'));
});

test('delayed preview across job switch never shows another job text or pollutes cache', async () => {
    const alphaId = 'a'.repeat(32);
    const betaId = 'b'.repeat(32);
    let releaseAlphaPage1;
    const alphaPage1Promise = new Promise(resolve => { releaseAlphaPage1 = resolve; });
    let releaseAlphaImg;
    const alphaImgPromise = new Promise(resolve => { releaseAlphaImg = resolve; });
    const createdUrls = [];

    const { get } = makeMockEnv(async (url) => {
        const ok = obj => ({ ok: true, status: 200, json: async () => obj });
        if (url === '/api/status') return ok({ status: 'online', features: { rerun_page: true } });
        if (url === '/api/config') return ok({ local_base_url: 'http://127.0.0.1:11434/v1', local_model: '', local_acknowledged: false, retention_days: 7, input_roots: [] });
        if (url === '/api/about') return ok({ version: '3.2.0a2', licences: [] });
        if (url === '/api/jobs') return ok([
            { job_id: alphaId, status: 'done', input_name: 'Alpha.md', filename: 'Alpha.md', needs_review_count: 0 },
            { job_id: betaId, status: 'done', input_name: 'Beta.md', filename: 'Beta.md', needs_review_count: 0 },
        ]);
        if (url === `/api/jobs/${alphaId}/pages`) return ok({
            job_id: alphaId, filename: 'Alpha.md', status: 'done', total_pages: 2,
            has_source_preview: true, rerun_available: true,
            page_details: [{ number: 1, status: 'ok' }, { number: 2, status: 'ok' }],
        });
        if (url.startsWith(`/api/jobs/${alphaId}/pages?page=1`)) {
            return alphaPage1Promise;
        }
        if (url.startsWith(`/api/jobs/${alphaId}/page/1/image`)) {
            return alphaImgPromise;
        }
        if (url === `/api/jobs/${betaId}/pages`) return ok({
            job_id: betaId, filename: 'Beta.md', status: 'done', total_pages: 2,
            has_source_preview: true, rerun_available: true,
            page_details: [{ number: 1, status: 'ok' }, { number: 2, status: 'ok' }],
        });
        if (url.startsWith(`/api/jobs/${betaId}/pages?page=1`)) {
            return ok({ markdown: 'BETA ONE', detail: { number: 1, status: 'ok' }, rerun_available: true });
        }
        if (url.startsWith(`/api/jobs/${betaId}/pages?page=2`)) {
            return ok({ markdown: 'BETA TWO', detail: { number: 2, status: 'ok' }, rerun_available: true });
        }
        if (url.startsWith(`/api/jobs/${betaId}/page/`)) {
            return { ok: true, status: 200, blob: async () => ({ job: 'beta' }) };
        }
        return ok({});
    });
    global.URL.createObjectURL = blob => {
        const u = `blob:${blob && blob.job ? blob.job : 'other'}-${createdUrls.length}`;
        createdUrls.push(u);
        return u;
    };

    const { state } = frontend.initDoc2MdApp();
    await new Promise(setImmediate);
    await new Promise(setImmediate);

    const findBtn = (node, label) => {
        if (node.tagName === 'BUTTON' && node.textContent && node.textContent.startsWith(label)) return node;
        for (const c of node.children || []) { const f = findBtn(c, label); if (f) return f; }
        return null;
    };
    const cards = get('history-list').children;
    assert.equal(cards.length, 2);

    // Open Alpha (page 1 stays in flight).
    await findBtn(cards[0], 'Review').click();
    await new Promise(setImmediate);
    assert.equal(state.review.jobId, alphaId);

    // Close Alpha and open Beta.
    await get('btn-review-close').click();
    await findBtn(cards[1], 'Review').click();
    await new Promise(setImmediate);
    await new Promise(setImmediate);
    assert.equal(get('review-title').textContent, 'Beta.md');
    assert.equal(get('review-md-raw').textContent, 'BETA ONE');
    const betaImgSrc = get('review-page-img').src;

    // Release Alpha's delayed page 1 & image responses.
    releaseAlphaPage1({
        ok: true, status: 200,
        json: async () => ({ markdown: 'ALPHA ONE', detail: { number: 1, status: 'ok' }, rerun_available: true }),
    });
    releaseAlphaImg({ ok: true, status: 200, blob: async () => ({ job: 'alpha' }) });
    await new Promise(setImmediate);
    await new Promise(setImmediate);

    // Beta must remain displayed and Alpha must not pollute mdCache or imageCache.
    assert.equal(get('review-title').textContent, 'Beta.md');
    assert.equal(get('review-md-raw').textContent, 'BETA ONE');
    assert.equal(get('review-page-img').src, betaImgSrc);
    for (const key of state.review.mdCache.keys()) {
        assert.ok(key.startsWith(`${betaId}:`), `unexpected cache key: ${key}`);
    }

    // Navigate forward to page 2 and back to page 1: must still show BETA ONE, never ALPHA ONE.
    await get('btn-page-next').click();
    await new Promise(setImmediate);
    assert.equal(get('review-md-raw').textContent, 'BETA TWO');
    await get('btn-page-prev').click();
    await new Promise(setImmediate);
    assert.equal(get('review-title').textContent, 'Beta.md');
    assert.equal(get('review-md-raw').textContent, 'BETA ONE');
});

test('delayed pre-rerun page response never overwrites repaired text or re-caches stale content', async () => {
    const jobId = '4'.repeat(32);
    let releaseStalePage1;
    const stalePage1Promise = new Promise(resolve => { releaseStalePage1 = resolve; });
    let page1Fetches = 0;

    const { get } = makeMockEnv(async (url) => {
        const ok = obj => ({ ok: true, status: 200, json: async () => obj });
        if (url === '/api/status') return ok({ status: 'online', features: { rerun_page: true } });
        if (url === '/api/config') return ok({ local_base_url: 'http://127.0.0.1:11434/v1', local_model: '', local_acknowledged: false, retention_days: 7, input_roots: [] });
        if (url === '/api/about') return ok({ version: '3.2.0a2', licences: [] });
        if (url === '/api/jobs') return ok([{
            job_id: jobId, status: 'done', input_name: 'case.pdf', filename: 'case.md', needs_review_count: 0,
        }]);
        if (url === `/api/jobs/${jobId}/pages`) return ok({
            job_id: jobId, filename: 'case.pdf', status: 'done', total_pages: 2,
            has_source_preview: true, rerun_available: true,
            page_details: [{ number: 1, status: 'ok' }, { number: 2, status: 'ok' }],
        });
        if (url.startsWith(`/api/jobs/${jobId}/pages?page=1`)) {
            page1Fetches++;
            if (page1Fetches === 1) return stalePage1Promise;
            return ok({ markdown: 'REPAIRED PAGE ONE', detail: { number: 1, status: 'ok' }, rerun_available: true });
        }
        if (url.startsWith(`/api/jobs/${jobId}/pages?page=2`)) {
            return ok({ markdown: 'PAGE TWO', detail: { number: 2, status: 'ok' }, rerun_available: true });
        }
        if (url.startsWith(`/api/jobs/${jobId}/page/1/rerun`)) {
            return ok({
                force_ocr: true,
                job: {
                    job_id: jobId, status: 'done', input_name: 'case.pdf', filename: 'case.md',
                    failed_pages: [], needs_review_count: 0,
                    page_details: [{ number: 1, status: 'ok' }, { number: 2, status: 'ok' }],
                },
            });
        }
        if (url.includes('/image')) return { ok: true, status: 200, blob: async () => ({}) };
        return ok({});
    });

    const { state } = frontend.initDoc2MdApp();
    await new Promise(setImmediate);
    await new Promise(setImmediate);

    const findBtn = (node, label) => {
        if (node.tagName === 'BUTTON' && node.textContent && node.textContent.startsWith(label)) return node;
        for (const c of node.children || []) { const f = findBtn(c, label); if (f) return f; }
        return null;
    };
    // Open job: first page 1 load is delayed.
    await findBtn(get('history-list').children[0], 'Review').click();
    await new Promise(setImmediate);
    assert.equal(page1Fetches, 1);

    // Trigger re-run while initial page 1 load is still pending.
    await get('btn-rerun-page').click();
    await new Promise(setImmediate);
    await new Promise(setImmediate);
    assert.equal(get('review-md-raw').textContent, 'REPAIRED PAGE ONE');

    // Release delayed pre-rerun page 1 response: must be ignored and never cached.
    releaseStalePage1({
        ok: true, status: 200,
        json: async () => ({ markdown: 'OLD PAGE ONE', detail: { number: 1, status: 'ok' }, rerun_available: true }),
    });
    await new Promise(setImmediate);
    await new Promise(setImmediate);
    assert.equal(get('review-md-raw').textContent, 'REPAIRED PAGE ONE');

    // Navigate away and back: repaired text must remain cached and displayed.
    await get('btn-page-next').click();
    await new Promise(setImmediate);
    await get('btn-page-prev').click();
    await new Promise(setImmediate);
    assert.equal(get('review-md-raw').textContent, 'REPAIRED PAGE ONE');
    for (const val of state.review.mdCache.values()) {
        assert.notEqual(val.markdown, 'OLD PAGE ONE');
    }
});

test('delayed page response never overwrites recovery instruction after failed re-run', async () => {
    const jobId = '5'.repeat(32);
    const recoveryMsg = 'Could not replace output file; recovery is pending and will retry on restart.';
    let releaseStalePage1;
    const stalePage1Promise = new Promise(resolve => { releaseStalePage1 = resolve; });

    const { get } = makeMockEnv(async (url) => {
        const ok = obj => ({ ok: true, status: 200, json: async () => obj });
        if (url === '/api/status') return ok({ status: 'online', features: { rerun_page: true } });
        if (url === '/api/config') return ok({ local_base_url: 'http://127.0.0.1:11434/v1', local_model: '', local_acknowledged: false, retention_days: 7, input_roots: [] });
        if (url === '/api/about') return ok({ version: '3.2.0a2', licences: [] });
        if (url === '/api/jobs') return ok([{
            job_id: jobId, status: 'done', input_name: 'case.pdf', filename: 'case.md', needs_review_count: 0,
        }]);
        if (url === `/api/jobs/${jobId}/pages`) return ok({
            job_id: jobId, filename: 'case.pdf', status: 'done', total_pages: 1,
            has_source_preview: true, rerun_available: true,
            page_details: [{ number: 1, status: 'ok' }],
        });
        if (url.startsWith(`/api/jobs/${jobId}/pages?page=1`)) return stalePage1Promise;
        if (url === `/api/jobs/${jobId}/page/1/rerun`) {
            return { ok: false, status: 500, json: async () => ({ error: recoveryMsg, recovery_pending: true }) };
        }
        if (url === `/api/convert/status/${jobId}`) {
            return ok({ job_id: jobId, status: 'error', recovery_pending: true, error: recoveryMsg });
        }
        return ok({});
    });

    const { state } = frontend.initDoc2MdApp();
    await new Promise(setImmediate);
    await new Promise(setImmediate);

    const findBtn = (node, label) => {
        if (node.tagName === 'BUTTON' && node.textContent && node.textContent.startsWith(label)) return node;
        for (const c of node.children || []) { const f = findBtn(c, label); if (f) return f; }
        return null;
    };
    await findBtn(get('history-list').children[0], 'Review').click();
    await new Promise(setImmediate);

    await get('btn-rerun-page').click();
    await new Promise(setImmediate);
    await new Promise(setImmediate);
    assert.match(get('review-md-raw').textContent, /restart/i);
    assert.ok(get('btn-rerun-page').classList.contains('hidden'));

    // Release delayed page 1 response: must NOT overwrite recovery instruction or re-enable re-run.
    releaseStalePage1({
        ok: true, status: 200,
        json: async () => ({ markdown: 'STALE PAGE ONE', detail: { number: 1, status: 'ok' }, rerun_available: true }),
    });
    await new Promise(setImmediate);
    await new Promise(setImmediate);
    assert.match(get('review-md-raw').textContent, /restart/i);
    assert.notEqual(get('review-md-raw').textContent, 'STALE PAGE ONE');
    assert.equal(state.review.mdCache.size, 0);
    assert.ok(get('btn-rerun-page').classList.contains('hidden'));
});

test('delayed chunk response at older offset never overwrites newer offset chunk', async () => {
    const jobId = '6'.repeat(32);
    let releaseOffset0;
    const offset0Promise = new Promise(resolve => { releaseOffset0 = resolve; });

    const { get } = makeMockEnv(async (url) => {
        const ok = obj => ({ ok: true, status: 200, json: async () => obj });
        if (url === '/api/status') return ok({ status: 'online', features: { rerun_page: true } });
        if (url === '/api/config') return ok({ local_base_url: 'http://127.0.0.1:11434/v1', local_model: '', local_acknowledged: false, retention_days: 7, input_roots: [] });
        if (url === '/api/about') return ok({ version: '3.2.0a2', licences: [] });
        if (url === '/api/jobs') return ok([{
            job_id: jobId, status: 'done', input_name: 'notes.txt', filename: 'notes.md', needs_review_count: 0,
        }]);
        if (url === `/api/jobs/${jobId}/pages`) return ok({
            job_id: jobId, filename: 'notes.txt', status: 'done', total_pages: 1,
            has_source_preview: false, rerun_available: false,
            page_details: [{ number: 1, status: 'ok' }],
        });
        if (url === `/api/jobs/${jobId}/pages?page=1&offset=0`) return offset0Promise;
        if (url === `/api/jobs/${jobId}/pages?page=1&offset=60000`) {
            return ok({
                markdown: 'CHUNK ONE AT 60000',
                detail: { number: 1, status: 'ok' },
                offset: 60000,
                next_offset: null,
                total_chars: 80000,
                rerun_available: false,
            });
        }
        return ok({});
    });

    const { state } = frontend.initDoc2MdApp();
    await new Promise(setImmediate);
    await new Promise(setImmediate);

    const findBtn = (node, label) => {
        if (node.tagName === 'BUTTON' && node.textContent && node.textContent.startsWith(label)) return node;
        for (const c of node.children || []) { const f = findBtn(c, label); if (f) return f; }
        return null;
    };
    await findBtn(get('history-list').children[0], 'Review').click();
    await new Promise(setImmediate);

    // Advance chunk to offset 60000 while offset 0 is still in flight.
    state.review.nextOffset = 60000;
    await get('btn-chunk-next').click();
    await new Promise(setImmediate);
    await new Promise(setImmediate);
    assert.equal(get('review-md-raw').textContent, 'CHUNK ONE AT 60000');

    // Release delayed offset 0 response: must be ignored and not cached.
    releaseOffset0({
        ok: true, status: 200,
        json: async () => ({
            markdown: 'STALE CHUNK ZERO',
            detail: { number: 1, status: 'ok' },
            offset: 0,
            next_offset: 60000,
            total_chars: 80000,
            rerun_available: false,
        }),
    });
    await new Promise(setImmediate);
    await new Promise(setImmediate);
    assert.equal(get('review-md-raw').textContent, 'CHUNK ONE AT 60000');
    for (const val of state.review.mdCache.values()) {
        assert.notEqual(val.markdown, 'STALE CHUNK ZERO');
    }
});

test('review header updates trust_summary counts and Bates coverage after a page re-run', async () => {
    const jobId = 'e'.repeat(32);
    const initialDetails = [
        { number: 1, status: 'ok', chars: 80, bates: ['LMDS-000101'], needs_review: false, reasons: [] },
        { number: 2, status: 'ok', chars: 80, bates: ['LMDS-000102'], needs_review: false, reasons: [] },
    ];
    const updatedDetails = [
        { number: 1, status: 'ok', chars: 80, bates: ['LMDS-000101'], needs_review: false, reasons: [] },
        { number: 2, status: 'ok', chars: 75, bates: [], needs_review: true, reasons: ['Previous Bates label LMDS-000102 was not found after re-run. Check the original.'], reason_codes: ['unconfirmed_bates'] },
    ];
    const initialSummary = {
        lost_chars: 0, first_bates: 'LMDS-000101', last_bates: 'LMDS-000102',
        pages_with_bates: 2, bates_total_pages: 2, bates_range_incomplete: false,
        bates_ranges: [{ prefix: 'LMDS', first_bates: 'LMDS-000101', last_bates: 'LMDS-000102', pages_with_bates: 2 }],
    };
    const updatedSummary = {
        lost_chars: 0, first_bates: 'LMDS-000101', last_bates: 'LMDS-000101',
        pages_with_bates: 1, bates_total_pages: 2, bates_range_incomplete: true,
        bates_ranges: [{ prefix: 'LMDS', first_bates: 'LMDS-000101', last_bates: 'LMDS-000101', pages_with_bates: 1 }],
    };
    let rerunDone = false;
    const { get } = makeMockEnv(async (url) => {
        if (url === '/api/status') return { ok: true, json: async () => ({ status: 'online', supported_extensions: ['.pdf'], features: { rerun_page: true, reveal_in_finder: true, ocr_models: false } }) };
        if (url === '/api/config') return { ok: true, json: async () => ({ local_base_url: 'http://127.0.0.1:11434/v1', local_model: '', local_acknowledged: false, retention_days: 7, input_roots: [] }) };
        if (url === '/api/about') return { ok: true, json: async () => ({ version: '3.3.0a2', licences: [] }) };
        if (url === '/api/jobs') return { ok: true, json: async () => [{
            job_id: jobId, status: 'done', input_name: 'prod.pdf', filename: 'prod.md',
            needs_review_count: rerunDone ? 1 : 0, accounting: '2 pages: ok 2, blank 0, failed 0, skipped 0',
            trust_summary: rerunDone ? updatedSummary : initialSummary,
        }] };
        if (url === `/api/jobs/${jobId}/pages`) return {
            ok: true,
            json: async () => ({
                job_id: jobId, filename: 'prod.pdf', status: 'done', total_pages: 2,
                has_source_preview: true, rerun_available: true, accounting: '2 pages: ok 2',
                trust_summary: rerunDone ? updatedSummary : initialSummary,
                page_details: rerunDone ? updatedDetails : initialDetails,
            }),
        };
        if (url.startsWith(`/api/jobs/${jobId}/pages?page=`)) {
            const p = url.includes('page=2') ? 2 : 1;
            const list = rerunDone ? updatedDetails : initialDetails;
            return {
                ok: true,
                json: async () => ({
                    markdown: `[[PAGE_START: ${p}]]\n\nBody ${p}`,
                    detail: list[p - 1],
                    rerun_available: true,
                }),
            };
        }
        if (url.includes('/image')) return { ok: true, blob: async () => ({}) };
        if (url === `/api/jobs/${jobId}/page/1/rerun`) {
            rerunDone = true;
            return {
                ok: true,
                json: async () => ({
                    job: {
                        job_id: jobId, status: 'done', input_name: 'prod.pdf', filename: 'prod.md',
                        needs_review_count: 1, accounting: '2 pages: ok 2, blank 0, failed 0, skipped 0',
                        page_details: updatedDetails, trust_summary: updatedSummary, failed_pages: [], warnings: [],
                    },
                    page: updatedDetails[0],
                    markdown: '[[PAGE_START: 1]]\n\nBody 1',
                    force_ocr: false,
                }),
            };
        }
        return { ok: true, json: async () => [] };
    });

    frontend.initDoc2MdApp();
    await new Promise(setImmediate);
    await new Promise(setImmediate);
    const findBtn = (node, label) => {
        if (node.tagName === 'BUTTON' && node.textContent && node.textContent.startsWith(label)) return node;
        for (const c of node.children || []) { const f = findBtn(c, label); if (f) return f; }
        return null;
    };
    await findBtn(get('history-list').children[0], 'Review').click();
    await new Promise(setImmediate);
    await new Promise(setImmediate);
    await new Promise(setImmediate);
    assert.match(get('review-accounting').textContent, /detected on 2 of 2 pages/);

    await get('btn-rerun-page').click();
    await new Promise(setImmediate);
    await new Promise(setImmediate);
    await new Promise(setImmediate);
    assert.match(get('review-accounting').textContent, /LMDS-000101 \(incomplete\), detected on 1 of 2 pages/);
    assert.equal(get('review-filter-needs').textContent, 'Needs review (1)');
});
