// Run with: node --test tests/frontend_rerun_copy.test.js (no browser, no network).
// PR #16 review 4: after a failed (422) re-run started while the next page was loading,
// Copy page must copy the page on screen, never the previous page's hidden text.
const assert = require('node:assert/strict');
const test = require('node:test');
const path = require('node:path');

const frontend = require(process.env.FRONTEND || path.resolve('frontend/app.js'));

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

const tick = ()=>new Promise(setImmediate);
const ok=data=>({ok:true,json:async()=>data});
const data={"jobs": [{"accounting": "2 pages: ok 2, blank 0, failed 0, skipped 0", "artifacts": {"output.md": "014a7d7e18d605e527200060849a3293964190dcaa5babc855300bd08f74bbc8"}, "cost_info": {"blank_pages": [], "cost": 0, "estimated_tokens": true, "failed_pages": [], "input_tokens": 0, "method": "pymupdf", "output_tokens": 313, "page_count": 2, "warnings": ["Docling models are not installed; pages 1\u20132 fell back to local OCR. Run 'doc2md models download' (or 'doc2md models download --from <folder>' offline)."]}, "current": 2, "download_name": "review.md", "elapsed_s": 0.17, "error": null, "estimate": "2 pages: 0 text, 2 scanned, 0 blank; about 2 s with 1 worker", "failed_pages": [], "failure_notice_pages": [], "filename": "review.md", "has_source_preview": true, "input_name": "review.pdf", "job_id": "294f71e6d14228d9960ef20b470ea96d", "low_memory": false, "message": "Complete.", "model": null, "needs_review_count": 2, "output_format": "markdown", "page_counts": {"blank": 0, "failed": 0, "ok": 2, "skipped": 0}, "page_details": [{"chars": 503, "engine": "pymupdf", "fallback": true, "low_text": false, "needs_review": true, "number": 1, "reasons": ["Used fallback OCR"], "status": "ok", "triage": "scan_standard"}, {"chars": 664, "engine": "pymupdf", "fallback": true, "low_text": false, "needs_review": true, "number": 2, "reasons": ["Used fallback OCR"], "status": "ok", "triage": "scan_standard"}], "page_map": {"artifact": "output.md", "pages": [{"end": 561, "page": 1, "sha256": "7330b5bc64f775965d0ac552177926843560f8be1dcfff3ebd3e4cc306f378a7", "start": 54}, {"end": 1249, "page": 2, "sha256": "39970fe8c70557ea5554b3440471ea4070dfa9b06f02822cb57c6cc4c2365c74", "start": 583}], "sha256": "014a7d7e18d605e527200060849a3293964190dcaa5babc855300bd08f74bbc8", "version": 1}, "page_range": null, "page_warnings": {"general": [], "missing_model_pages": [1, 2], "pages": {}}, "pages": {"low_memory": false, "page_range": null, "split_pages": null, "use_ocr": false}, "percent": 100, "preset": "fast", "provider": "local", "record_sha256": "2f7c8f1febac443c1bea2c0e0914f018a232c4b09f48325c4c646283df7e7b1c", "record_version": 2, "resumable": false, "screen_findings": {"info_count": 0, "summary": {}, "truncated": false, "warning_count": 0, "warnings": []}, "source_sha256": "d71d3ade61f3e47acbef58e1a2761ccad489c33d042f2002b83cdba268435573", "started_at": 1798834346.376638, "status": "done", "total": 2, "updated_at": 1798834346.545861, "volumes": [], "volumes_name": null, "warnings": ["Docling models are not installed; pages 1\u20132 fell back to local OCR. Run 'doc2md models download' (or 'doc2md models download --from <folder>' offline)."]}], "meta": {"accounting": "2 pages: ok 2, blank 0, failed 0, skipped 0", "download_name": "review.md", "failed_pages": [], "filename": "review.pdf", "has_source_preview": true, "is_pdf": true, "job_id": "294f71e6d14228d9960ef20b470ea96d", "legacy_record": false, "markdown": null, "next_offset": null, "offset": 0, "page_details": [{"chars": 503, "engine": "pymupdf", "fallback": true, "low_text": false, "needs_review": true, "number": 1, "reasons": ["Used fallback OCR"], "status": "ok", "triage": "scan_standard"}, {"chars": 664, "engine": "pymupdf", "fallback": true, "low_text": false, "needs_review": true, "number": 2, "reasons": ["Used fallback OCR"], "status": "ok", "triage": "scan_standard"}], "page_map_damaged": false, "preview_warning": null, "read_only": false, "rerun_available": true, "rerun_unavailable_reason": null, "screen_findings": {"info_count": 0, "summary": {}, "truncated": false, "warning_count": 0, "warnings": []}, "status": "done", "total_chars": null, "total_pages": 2, "warnings": ["Docling models are not installed; pages 1\u20132 fell back to local OCR. Run 'doc2md models download' (or 'doc2md models download --from <folder>' offline)."]}, "one": {"detail": {"chars": 503, "engine": "pymupdf", "fallback": true, "low_text": false, "needs_review": true, "number": 1, "reasons": ["Used fallback OCR"], "status": "ok", "triage": "scan_standard"}, "has_source_preview": true, "job_id": "294f71e6d14228d9960ef20b470ea96d", "markdown": "[[PAGE_START: 1]]\n\nA unique first page with normal OCR text. A unique first page with normal OCR text. A unique first page with normal OCR text. A unique first page with normal OCR text. A unique first page with normal OCR text. A unique first page with normal OCR text. A unique first page with normal OCR text. A unique first page with normal OCR text. A unique first page with normal OCR text. A unique first page with normal OCR text. A unique first page with normal OCR text. A unique first page with normal OCR text.\n\n", "next_offset": null, "offset": 0, "page": 1, "rerun_available": true, "rerun_unavailable_reason": null, "total_chars": 524, "truncated": false}, "two": {"detail": {"chars": 664, "engine": "pymupdf", "fallback": true, "low_text": false, "needs_review": true, "number": 2, "reasons": ["Used fallback OCR"], "status": "ok", "triage": "scan_standard"}, "has_source_preview": true, "job_id": "294f71e6d14228d9960ef20b470ea96d", "markdown": "[[PAGE_START: 2]]\n\nDistinct OCR text for a second scanned page. This is a two page synthetic document.Distinct OCR text for a second scanned page. This is a two page synthetic document.Distinct OCR text for a second scanned page. This is a two page synthetic document.Distinct OCR text for a second scanned page. This is a two page synthetic document.Distinct OCR text for a second scanned page. This is a two page synthetic document.Distinct OCR text for a second scanned page. This is a two page synthetic document.Distinct OCR text for a second scanned page. This is a two page synthetic document.Distinct OCR text for a second scanned page. This is a two page synthetic document.", "next_offset": null, "offset": 0, "page": 2, "rerun_available": true, "rerun_unavailable_reason": null, "total_chars": 683, "truncated": false}, "error": {"error": "Re-run failed on page 2. Previous verified output was kept.", "page_status": "failed"}};
for(const order of ['preview-first','error-first']){
 test('page 2 while OCR fails, '+order,async()=>{
    let preview, rerun, copied, imageRequests=0, pageTwoRequests=0;
    const {get}=makeMockEnv(async url=>{
        if(url==='/api/status')return ok({status:'online',features:{rerun_page:true}});
        if(url==='/api/jobs')return ok(data.jobs);
        if(url.endsWith('/pages'))return ok(data.meta);
        if(url.includes('/pages?page=1'))return ok(data.one);
        if(url.includes('/pages?page=2')){
            if(++pageTwoRequests>1)return ok(data.two);
            return new Promise(r=>preview=()=>r(ok(data.two)));
        }
        if(url.includes('/image?')){imageRequests++;return {ok:true,blob:async()=>({})}}
        if(url.endsWith('/page/2/rerun'))return new Promise(r=>rerun=()=>r({ok:false,status:422,json:async()=>data.error}));
        return ok({});
    });
    Object.defineProperty(global.navigator,'clipboard',{value:{writeText:async text=>copied=text},configurable:true});
    const {state}=frontend.initDoc2MdApp();
    await tick();
    const card=get('history-list').children.find(x=>x.dataset.jobId===data.meta.job_id);
    await card.children[0].children[1].children[0].click();await tick();

    assert.equal(get('review-md-raw').textContent,data.one.markdown);
    assert.equal(imageRequests,1);const firstImage=get('review-page-img').src; assert.ok(firstImage);
    assert.equal(get('btn-page-next').disabled,false);
    await get('btn-page-next').click();await tick();
    assert.equal(state.review.pageNum,2);
    assert.equal(get('btn-rerun-page').classList.contains('hidden') || get('btn-rerun-page').disabled,false);
    const r=get('btn-rerun-page').click();await tick();
    if(order==='preview-first'){preview();await tick();rerun()} else {rerun();await tick();preview()}
    await r;await tick();await tick();
    assert.equal(state.review.rerunningJobs.size,0);
    assert.equal(get('btn-copy-page').disabled,false);
    await get('btn-copy-page').click();
    const observation={firstImageVisible:get('review-page-img').src===firstImage&&!get('review-page-img').classList.contains('hidden'),page:get('review-page-input').value,loading:!get('review-md-skeleton').classList.contains('hidden'),copiedFrom:copied===data.one.markdown?1:copied===data.two.markdown?2:0,imageRequests,pageTwoRequests,toast:get('toast').textContent};
    assert.equal(observation.copiedFrom,2);
    assert.equal(observation.loading,false);
 });
}
