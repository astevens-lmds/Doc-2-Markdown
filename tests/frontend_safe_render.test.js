// PR #15 review: the Formatted view must render hostile document text as inert text.
// Run with: node --test tests/frontend_safe_render.test.js (no browser, no network).
const assert = require('node:assert/strict');
const test = require('node:test');
const path = require('node:path');

const ALLOWED = new Set(['P', 'H1', 'H2', 'H3', 'STRONG', 'EM', 'CODE', 'BLOCKQUOTE',
    'TABLE', 'THEAD', 'TBODY', 'TR', 'TH', 'TD', 'UL', 'LI', '#text']);

function fakeDocument() {
    class Node {
        constructor(tag) { this.tagName = tag; this.children = []; this.attrs = {}; this._text = ''; }
        appendChild(c) { this.children.push(c); return c; }
        replaceChildren(...k) { this.children = k; }
        setAttribute(k, v) { this.attrs[k] = v; }
        set textContent(v) { this._text = String(v); this.children = []; }
        get textContent() { return this._text + this.children.map(c => c.textContent).join(''); }
        set innerHTML(_) { throw new Error('innerHTML must never be used for document text'); }
        set href(_) { throw new Error('no links from document text'); }
        set src(_) { throw new Error('no resource loads from document text'); }
    }
    return {
        createElement: tag => new Node(tag.toUpperCase()),
        createTextNode: text => Object.assign(new Node('#text'), { _text: String(text) }),
    };
}

function walk(node, visit) { visit(node); for (const c of node.children) walk(c, visit); }

test('renderSafeMarkdown keeps hostile HTML, links and images as plain text', () => {
    const { renderSafeMarkdown } = require(path.join(__dirname, '../frontend/app.js'));
    global.document = fakeDocument();
    const hostile = [
        '# <img src=x onerror=alert(1)>', '<script>alert(1)</script>',
        '[click](javascript:alert(1)) ![p](http://198.51.100.7/p.gif)',
        '<iframe src="http://198.51.100.7/"></iframe> <svg onload=alert(1)>',
        '> <object data=http://198.51.100.7/o>', '- <a href="file:///etc/passwd">x</a>',
        '| <b onmouseover=x>h</b> | b |\n|---|---|\n| **<img src=x onerror=1>** | `<script>` |',
        '**<style>*{background:url(http://198.51.100.7/c)}</style>**',
    ].join('\n\n');
    const root = document.createElement('div');
    renderSafeMarkdown(root, hostile);
    walk(root, node => {
        if (node === root) return;
        assert.ok(ALLOWED.has(node.tagName), `unexpected element ${node.tagName}`);
        assert.deepEqual(node.attrs, {}, `attributes set on ${node.tagName}`);
    });
    const text = root.textContent;
    for (const literal of ['<script>alert(1)</script>', 'onerror=alert(1)', 'javascript:alert(1)',
        'http://198.51.100.7/p.gif', '<iframe', 'file:///etc/passwd']) {
        assert.ok(text.includes(literal), `lost literal text: ${literal}`);
    }
    delete global.document;
});

test('renderSafeMarkdown terminates on pipe lines that are not tables (no UI hang)', () => {
    const { spawnSync } = require('node:child_process');
    const app = path.join(__dirname, '../frontend/app.js');
    const child = `
        const { renderSafeMarkdown } = require(${JSON.stringify(app)});
        const N = () => ({ children: [], appendChild(c) { this.children.push(c); return c; },
                           replaceChildren() { this.children = []; }, set textContent(v) {} });
        global.document = { createElement: N, createTextNode: N };
        for (const md of ['| Patient ID | 0000', 'Synthetic lab\\n| a | b |', '| a | b |\\n\\n|---|---|', '|x'])
            renderSafeMarkdown(N(), md);
        console.log('done');`;
    const run = spawnSync(process.execPath, ['--max-old-space-size=256', '-e', child], { timeout: 5000, encoding: 'utf8' });
    assert.equal(run.stdout.trim(), 'done', 'renderSafeMarkdown did not finish: the review view would hang');
});
