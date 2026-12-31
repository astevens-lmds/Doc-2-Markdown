// Run with node --test tests/frontend.test.js. No browser or external requests.
const assert = require('node:assert/strict');
const test = require('node:test');
const vm = require('node:vm');
const fs = require('node:fs');
const path = require('node:path');

test('AI submit waits for the current model list and resets on settings save', async () => {
    class Element {
        constructor() {
            this.value = '';
            this.listeners = {};
            this.checked = false;
            this.classList = {add() {}, remove() {}, toggle() {}};
        }
        addEventListener(event, callback) { this.listeners[event] = callback; }
        setAttribute() {}
        replaceChildren() { this.value = ''; }
        add() {}
    }
    const elements = {};
    const get = id => elements[id] ||= new Element();
    const document = {
        getElementById: get, querySelectorAll: () => [], querySelector: get,
        addEventListener: (_, callback) => callback(),
    };
    get('meta[name="session-token"]').content = 'session';
    const requests = [];
    const response = data => ({ok: true, json: async () => data});
    function fetch(url, options) {
        assert.equal(options.headers['X-Session-Token'], 'session');
        if (url === '/api/jobs') return response([]);
        if (url === '/api/status') return response({status: 'online'});
        if (url === '/api/config') return response({active_provider: 'local', local_model: 'new',
            local_base_url: 'http://127.0.0.1:11434/v1', api_keys: {}});
        return new Promise(resolve => requests.push(data => resolve(response(data))));
    }
    function catalog(provider, id) {
        return {active_provider: provider, default: id, models: {
            [provider + '::' + id]: {provider, name: id, vision: true},
        }};
    }
    vm.runInNewContext(fs.readFileSync(path.join(__dirname, '../frontend/app.js'), 'utf8'),
        {document, fetch, Option: Element, setTimeout() {}});
    const ai = get('use-ai-toggle'), ocr = get('use-ocr-toggle');
    const file = get('file-input'), model = get('upload-model');
    assert.equal(file.disabled, false);
    ai.checked = true;
    const older = ai.listeners.change();
    assert.equal(file.disabled, true);
    ocr.checked = true;
    const newer = ocr.listeners.change();
    requests[1](catalog('google', 'vision'));
    await newer;
    requests[0](catalog('openai', 'old'));
    await older;
    assert.equal(model.value, 'google::vision');
    assert.equal(file.disabled, false);
    get('setting-provider').value = 'local';
    get('local-model').value = 'new';
    get('local-acknowledged').checked = true;
    get('local-url').listeners.input();
    assert.equal(get('local-acknowledged').checked, false);
    await get('btn-save-settings').listeners.click();
    assert.equal(model.value, '');
    assert.equal(file.disabled, true);
    requests[2](catalog('local', 'new'));
    await new Promise(setImmediate);
    assert.equal(model.value, 'local::new');
    assert.equal(file.disabled, false);
    const unavailable = ocr.listeners.change();
    requests[3]({...catalog('google', 'other'), active_provider: 'local'});
    await unavailable;
    assert.equal(file.disabled, true);
});

test('history loads without content and supports preview, delete and delete all', async () => {
    class Element {
        constructor() {
            this.classList = {add() {}, remove() {}, toggle() {}};
            this.listeners = {};
            this.children = [];
            this.style = {};
            this.selectors = {};
        }
        addEventListener(name, fn) { this.listeners[name] = fn; }
        querySelector(selector) {
            if (selector === '.job-card-preview') return this.children.find(c => c.className === 'job-card-preview');
            return this.selectors[selector] ||= new Element();
        }
        remove() { this.removed = true; }
        prepend(child) { this.children.unshift(child); }
        appendChild(child) { this.children.push(child); }
        setAttribute() {}
        replaceChildren() {}
    }
    const root = new Element();
    const get = id => root.querySelector(id);
    const document = {
        getElementById: get, querySelectorAll: () => [], querySelector: get,
        createElement: () => new Element(), addEventListener: (_, callback) => callback(),
    };
    const requests = [];
    const jobs = ['first', 'second'].map(id => ({job_id: id, status: 'done', filename: id + '.md'}));
    const fetch = async (url, options) => {
        requests.push([url, options.method]);
        return {ok: true, text: async () => 'synthetic preview',
            json: async () => options.method === 'DELETE' ? {deleted: ['first']} :
                url === '/api/jobs' ? jobs : {status: 'online'}};
    };
    vm.runInNewContext(fs.readFileSync(path.join(__dirname, '../frontend/app.js'), 'utf8'),
        {document, fetch, confirm: () => true, setTimeout() {}});
    await new Promise(setImmediate);
    const [card, older] = get('jobs-container').children;
    const actions = card.querySelector('.job-card-actions').children;
    assert.deepEqual(actions.map(btn => btn.textContent), ['Download', 'Preview', 'Delete']);
    assert.equal(requests.some(([url]) => url.startsWith('/api/download')), false);
    await actions[1].listeners.click();
    assert.equal(card.querySelector('.job-card-preview').textContent, 'synthetic preview');
    assert.equal(requests.at(-1)[0], '/api/download?job_id=second');
    await actions[2].listeners.click();
    assert.deepEqual(requests.at(-1), ['/api/jobs/second', 'DELETE']);
    assert.equal(card.removed, true);
    await get('delete-all-jobs').listeners.click();
    assert.deepEqual(requests.at(-1), ['/api/jobs', 'DELETE']);
    assert.equal(older.removed, true);
});
