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
