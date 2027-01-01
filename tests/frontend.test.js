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
