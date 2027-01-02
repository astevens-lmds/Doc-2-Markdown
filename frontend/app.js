'use strict';

// Doc-2-Markdown Phase 4 Frontend — Local-only macOS-style UI.
// Zero external requests, zero cloud providers, bounded memory caches for 16 GB Macs.

const IMAGE_CACHE_MAX = 5;
const PAGE_MD_CACHE_MAX = 10;

function formatDuration(seconds) {
    if (seconds == null || !Number.isFinite(seconds) || seconds < 0) return '';
    const s = Math.round(seconds);
    if (s < 60) return s + 's';
    const m = Math.floor(s / 60);
    const rem = s % 60;
    if (m < 60) return `${m}m ${String(rem).padStart(2, '0')}s`;
    const h = Math.floor(m / 60);
    return `${h}h ${m % 60}m`;
}

function plainEnglishError(rawError, job = {}) {
    const text = String(rawError || '').trim();
    const lower = text.toLowerCase();
    // Strip any accidental traceback noise
    const firstLine = text.split('\n')[0];
    if (lower.includes('password-protected') || lower.includes('encrypted')) {
        return 'This PDF is password-protected. Unlock a copy in Preview, then try converting it again.';
    }
    if (lower.includes('allowed folder')) {
        return 'This file is outside your allowed folders. Add its folder in Settings → Allowed input folders.';
    }
    if (lower.includes('cancelled') || lower.includes('interrupted')) {
        return job.resumable
            ? 'Conversion was paused. Click Resume to pick up from the last saved page.'
            : 'Conversion was cancelled. Drop the file again whenever you are ready.';
    }
    if (lower.includes('could not be verified') || job.unverified) {
        return 'This job did not finish cleanly, so its output could not be verified. Use "Download for review" (.partial.md) or convert the file again.';
    }
    if (lower.includes('limit is')) {
        return firstLine + ' You can split the PDF first or raise DOC2MD_MAX_PAGES.';
    }
    if (lower.includes('no page could be converted')) {
        return firstLine + ' Check that Tesseract OCR is installed for scanned PDFs.';
    }
    if (lower.includes('unsupported format')) {
        return 'This file type is not supported yet. Try a PDF, Word (.docx), email (.msg/.eml), eBook, or text file.';
    }
    if (lower.includes('traceback') || lower.includes('exception')) {
        return 'Conversion could not finish. Check that the file opens normally on your computer and try again.';
    }
    return firstLine || 'Something went wrong while converting this file. Try again or check the server log in Settings.';
}

function deriveJobStatus(job) {
    if (!job) return { key: 'queued', label: 'Queued' };
    if (job.status === 'queued') return { key: 'queued', label: 'Queued' };
    if (job.status === 'running') return { key: 'running', label: 'Running' };
    if (job.status === 'partial') return { key: 'partial', label: 'Partial · .partial.md' };
    if (job.status === 'done') {
        const hasRedaction = Boolean(job.screen_findings && job.screen_findings.warning_count > 0);
        if ((job.needs_review_count || 0) > 0 || hasRedaction) {
            return { key: 'review', label: 'Needs review' };
        }
        return { key: 'done', label: 'Done' };
    }
    if (job.recovery_pending) return { key: 'failed', label: 'Recovery pending' };
    if (job.record_invalid) return { key: 'failed', label: 'Read-only · Verify' };
    return { key: 'failed', label: job.resumable ? 'Paused' : 'Failed' };
}

function lruSet(map, key, value, maxSize, onEvict) {
    if (map.has(key)) map.delete(key);
    map.set(key, value);
    while (map.size > maxSize) {
        const oldestKey = map.keys().next().value;
        const oldestVal = map.get(oldestKey);
        map.delete(oldestKey);
        if (onEvict) onEvict(oldestVal, oldestKey);
    }
}

function renderSafeMarkdown(container, mdText) {
    container.replaceChildren();
    const lines = String(mdText || '').replace(/\r\n/g, '\n').split('\n');
    let i = 0;

    function appendInline(parent, text) {
        const pattern = /(\*\*[^*]+\*\*|`[^`]+`|\*[^*]+\*)/g;
        let last = 0;
        let match;
        const maxMatches = text.length + 1;
        let steps = 0;
        while ((match = pattern.exec(text)) !== null && steps++ < maxMatches) {
            if (match[0].length === 0) {
                pattern.lastIndex++;
                continue;
            }
            if (match.index > last) {
                parent.appendChild(document.createTextNode(text.slice(last, match.index)));
            }
            const tok = match[0];
            let el;
            if (tok.startsWith('**')) {
                el = document.createElement('strong');
                el.textContent = tok.slice(2, -2);
            } else if (tok.startsWith('`')) {
                el = document.createElement('code');
                el.textContent = tok.slice(1, -1);
            } else {
                el = document.createElement('em');
                el.textContent = tok.slice(1, -1);
            }
            parent.appendChild(el);
            last = match.index + tok.length;
        }
        if (last < text.length) {
            parent.appendChild(document.createTextNode(text.slice(last)));
        }
    }

    const maxOuterSteps = lines.length + 1;
    let outerSteps = 0;
    while (i < lines.length && outerSteps++ < maxOuterSteps) {
        const prevI = i;
        const line = lines[i];
        if (!line.trim() || /^\[\[PAGE_START:/.test(line.trim())) {
            i++;
            continue;
        }
        const heading = /^(#{1,3})\s+(.*)$/.exec(line);
        if (heading) {
            const h = document.createElement('h' + heading[1].length);
            appendInline(h, heading[2]);
            container.appendChild(h);
            i++;
            continue;
        }
        if (line.trim().startsWith('>')) {
            const bq = document.createElement('blockquote');
            const parts = [];
            while (i < lines.length && lines[i].trim().startsWith('>')) {
                parts.push(lines[i].replace(/^\s*>\s?/, ''));
                i++;
            }
            appendInline(bq, parts.join('\n'));
            container.appendChild(bq);
            continue;
        }
        if (line.trim().startsWith('|') && i + 1 < lines.length && /^\s*\|?[\s:-]+\|/.test(lines[i + 1])) {
            const table = document.createElement('table');
            const parseCells = row => row.trim().replace(/^\|/, '').replace(/\|$/, '').split('|').map(c => c.trim());
            const thead = document.createElement('thead');
            const trH = document.createElement('tr');
            for (const cell of parseCells(lines[i])) {
                const th = document.createElement('th');
                appendInline(th, cell);
                trH.appendChild(th);
            }
            thead.appendChild(trH);
            table.appendChild(thead);
            i += 2;
            const tbody = document.createElement('tbody');
            while (i < lines.length && lines[i].trim().startsWith('|')) {
                const tr = document.createElement('tr');
                for (const cell of parseCells(lines[i])) {
                    const td = document.createElement('td');
                    appendInline(td, cell);
                    tr.appendChild(td);
                }
                tbody.appendChild(tr);
                i++;
            }
            table.appendChild(tbody);
            container.appendChild(table);
            continue;
        }
        if (/^\s*[-*]\s+/.test(line)) {
            const ul = document.createElement('ul');
            while (i < lines.length && /^\s*[-*]\s+/.test(lines[i])) {
                const li = document.createElement('li');
                appendInline(li, lines[i].replace(/^\s*[-*]\s+/, ''));
                ul.appendChild(li);
                i++;
            }
            container.appendChild(ul);
            continue;
        }
        const p = document.createElement('p');
        const para = [line];
        i++;
        while (i < lines.length && lines[i].trim() && !/^\s*(#{1,3}\s|>|\[\[PAGE_START:|[-*]\s+|\|)/.test(lines[i])) {
            para.push(lines[i]);
            i++;
        }
        appendInline(p, para.join('\n'));
        container.appendChild(p);
        if (i <= prevI) i = prevI + 1;
    }
}

async function collectDroppedFiles(dataTransfer) {
    const items = [...(dataTransfer.items || [])];
    if (items.length && typeof items[0].webkitGetAsEntry === 'function') {
        const collected = [];
        async function walk(entry) {
            if (!entry) return;
            if (entry.isFile) {
                const file = await new Promise((resolve, reject) => entry.file(resolve, reject));
                if (!file.name.startsWith('._') && file.name !== '.DS_Store') collected.push(file);
            } else if (entry.isDirectory) {
                const reader = entry.createReader();
                while (true) {
                    const batch = await new Promise((resolve, reject) => reader.readEntries(resolve, reject));
                    if (!batch || !batch.length) break;
                    for (const child of batch) await walk(child);
                }
            }
        }
        for (const item of items) {
            const entry = item.webkitGetAsEntry();
            if (entry) await walk(entry);
        }
        if (collected.length) return collected;
    }
    return [...(dataTransfer.files || [])].filter(f => !f.name.startsWith('._') && f.name !== '.DS_Store');
}

function initDoc2MdApp() {
    const metaToken = document.querySelector('meta[name="session-token"]');
    const token = metaToken ? metaToken.content : '';

    async function api(url, options = {}) {
        const response = await fetch(url, {
            ...options,
            mode: 'same-origin',
            redirect: 'error',
            headers: { ...(options.headers || {}), 'X-Session-Token': token },
        });
        if (!response.ok) {
            const data = await response.json().catch(() => ({}));
            const err = new Error(data.error || 'Request failed (' + response.status + ')');
            err.status = response.status;
            err.data = data;
            throw err;
        }
        return response;
    }

    // ---- State ----
    const state = {
        preset: 'fast',
        supportedExtensions: [
            '.pdf', '.docx', '.txt', '.msg', '.eml', '.epub', '.mobi',
            '.tif', '.tiff', '.jpg', '.jpeg', '.png',
        ],
        features: { reveal_in_finder: true, ocr_models: false, rerun_page: false },
        systemMemoryGb: null,
        lowMemoryMachine: false,
        config: null,
        stagedFiles: [],
        stagedPath: null,
        stagedIsFolder: false,
        jobs: new Map(), // job_id -> job state
        sessionJobIds: [], // order shown in Batch Queue
        pollTimers: new Map(),
        historyFilter: 'all',
        historyQuery: '',
        review: {
            open: false,
            jobId: null,
            revision: 0,
            meta: null,
            pagePayload: null,
            filter: 'all',
            pageNum: 1,
            pageList: [],
            mdMode: 'rendered',
            zoom: 1,
            fit: true,
            offset: 0,
            nextOffset: null,
            imageCache: new Map(), // `${jobId}:${revision}:${pageNum}` -> objectURL (max IMAGE_CACHE_MAX)
            mdCache: new Map(), // `${jobId}:${revision}:${pageNum}:${offset}` -> payload (max PAGE_MD_CACHE_MAX)
            rerunningJobs: new Set(),
        },
    };

    // ---- DOM helpers ----
    const $ = id => document.getElementById(id);

    let toastTimer = null;
    function showToast(msg) {
        const el = $('toast');
        if (!el) return;
        el.textContent = msg;
        el.classList.remove('hidden');
        if (toastTimer) clearTimeout(toastTimer);
        toastTimer = setTimeout(() => el.classList.add('hidden'), 3200);
    }

    // ---- Navigation ----
    const views = {
        convert: { nav: $('nav-convert'), panel: $('view-convert') },
        history: { nav: $('nav-history'), panel: $('view-history') },
        settings: { nav: $('nav-settings'), panel: $('view-settings') },
    };

    function switchView(name) {
        for (const [key, pair] of Object.entries(views)) {
            const active = key === name;
            pair.nav.classList.toggle('active', active);
            pair.nav.setAttribute('aria-selected', String(active));
            pair.panel.classList.toggle('active', active);
        }
        if (name === 'history') renderHistory();
        if (name === 'settings') {
            loadSettings();
            loadOcrModelsStatus();
        }
    }

    views.convert.nav.addEventListener('click', () => switchView('convert'));
    views.history.nav.addEventListener('click', () => switchView('history'));
    views.settings.nav.addEventListener('click', () => switchView('settings'));
    $('link-open-roots').addEventListener('click', () => switchView('settings'));

    // ---- Status & capabilities ----
    async function loadStatus() {
        try {
            const data = await (await api('/api/status')).json();
            if (data.status === 'online') {
                $('backend-status').textContent = 'Ready on this computer';
                $('status-dot').classList.add('online');
            }
            if (Array.isArray(data.supported_extensions) && data.supported_extensions.length) {
                state.supportedExtensions = data.supported_extensions;
                $('file-input').setAttribute('accept', data.supported_extensions.join(','));
                const hasImages = data.supported_extensions.some(ext => ['.tif', '.tiff', '.jpg', '.png'].includes(ext));
                $('supported-formats-text').textContent = hasImages
                    ? 'PDF, Word (.docx), Images (TIFF, JPG, PNG), Email (.msg, .eml), eBook, and Text'
                    : 'PDF, Word (.docx), Email (.msg, .eml), eBook (.epub, .mobi), and Text';
            }
            if (data.features) state.features = data.features;
            if (state.features.show_in_explorer && $('input-roots')) {
                $('input-roots').placeholder = 'S:\\Clients\\CaseFiles\n\\\\server\\share\\Records';
            }
            state.systemMemoryGb = data.system_memory_gb || null;
            state.lowMemoryMachine = Boolean(data.low_memory_machine);
            if (data.version) {
                $('about-version').textContent = 'Version ' + data.version;
            }
        } catch {
            $('backend-status').textContent = 'Server offline';
            $('status-dot').classList.remove('online');
        }
    }

    async function loadAbout() {
        try {
            const data = await (await api('/api/about')).json();
            if (data.version) $('about-version').textContent = 'Version ' + data.version;
            if (Array.isArray(data.licences)) {
                const list = $('about-licences');
                list.replaceChildren();
                for (const item of data.licences) {
                    const li = document.createElement('li');
                    const strong = document.createElement('strong');
                    strong.textContent = item.name;
                    li.appendChild(strong);
                    li.appendChild(document.createTextNode(` (${item.licence}) — ${item.note}`));
                    list.appendChild(li);
                }
            }
        } catch { /* defaults already rendered */ }
    }

    // ---- Presets & Advanced Drawer ----
    const presetFast = $('preset-fast');
    const presetAccurate = $('preset-accurate');
    const optForceOcr = $('opt-force-ocr');
    const optKeepPleading = $('opt-keep-pleading');
    const optStripRunning = $('opt-strip-running');
    const optLowMemory = $('opt-low-memory');
    const optLocalAi = $('opt-local-ai');
    const splitPagesInput = $('split-pages');
    const pageStartInput = $('page-start');
    const pageEndInput = $('page-end');
    const outputFormatSelect = $('output-format');

    function setPreset(name) {
        state.preset = name === 'accurate' ? 'accurate' : 'fast';
        const isAcc = state.preset === 'accurate';
        presetFast.classList.toggle('active', !isAcc);
        presetFast.setAttribute('aria-pressed', String(!isAcc));
        presetAccurate.classList.toggle('active', isAcc);
        presetAccurate.setAttribute('aria-pressed', String(isAcc));
        optForceOcr.checked = isAcc;
        updateAdvancedSummary();
    }

    presetFast.addEventListener('click', () => setPreset('fast'));
    presetAccurate.addEventListener('click', () => setPreset('accurate'));
    optForceOcr.addEventListener('change', () => setPreset(optForceOcr.checked ? 'accurate' : 'fast'));

    function updateAdvancedSummary() {
        const parts = [];
        if (outputFormatSelect.value !== 'markdown') parts.push(outputFormatSelect.value.toUpperCase());
        const splitVal = Number(splitPagesInput.value || 0);
        if (splitVal > 0) parts.push(`${splitVal} pg/vol`);
        if (pageStartInput.value || pageEndInput.value) {
            parts.push(`pp. ${pageStartInput.value || 1}–${pageEndInput.value || '…'}`);
        }
        if (optKeepPleading.checked) parts.push('Keep line numbers');
        if (optStripRunning.checked) parts.push('Strip repeated margins');
        if (optLowMemory.checked) parts.push('Low memory');
        if (optLocalAi.checked) parts.push('Local AI');
        $('advanced-summary').textContent = parts.join(' · ');
        $('destination-note').textContent = optLocalAi.checked && state.config && state.config.local_model
            ? `Local AI (${state.config.local_model}) on this computer`
            : 'Runs 100% locally on this computer';
    }

    [outputFormatSelect, splitPagesInput, pageStartInput, pageEndInput, optKeepPleading, optStripRunning, optLowMemory, optLocalAi].forEach(el => {
        el.addEventListener('change', updateAdvancedSummary);
        el.addEventListener('input', updateAdvancedSummary);
    });

    document.querySelectorAll('.chip-btn[data-split]').forEach(btn => {
        btn.addEventListener('click', () => {
            splitPagesInput.value = btn.getAttribute('data-split');
            updateAdvancedSummary();
        });
    });

    const advToggle = $('btn-advanced-toggle');
    const advDrawer = $('advanced-drawer');
    advToggle.addEventListener('click', () => {
        const expanded = advToggle.getAttribute('aria-expanded') === 'true';
        advToggle.setAttribute('aria-expanded', String(!expanded));
        advDrawer.classList.toggle('hidden', expanded);
    });

    function syncLocalAiAvailability() {
        const cfg = state.config;
        const ready = Boolean(cfg && cfg.local_model && cfg.local_acknowledged);
        optLocalAi.disabled = !ready;
        if (!ready) optLocalAi.checked = false;
        $('local-ai-status-text').textContent = ready
            ? `Will use local model "${cfg.local_model}" at ${cfg.local_base_url}.`
            : 'Configure and confirm a loopback local model in Settings to enable optional AI formatting.';
        updateAdvancedSummary();
    }

    // ---- Drop zone, file & folder selection, and Preflight ----
    const dropZone = $('drop-zone');
    const fileInput = $('file-input');
    const folderInput = $('folder-input');
    const localPathInput = $('local-path');

    $('btn-choose-files').addEventListener('click', () => fileInput.click());
    $('btn-choose-folder').addEventListener('click', () => folderInput.click());

    ['dragenter', 'dragover', 'dragleave', 'drop'].forEach(ev => {
        dropZone.addEventListener(ev, e => { e.preventDefault(); e.stopPropagation(); });
    });
    ['dragenter', 'dragover'].forEach(ev => {
        dropZone.addEventListener(ev, () => dropZone.classList.add('dragover'));
    });
    ['dragleave', 'drop'].forEach(ev => {
        dropZone.addEventListener(ev, () => dropZone.classList.remove('dragover'));
    });

    dropZone.addEventListener('drop', async e => {
        const files = await collectDroppedFiles(e.dataTransfer);
        stageDroppedFiles(files);
    });

    fileInput.addEventListener('change', () => {
        stageDroppedFiles([...(fileInput.files || [])]);
        fileInput.value = '';
    });

    folderInput.addEventListener('change', () => {
        const files = [...(folderInput.files || [])].filter(f => !f.name.startsWith('._') && f.name !== '.DS_Store');
        stageDroppedFiles(files);
        folderInput.value = '';
    });

    function filterSupportedFiles(files) {
        const exts = new Set(state.supportedExtensions.map(e => e.toLowerCase()));
        return files.filter(f => {
            const name = f.name || '';
            const dot = name.lastIndexOf('.');
            return dot !== -1 && exts.has(name.slice(dot).toLowerCase());
        });
    }

    async function stageDroppedFiles(rawFiles) {
        const supported = filterSupportedFiles(rawFiles);
        if (!supported.length) {
            showToast('No supported documents found in your selection.');
            return;
        }
        state.stagedFiles = supported;
        state.stagedPath = null;
        state.stagedIsFolder = false;
        showPreflightLoading(
            supported.length === 1 ? supported[0].name : `${supported.length} documents selected`,
            supported.length === 1 ? 'Inspecting document…' : `Inspecting ${supported[0].name} and staging batch…`
        );
        $('preflight-count').textContent = supported.length === 1
            ? '1 file ready'
            : `${supported.length} files queued (will convert one at a time)`;

        const firstPaged = supported.find(f => isPagedFilename(f.name)) || supported[0];
        const fd = new FormData();
        fd.append('file', firstPaged);
        try {
            const info = await (await api('/api/inspect', { method: 'POST', body: fd })).json();
            renderPreflightInfo(info, supported.length);
        } catch (err) {
            $('preflight-skeleton').classList.add('hidden');
            $('preflight-meta').textContent = plainEnglishError(err.message);
        }
    }

    async function inspectLocalPath() {
        const path = localPathInput.value.trim();
        if (!path) {
            showToast('Paste or enter a file or folder path from your allowed folders.');
            localPathInput.focus();
            return;
        }
        state.stagedFiles = [];
        state.stagedPath = path;
        state.stagedIsFolder = false;
        showPreflightLoading(path.split(/[\\/]/).pop() || path, 'Inspecting on this computer…');
        try {
            const info = await (await api('/api/inspect', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ path }),
            })).json();
            state.stagedIsFolder = Boolean(info.is_folder);
            renderPreflightInfo(info, info.is_folder ? info.file_count : 1);
        } catch (err) {
            state.stagedPath = null;
            $('preflight-card').classList.add('hidden');
            showToast(plainEnglishError(err.message));
        }
    }

    $('btn-inspect-path').addEventListener('click', inspectLocalPath);
    $('btn-convert-path').addEventListener('click', async () => {
        const path = localPathInput.value.trim();
        if (!path) {
            showToast('Enter a file or folder path inside an allowed folder.');
            localPathInput.focus();
            return;
        }
        if (state.stagedPath !== path) {
            await inspectLocalPath();
            if (!state.stagedPath) return;
        }
        startStagedConversion();
    });

    const PAGED_EXTENSIONS = new Set(['.pdf', '.tif', '.tiff', '.jpg', '.jpeg', '.png']);
    function isPagedFilename(name) {
        const lower = String(name || '').toLowerCase();
        const dot = lower.lastIndexOf('.');
        return dot >= 0 && PAGED_EXTENSIONS.has(lower.slice(dot));
    }

    let preflight = null;
    function refreshPreflightEstimate() {
        if (preflight) renderPreflightInfo(preflight.info, preflight.fileCount);
    }
    optLowMemory.addEventListener('change', refreshPreflightEstimate);

    function showPreflightLoading(title, subtitle) {
        preflight = null;
        $('preflight-card').classList.remove('hidden');
        $('preflight-title').textContent = title;
        $('preflight-meta').textContent = subtitle;
        $('preflight-type-pill').textContent = '';
        $('preflight-type-pill').className = 'pill hidden';
        $('preflight-skeleton').classList.remove('hidden');
        $('preflight-volume-advice').classList.add('hidden');
        $('preflight-memory-advice').classList.add('hidden');
    }

    function renderPreflightInfo(info, fileCount) {
        preflight = { info, fileCount };
        $('preflight-skeleton').classList.add('hidden');
        const pill = $('preflight-type-pill');
        if (info.is_folder) {
            $('preflight-title').textContent = `Folder: ${info.name}`;
            pill.textContent = `${info.file_count} document${info.file_count === 1 ? '' : 's'}`;
            pill.className = 'pill running';
            const sizePart = info.total_size_mb != null ? `${info.total_size_mb} MB total` : '';
            const samplePart = info.sample_files && info.sample_files.length
                ? 'Includes ' + info.sample_files.slice(0, 3).join(', ') + (info.file_count > 3 ? '…' : '')
                : '';
            $('preflight-meta').textContent = [sizePart, samplePart].filter(Boolean).join(' · ');
            $('preflight-count').textContent = info.truncated
                ? `First ${info.file_count} supported files will be queued`
                : `${info.file_count} file${info.file_count === 1 ? '' : 's'} ready (no upload copy)`;
            return;
        }

        const typeLabels = {
            digital: { text: 'Digital text', cls: 'pill done' },
            scanned: { text: 'Scanned PDF', cls: 'pill review' },
            mixed: { text: 'Mixed digital & scanned', cls: 'pill review' },
            non_pdf: { text: 'Document', cls: 'pill' },
        };
        const t = typeLabels[info.looks_like] || typeLabels.non_pdf;
        pill.textContent = t.text;
        pill.className = t.cls;

        const metaParts = [];
        if (info.pages) {
            metaParts.push(`${info.pages.toLocaleString()} page${info.pages === 1 ? '' : 's'}`);
            if (info.scanned_pages > 0) metaParts.push(`${info.scanned_pages.toLocaleString()} scanned`);
            const estimate = optLowMemory.checked && info.low_memory_estimate || info;
            if (estimate.est_seconds != null) {
                metaParts.push(`Est. ~${formatDuration(Math.max(1, estimate.est_seconds))}`);
                if (estimate.workers) metaParts.push(`${estimate.workers} worker${estimate.workers === 1 ? '' : 's'}`);
            }
        }
        if (info.size_mb != null) metaParts.push(`${info.size_mb} MB`);
        if (info.encrypted) metaParts.push('Password-protected (unlock before converting)');
        if (info.over_limit) metaParts.push('Exceeds default page limit');
        $('preflight-meta').textContent = metaParts.join(' · ') || 'Ready to convert locally.';
        $('preflight-count').textContent = fileCount > 1
            ? `${fileCount} files ready (previewed ${info.name})`
            : (state.stagedPath ? 'Direct local read (no upload copy)' : '1 file ready');

        if (info.recommended_split_pages) {
            $('preflight-volume-text').textContent =
                `Large record (${info.pages.toLocaleString()} pages) — splitting into ${info.recommended_split_pages}-page volumes makes it much easier to read and share.`;
            $('preflight-volume-advice').classList.remove('hidden');
        }
        if (info.memory_advice) {
            $('preflight-memory-text').textContent = info.memory_advice;
            $('preflight-memory-advice').classList.remove('hidden');
        }
    }

    $('btn-apply-split').addEventListener('click', () => {
        splitPagesInput.value = '500';
        updateAdvancedSummary();
        showToast('Set to 500 pages per volume.');
    });

    $('btn-apply-low-mem').addEventListener('click', () => {
        optLowMemory.checked = true;
        refreshPreflightEstimate();
        updateAdvancedSummary();
        showToast('Enabled "Use less memory" (fewer workers at once).');
    });

    function clearStaged() {
        state.stagedFiles = [];
        state.stagedPath = null;
        state.stagedIsFolder = false;
        $('preflight-card').classList.add('hidden');
    }

    $('btn-clear-staged').addEventListener('click', clearStaged);
    $('btn-start-conversion').addEventListener('click', startStagedConversion);

    async function startStagedConversion() {
        if (state.stagedPath) {
            const path = state.stagedPath;
            const isFolder = state.stagedIsFolder;
            clearStaged();
            if (isFolder) {
                await submitFolderPath(path);
            } else {
                await submitOne({ name: path.split(/[\\/]/).pop() || path }, path);
            }
            return;
        }
        if (!state.stagedFiles.length) return;
        const files = [...state.stagedFiles];
        clearStaged();
        for (const file of files) {
            await submitOne(file, null);
        }
    }

    function buildConvertFormData(file, localPath) {
        const fd = new FormData();
        if (localPath) fd.append('path', localPath);
        else fd.append('file', file);
        fd.append('preset', state.preset);
        fd.append('output_format', outputFormatSelect.value || 'markdown');
        if (optKeepPleading.checked) fd.append('keep_pleading_numbers', 'true');
        if (optStripRunning.checked) fd.append('strip_repeated_headers_footers', 'true');
        if (optLowMemory.checked) fd.append('low_memory', 'true');
        const splitVal = Number(splitPagesInput.value || 0);
        if (splitVal > 0 && isPagedFilename(file.name) && !optLocalAi.checked) {
            fd.append('split_pages', String(Math.floor(splitVal)));
        }
        if (pageStartInput.value.trim() && pageEndInput.value.trim() && isPagedFilename(file.name) && !optLocalAi.checked) {
            fd.append('page_start', pageStartInput.value.trim());
            fd.append('page_end', pageEndInput.value.trim());
        }
        if (optLocalAi.checked && state.config && state.config.local_model && state.config.local_acknowledged) {
            fd.append('use_ai', 'true');
            fd.append('provider', 'local');
            fd.append('model', state.config.local_model);
            if (state.preset === 'accurate' && state.config.local_vision && file.name.toLowerCase().endsWith('.pdf')) {
                fd.append('use_ocr', 'true');
                fd.append('vision_model', state.config.local_model);
            }
        }
        return fd;
    }

    async function submitOne(file, localPath) {
        const fd = buildConvertFormData(file, localPath);
        try {
            const data = await (await api('/api/convert', { method: 'POST', body: fd })).json();
            const jobId = data.job_id;
            state.jobs.set(jobId, {
                job_id: jobId,
                status: 'queued',
                input_name: file.name,
                filename: file.name.replace(/\.[^.]+$/, '') + '.md',
                percent: 0,
                current: 0,
                total: 1,
                started_at: Date.now() / 1000,
                message: 'Queued…',
            });
            if (!state.sessionJobIds.includes(jobId)) state.sessionJobIds.unshift(jobId);
            renderQueue();
            schedulePoll(jobId, 200);
        } catch (err) {
            showToast(plainEnglishError(err.message));
        }
    }

    async function submitFolderPath(folderPath) {
        const payload = {
            path: folderPath,
            preset: state.preset,
            output_format: outputFormatSelect.value || 'markdown',
            keep_pleading_numbers: optKeepPleading.checked,
            strip_repeated_headers_footers: optStripRunning.checked,
            low_memory: optLowMemory.checked,
            split_pages: Number(splitPagesInput.value || 0) || 0,
            recursive: true,
        };
        try {
            const data = await (await api('/api/convert-folder', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify(payload),
            })).json();
            for (const item of data.jobs || []) {
                state.jobs.set(item.job_id, {
                    job_id: item.job_id,
                    status: 'queued',
                    input_name: item.filename,
                    filename: item.filename.replace(/\.[^.]+$/, '') + '.md',
                    percent: 0,
                    current: 0,
                    total: 1,
                    started_at: Date.now() / 1000,
                    message: 'Queued…',
                });
                if (!state.sessionJobIds.includes(item.job_id)) state.sessionJobIds.unshift(item.job_id);
                schedulePoll(item.job_id, 300);
            }
            renderQueue();
            showToast(`Queued ${data.total} file${data.total === 1 ? '' : 's'} from ${data.folder}.`);
        } catch (err) {
            showToast(plainEnglishError(err.message));
        }
    }

    // ---- Job Polling ----
    function schedulePoll(jobId, delayMs = 650) {
        if (state.pollTimers.has(jobId)) clearTimeout(state.pollTimers.get(jobId));
        const id = setTimeout(() => pollJob(jobId), delayMs);
        state.pollTimers.set(jobId, id);
    }

    async function pollJob(jobId) {
        state.pollTimers.delete(jobId);
        try {
            const job = await (await api('/api/convert/status/' + encodeURIComponent(jobId))).json();
            state.jobs.set(jobId, job);
            renderQueue();
            if ($('view-history').classList.contains('active')) renderHistory();
            if (job.status === 'queued' || job.status === 'running') {
                schedulePoll(jobId, 650);
            }
        } catch {
            // Stop polling if deleted or server offline
        }
    }

    async function loadExistingJobs() {
        try {
            const jobs = await (await api('/api/jobs')).json();
            for (const job of jobs) {
                state.jobs.set(job.job_id, job);
                if (job.status === 'queued' || job.status === 'running') {
                    if (!state.sessionJobIds.includes(job.job_id)) state.sessionJobIds.unshift(job.job_id);
                    schedulePoll(job.job_id, 400);
                }
            }
            updateBadges();
            renderQueue();
            renderHistory();
        } catch { /* ignore on boot */ }
    }

    function updateBadges() {
        const all = [...state.jobs.values()];
        const active = all.filter(j => j.status === 'queued' || j.status === 'running').length;
        const qBadge = $('nav-queue-badge');
        qBadge.textContent = String(active);
        qBadge.classList.toggle('hidden', active === 0);

        const hBadge = $('nav-history-badge');
        hBadge.textContent = String(all.length);
        hBadge.classList.toggle('hidden', all.length === 0);
    }

    // ---- Job Card Rendering ----
    function buildJobCard(job) {
        const card = document.createElement('article');
        const st = deriveJobStatus(job);
        card.className = `job-card ${st.key}`;
        card.dataset.jobId = job.job_id;

        const top = document.createElement('div');
        top.className = 'job-top';

        const titleWrap = document.createElement('div');
        titleWrap.className = 'job-title-wrap';
        const nameEl = document.createElement('span');
        nameEl.className = 'job-name';
        nameEl.textContent = job.input_name || job.filename || 'Document';
        nameEl.title = nameEl.textContent;
        const pill = document.createElement('span');
        pill.className = `pill ${st.key}`;
        pill.textContent = st.label;
        titleWrap.appendChild(nameEl);
        titleWrap.appendChild(pill);

        const actions = document.createElement('div');
        actions.className = 'job-actions';

        if (job.status === 'queued' || job.status === 'running') {
            const cancelBtn = document.createElement('button');
            cancelBtn.type = 'button';
            cancelBtn.className = 'btn btn-secondary btn-sm';
            cancelBtn.textContent = 'Cancel';
            cancelBtn.addEventListener('click', () => cancelJob(job.job_id, cancelBtn));
            actions.appendChild(cancelBtn);
        } else if (job.status === 'done' || job.status === 'partial') {
            const reviewBtn = document.createElement('button');
            reviewBtn.type = 'button';
            reviewBtn.className = 'btn btn-secondary btn-sm';
            reviewBtn.textContent = (job.needs_review_count || 0) > 0
                ? `Review (${job.needs_review_count})`
                : 'Review';
            reviewBtn.addEventListener('click', () => openReviewModal(job.job_id, (job.needs_review_count || 0) > 0));
            actions.appendChild(reviewBtn);

            const copyBtn = document.createElement('button');
            copyBtn.type = 'button';
            copyBtn.className = 'btn btn-secondary btn-sm';
            copyBtn.textContent = 'Copy Markdown';
            copyBtn.addEventListener('click', () => copyJobMarkdown(job.job_id));
            actions.appendChild(copyBtn);

            if (state.features.reveal_in_finder || state.features.show_in_explorer) {
                const finderBtn = document.createElement('button');
                finderBtn.type = 'button';
                finderBtn.className = 'btn btn-secondary btn-sm';
                finderBtn.textContent = state.features.show_in_explorer ? 'Show in Explorer' : 'Open in Finder';
                finderBtn.addEventListener('click', () => revealJobInFinder(job.job_id));
                actions.appendChild(finderBtn);
            }

            const dlBtn = document.createElement('button');
            dlBtn.type = 'button';
            dlBtn.className = 'btn btn-primary btn-sm';
            const fmt = job.output_format && job.output_format !== 'markdown' ? ` (${job.output_format.toUpperCase()})` : '';
            dlBtn.textContent = job.status === 'partial' ? 'Download .partial.md' : 'Download' + fmt;
            dlBtn.addEventListener('click', () => downloadJob(job));
            actions.appendChild(dlBtn);

            if (job.volumes && job.volumes.length) {
                const volBtn = document.createElement('button');
                volBtn.type = 'button';
                volBtn.className = 'btn btn-secondary btn-sm';
                volBtn.textContent = 'Volumes (.zip)';
                volBtn.addEventListener('click', () => downloadJob(job, 'volumes'));
                actions.appendChild(volBtn);
            }

            const delBtn = document.createElement('button');
            delBtn.type = 'button';
            delBtn.className = 'btn btn-ghost btn-sm';
            delBtn.textContent = 'Delete';
            delBtn.addEventListener('click', () => deleteJob(job.job_id));
            actions.appendChild(delBtn);
        } else {
            // Error / paused
            if (job.resumable && job.pages) {
                const resumeBtn = document.createElement('button');
                resumeBtn.type = 'button';
                resumeBtn.className = 'btn btn-primary btn-sm';
                resumeBtn.textContent = 'Resume';
                resumeBtn.addEventListener('click', () => resumeJob(job.job_id, resumeBtn));
                actions.appendChild(resumeBtn);
            }
            if (job.record_invalid && job.verified_output_available) {
                const reviewBtn = document.createElement('button');
                reviewBtn.type = 'button';
                reviewBtn.className = 'btn btn-secondary btn-sm';
                reviewBtn.textContent = 'Review';
                reviewBtn.addEventListener('click', () => openReviewModal(job.job_id, false));
                actions.appendChild(reviewBtn);

                const revDlBtn = document.createElement('button');
                revDlBtn.type = 'button';
                revDlBtn.className = 'btn btn-secondary btn-sm';
                revDlBtn.textContent = 'Download (.partial.md)';
                revDlBtn.addEventListener('click', () => downloadJob(job, 'review'));
                actions.appendChild(revDlBtn);
            } else if (job.unverified) {
                const revDlBtn = document.createElement('button');
                revDlBtn.type = 'button';
                revDlBtn.className = 'btn btn-secondary btn-sm';
                revDlBtn.textContent = 'Download for review';
                revDlBtn.addEventListener('click', () => downloadJob(job, 'review'));
                actions.appendChild(revDlBtn);
            }
            const delBtn = document.createElement('button');
            delBtn.type = 'button';
            delBtn.className = 'btn btn-ghost btn-sm';
            delBtn.textContent = 'Delete';
            delBtn.addEventListener('click', () => deleteJob(job.job_id));
            actions.appendChild(delBtn);
        }

        top.appendChild(titleWrap);
        top.appendChild(actions);
        card.appendChild(top);

        // Progress bar for active/done/partial
        if (job.status !== 'error') {
            const track = document.createElement('div');
            track.className = 'progress-track';
            const fill = document.createElement('div');
            fill.className = 'progress-fill';
            fill.style.width = `${Math.max(0, Math.min(100, job.percent || 0))}%`;
            track.appendChild(fill);
            card.appendChild(track);
        }

        // Metadata line: pages done / total, elapsed, ETA, accounting
        const meta = document.createElement('div');
        meta.className = 'job-meta';
        const items = [];
        if (job.status === 'running' || job.status === 'queued') {
            if (job.total && job.total > 1) {
                items.push(`Page ${job.current || 0} of ${job.total}`);
            }
            items.push(`${job.percent || 0}%`);
            if (job.started_at) {
                const elapsed = Math.max(0, (Date.now() / 1000) - job.started_at);
                items.push(`${formatDuration(elapsed)} elapsed`);
                if (job.percent > 5 && job.percent < 100 && elapsed >= 1) {
                    const remaining = (elapsed / job.percent) * (100 - job.percent);
                    items.push(`~${formatDuration(remaining)} remaining`);
                }
            }
            if (job.message) items.push(job.message);
        } else if (job.status === 'done' || job.status === 'partial') {
            if (job.accounting) items.push(job.accounting);
            if (job.elapsed_s != null) items.push(`Finished in ${formatDuration(job.elapsed_s)}`);
            if (job.updated_at) items.push(new Date(job.updated_at * 1000).toLocaleString());
        } else if (job.updated_at) {
            items.push(new Date(job.updated_at * 1000).toLocaleString());
        }
        for (const text of items) {
            const span = document.createElement('span');
            span.textContent = text;
            meta.appendChild(span);
        }
        card.appendChild(meta);

        // Hidden-text / failed-redaction warning strip
        if (job.screen_findings && job.screen_findings.warning_count > 0) {
            const warn = document.createElement('div');
            warn.className = 'job-warning-box';
            const summary = job.screen_findings.summary || {};
            const hasFailedRedaction = Boolean(summary.POSSIBLE_FAILED_REDACTION && summary.POSSIBLE_FAILED_REDACTION.length);
            const span = document.createElement('span');
            span.textContent = hasFailedRedaction
                ? `Warning: Possible failed redaction on page(s) ${summary.POSSIBLE_FAILED_REDACTION.join(', ')}. Inspect before sharing.`
                : `Hidden text detected (${job.screen_findings.warning_count} finding${job.screen_findings.warning_count === 1 ? '' : 's'}).`;
            const openBtn = document.createElement('button');
            openBtn.type = 'button';
            openBtn.className = 'btn btn-secondary btn-xs';
            openBtn.textContent = 'Inspect';
            openBtn.addEventListener('click', () => openReviewModal(job.job_id, true));
            warn.appendChild(span);
            warn.appendChild(openBtn);
            card.appendChild(warn);
        }

        // Plain-English error banner
        if (job.status === 'error' && job.error) {
            const errBox = document.createElement('div');
            errBox.className = 'job-error-box';
            errBox.textContent = plainEnglishError(job.error, job);
            card.appendChild(errBox);
        }

        return card;
    }

    function renderQueue() {
        updateBadges();
        const container = $('queue-list');
        const empty = $('queue-empty');
        const jobs = state.sessionJobIds.map(id => state.jobs.get(id)).filter(Boolean);
        container.replaceChildren();
        for (const job of jobs) container.appendChild(buildJobCard(job));
        empty.classList.toggle('hidden', jobs.length > 0);

        const running = jobs.filter(j => j.status === 'running').length;
        const queued = jobs.filter(j => j.status === 'queued').length;
        const done = jobs.filter(j => j.status === 'done' || j.status === 'partial').length;
        if (!jobs.length) {
            $('queue-summary').textContent = 'No active conversions';
        } else {
            const parts = [`${jobs.length} file${jobs.length === 1 ? '' : 's'}`];
            if (running) parts.push(`${running} running`);
            if (queued) parts.push(`${queued} queued`);
            if (done) parts.push(`${done} ready`);
            $('queue-summary').textContent = parts.join(' · ');
        }
        $('btn-download-all-zip').classList.toggle('hidden', done === 0);
    }

    function renderHistory() {
        updateBadges();
        const container = $('history-list');
        const empty = $('history-empty');
        const q = state.historyQuery.trim().toLowerCase();
        const jobs = [...state.jobs.values()]
            .sort((a, b) => (b.updated_at || 0) - (a.updated_at || 0))
            .filter(job => {
                if (q && !(job.input_name || job.filename || '').toLowerCase().includes(q)) return false;
                if (state.historyFilter === 'done') return job.status === 'done';
                if (state.historyFilter === 'review') {
                    return job.status === 'partial' || (job.needs_review_count || 0) > 0
                        || Boolean(job.screen_findings && job.screen_findings.warning_count > 0);
                }
                if (state.historyFilter === 'failed') return job.status === 'error';
                return true;
            });
        container.replaceChildren();
        for (const job of jobs) container.appendChild(buildJobCard(job));
        empty.classList.toggle('hidden', jobs.length > 0);
    }

    $('history-search').addEventListener('input', e => {
        state.historyQuery = e.target.value;
        renderHistory();
    });

    document.querySelectorAll('#view-history .filter-pill').forEach(btn => {
        btn.addEventListener('click', () => {
            state.historyFilter = btn.getAttribute('data-filter') || 'all';
            document.querySelectorAll('#view-history .filter-pill').forEach(b => b.classList.toggle('active', b === btn));
            renderHistory();
        });
    });

    // ---- Job Actions ----
    async function cancelJob(jobId, btn) {
        if (btn) btn.disabled = true;
        try {
            await api('/api/jobs/' + encodeURIComponent(jobId) + '/cancel', { method: 'POST' });
            showToast('Cancelling conversion…');
            schedulePoll(jobId, 250);
        } catch (err) {
            if (btn) btn.disabled = false;
            showToast(plainEnglishError(err.message));
        }
    }

    async function resumeJob(jobId, btn) {
        if (btn) btn.disabled = true;
        try {
            await api('/api/jobs/' + encodeURIComponent(jobId) + '/resume', { method: 'POST' });
            const existing = state.jobs.get(jobId) || { job_id: jobId };
            existing.status = 'queued';
            existing.error = null;
            existing.started_at = Date.now() / 1000;
            state.jobs.set(jobId, existing);
            if (!state.sessionJobIds.includes(jobId)) state.sessionJobIds.unshift(jobId);
            renderQueue();
            renderHistory();
            schedulePoll(jobId, 250);
            showToast('Resuming from saved pages…');
        } catch (err) {
            if (btn) btn.disabled = false;
            showToast(plainEnglishError(err.message));
        }
    }

    async function deleteJob(jobId) {
        if (!confirm('Permanently delete this job and its saved files from this computer?')) return;
        try {
            await api('/api/jobs/' + encodeURIComponent(jobId), { method: 'DELETE' });
            state.jobs.delete(jobId);
            state.sessionJobIds = state.sessionJobIds.filter(id => id !== jobId);
            renderQueue();
            renderHistory();
            showToast('Job deleted.');
        } catch (err) {
            showToast(plainEnglishError(err.message));
        }
    }

    $('btn-delete-all-jobs').addEventListener('click', async () => {
        if (!confirm('Permanently delete all finished jobs and saved outputs?')) return;
        try {
            const res = await (await api('/api/jobs', { method: 'DELETE' })).json();
            for (const id of res.deleted || []) {
                state.jobs.delete(id);
                state.sessionJobIds = state.sessionJobIds.filter(x => x !== id);
            }
            renderQueue();
            renderHistory();
            showToast(`Deleted ${(res.deleted || []).length} finished job(s).`);
        } catch (err) {
            showToast(plainEnglishError(err.message));
        }
    });

    async function copyJobMarkdown(jobId) {
        try {
            const text = await (await api('/api/download?job_id=' + encodeURIComponent(jobId))).text();
            await navigator.clipboard.writeText(text);
            showToast('Markdown copied to clipboard.');
        } catch (err) {
            showToast(plainEnglishError(err.message));
        }
    }

    function triggerBlobDownload(blob, filename) {
        const url = URL.createObjectURL(blob);
        const a = document.createElement('a');
        a.href = url;
        a.download = filename;
        a.style.display = 'none';
        if (document.body && typeof document.body.appendChild === 'function') {
            document.body.appendChild(a);
        }
        a.click();
        if (typeof a.remove === 'function') a.remove();
        // Keep the blob URL alive long enough for a native macOS NSSavePanel.
        setTimeout(() => URL.revokeObjectURL(url), 300000);
    }

    async function downloadJob(job, mode = 'default') {
        try {
            let url = '/api/download?job_id=' + encodeURIComponent(job.job_id);
            let name = job.download_name || job.filename || 'document.md';
            if (mode === 'volumes') {
                url += '&part=volumes';
                name = job.volumes_name || name.replace(/\.md$/, '') + '.volumes.zip';
            } else if (mode === 'review') {
                url += '&review=1';
                name = job.download_name || name.replace(/\.md$/, '') + '.partial.md';
            } else if (job.output_format && job.output_format !== 'markdown') {
                url += '&format=' + encodeURIComponent(job.output_format);
                const ext = { txt: '.txt', docx: '.docx' }[job.output_format] || '.md';
                name = name.replace(/\.md$/, '') + ext;
            }
            const blob = await (await api(url)).blob();
            triggerBlobDownload(blob, name);
        } catch (err) {
            showToast(plainEnglishError(err.message));
        }
    }

    const dismissMissingBtn = $('btn-dismiss-missing');
    if (dismissMissingBtn) {
        dismissMissingBtn.addEventListener('click', () => {
            $('queue-missing-banner').classList.add('hidden');
        });
    }

    $('btn-download-all-zip').addEventListener('click', async () => {
        const ids = state.sessionJobIds.filter(id => {
            const j = state.jobs.get(id);
            return j && (j.status === 'done' || j.status === 'partial');
        });
        if (!ids.length) return;
        try {
            const resp = await api('/api/jobs/download-zip', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ job_ids: ids }),
            });
            const missingCount = Number((resp.headers && resp.headers.get && resp.headers.get('X-Doc2Md-Missing-Count')) || 0);
            const missingRaw = (resp.headers && resp.headers.get && resp.headers.get('X-Doc2Md-Missing-Files')) || '';
            const blob = await resp.blob();
            triggerBlobDownload(blob, 'doc2md-converted.zip');
            const banner = $('queue-missing-banner');
            if (missingCount > 0) {
                let names = '';
                try { names = decodeURIComponent(missingRaw); } catch { names = missingRaw; }
                const msg = `${missingCount} file${missingCount === 1 ? '' : 's'} could not be verified and ${missingCount === 1 ? 'was' : 'were'} left out of the zip (see MISSING.txt inside the archive)` + (names ? `: ${names}` : '.');
                $('queue-missing-text').textContent = msg;
                banner.classList.remove('hidden');
                showToast(msg);
            } else if (banner) {
                banner.classList.add('hidden');
            }
        } catch (err) {
            showToast(plainEnglishError(err.message));
        }
    });

    async function revealJobInFinder(jobId) {
        try {
            await api('/api/reveal', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ job_id: jobId }),
            });
            showToast(state.features.show_in_explorer ? 'Shown in Explorer.' : 'Opened in Finder.');
        } catch (err) {
            showToast(plainEnglishError(err.message));
        }
    }

    // ---- Side-by-Side Review Modal (memory-light: streamed pages + capped LRU caches) ----
    function clearReviewCaches() {
        for (const url of state.review.imageCache.values()) {
            URL.revokeObjectURL(url);
        }
        state.review.imageCache.clear();
        state.review.mdCache.clear();
        $('review-page-img').removeAttribute('src');
    }

    function closeReviewModal() {
        state.review.revision += 1;
        state.review.open = false;
        state.review.jobId = null;
        state.review.meta = null;
        state.review.pagePayload = null;
        clearReviewCaches();
        $('review-modal').classList.add('hidden');
    }

    $('btn-review-close').addEventListener('click', closeReviewModal);
    $('review-modal').addEventListener('click', e => {
        if (e.target === $('review-modal')) closeReviewModal();
    });

    function refreshReviewHeader(jobId) {
        const meta = state.review.meta;
        if (!meta || state.review.jobId !== jobId) return;
        const job = state.jobs.get(jobId) || {};
        const details = meta.page_details || job.page_details || [];
        const needsCount = details.filter(p => p.needs_review).length;
        const statusInput = {
            ...job,
            status: meta.status || job.status,
            needs_review_count: needsCount,
            screen_findings: meta.screen_findings !== undefined ? meta.screen_findings : job.screen_findings,
        };
        const st = deriveJobStatus(statusInput);
        const pill = $('review-status-pill');
        pill.textContent = st.label;
        pill.className = 'pill ' + st.key;
        const summary = meta.trust_summary || job.trust_summary;
        const accounting = [meta.accounting || job.accounting];
        if (summary?.lost_chars) accounting.push(`${summary.lost_chars.toLocaleString()} missing characters`);
        if (summary?.pleading_numbers_removed) accounting.push(`${summary.pleading_numbers_removed} line numbers removed`);
        if (summary?.running_lines_removed) accounting.push(`${summary.running_lines_removed} margin lines removed`);
        if (summary?.first_bates) {
            const formatRange = ({ first_bates: first, last_bates: last }) =>
                last && last !== first ? `${first} – ${last}` : first;
            const range = summary.bates_ranges?.length > 1
                ? summary.bates_ranges.map(r => `${formatRange(r)} (${r.pages_with_bates} pages)`).join(', ')
                : formatRange(summary);
            const coverage = summary.bates_total_pages
                ? `, detected on ${summary.pages_with_bates} of ${summary.bates_total_pages} pages` : '';
            accounting.push('Bates ' + range + (summary.bates_range_incomplete ? ' (incomplete)' : '') + coverage);
        }
        $('review-accounting').textContent = accounting.filter(Boolean).join(' · ');
        $('btn-review-volumes').classList.toggle('hidden', !(job.volumes && job.volumes.length));
        $('btn-review-finder').textContent = state.features.show_in_explorer ? 'Show in Explorer' : 'Open in Finder';
        $('btn-review-finder').classList.toggle('hidden', !(state.features.reveal_in_finder || state.features.show_in_explorer));
        renderRedactionBanner(statusInput.screen_findings);
        const warnings = $('review-conversion-warnings');
        warnings.textContent = (meta.warnings || job.warnings || []).join(' ');
        warnings.classList.toggle('hidden', !warnings.textContent);
        const noisyPages = details.filter(p => p.reason_codes?.includes('ocr_numeric_cells')).length;
        const ocrBanner = $('review-ocr-banner');
        ocrBanner.classList.toggle('hidden', !noisyPages);
        ocrBanner.textContent = noisyPages
            ? `OCR numeric table cells may be unreliable on ${noisyPages} page${noisyPages === 1 ? '' : 's'}. Check the original. Values were left unchanged.`
            : '';
        $('review-filter-all').textContent = `All pages (${meta.total_pages || details.length || 1})`;
        $('review-filter-needs').textContent = `Needs review (${needsCount})`;
        $('review-filter-needs').disabled = needsCount === 0;
    }

    function rerunAvailability(meta, pagePayload, pageNum) {
        if (!state.features.rerun_page) {
            return { available: false, reason: 'Re-running a single page is not available in this version.' };
        }
        if (!meta) return { available: false, reason: '' };
        if (meta.status === 'error' || meta.recovery_pending || meta.record_invalid || meta.read_only) {
            return {
                available: false,
                reason: meta.rerun_unavailable_reason || meta.error || 'Re-run unavailable.',
            };
        }
        const details = meta.page_details || [];
        const currentDetail = (pagePayload && pagePayload.detail)
            || details.find(d => d && d.number === pageNum)
            || null;
        if (pagePayload && typeof pagePayload.rerun_available === 'boolean') {
            return {
                available: pagePayload.rerun_available,
                reason: pagePayload.rerun_unavailable_reason || '',
            };
        }
        if (typeof meta.rerun_available === 'boolean') {
            if (!meta.rerun_available) {
                return { available: false, reason: meta.rerun_unavailable_reason || '' };
            }
            if (currentDetail && currentDetail.status === 'skipped') {
                return {
                    available: false,
                    reason: `Page ${pageNum} was skipped (outside the converted page range).`,
                };
            }
            return { available: true, reason: '' };
        }
        if (!meta.has_source_preview) {
            return { available: false, reason: 'Single-page re-run requires the saved original PDF.' };
        }
        if (currentDetail && currentDetail.status === 'skipped') {
            return {
                available: false,
                reason: `Page ${pageNum} was skipped (outside the converted page range).`,
            };
        }
        return { available: true, reason: '' };
    }

    function syncRerunButton(jobId, pagePayload = state.review.pagePayload) {
        const { available: canRerun, reason } = rerunAvailability(
            state.review.meta, pagePayload, state.review.pageNum
        );
        const btn = $('btn-rerun-page');
        const modeSelect = $('rerun-mode');
        const unavailableEl = $('rerun-unavailable');
        btn.classList.toggle('hidden', !canRerun);
        const btnTitle = canRerun ? 'Re-run conversion on this page only' : (reason || '');
        btn.title = btnTitle;
        btn.setAttribute('title', btnTitle);
        if (modeSelect) modeSelect.classList.toggle('hidden', !canRerun);
        if (unavailableEl) {
            const showHint = Boolean(!canRerun && state.features.rerun_page && reason);
            unavailableEl.classList.toggle('hidden', !showHint);
            unavailableEl.textContent = showHint ? 'Re-run unavailable' : '';
            unavailableEl.title = showHint ? reason : '';
            unavailableEl.setAttribute('title', showHint ? reason : '');
            unavailableEl.setAttribute('aria-label', showHint ? `Re-run unavailable: ${reason}` : '');
        }
        const busy = state.review.rerunningJobs.has(jobId);
        btn.disabled = busy;
        btn.textContent = busy ? 'Re-running…' : 'Re-run this page';
        if (modeSelect) modeSelect.disabled = busy;
    }

    async function openReviewModal(jobId, startOnNeedsReview = false) {
        state.review.revision += 1;
        const rev = state.review.revision;
        clearReviewCaches();
        state.review.open = true;
        state.review.jobId = jobId;
        state.review.meta = null;
        state.review.pagePayload = null;
        state.review.zoom = 1;
        state.review.fit = true;
        state.review.offset = 0;
        if ($('rerun-mode')) $('rerun-mode').value = 'auto';
        $('review-modal').classList.remove('hidden');
        $('review-title').textContent = 'Loading…';
        $('review-md-rendered').replaceChildren();
        $('review-md-raw').textContent = '';
        $('review-md-skeleton').classList.remove('hidden');
        $('review-redaction-banner').classList.add('hidden');
        $('review-conversion-warnings').classList.add('hidden');
        $('review-ocr-banner').classList.add('hidden');

        try {
            const meta = await (await api('/api/jobs/' + encodeURIComponent(jobId) + '/pages')).json();
            if (!state.review.open || state.review.jobId !== jobId || state.review.revision !== rev) return;
            state.review.meta = meta;
            $('review-title').textContent = meta.filename || 'Document';
            refreshReviewHeader(jobId);
            syncRerunButton(jobId);
            const details = meta.page_details || [];
            const needsCount = details.filter(p => p.needs_review).length;
            setReviewFilter(startOnNeedsReview && needsCount > 0 ? 'needs' : 'all');
        } catch (err) {
            if (!state.review.open || state.review.jobId !== jobId || state.review.revision !== rev) return;
            showToast(plainEnglishError(err.message));
            closeReviewModal();
        }
    }

    function renderRedactionBanner(findings) {
        const banner = $('review-redaction-banner');
        if (!findings || !findings.warning_count) {
            banner.classList.add('hidden');
            return;
        }
        const summary = findings.summary || {};
        const labels = {
            POSSIBLE_FAILED_REDACTION: 'Possible failed redaction (live text under dark cover)',
            WHITE_ON_WHITE: 'White-on-white hidden text',
            INVISIBLE_TEXT: 'Invisible text layer',
            OFF_PAGE: 'Text positioned outside the visible page',
            TINY_TEXT: 'Microscopic (<3pt) text',
        };
        const lines = Object.entries(summary).map(([code, pages]) =>
            `${labels[code] || code}: page(s) ${pages.join(', ')}`);
        $('review-redaction-title').textContent = summary.POSSIBLE_FAILED_REDACTION
            ? 'Warning: Possible failed redaction detected'
            : 'Warning: Hidden text detected in PDF';
        $('review-redaction-desc').textContent =
            lines.join(' · ') + '. Heuristic check only — inspect the original PDF before releasing.';

        const pageBox = $('review-redaction-pages');
        pageBox.replaceChildren();
        const uniquePages = [...new Set((findings.warnings || []).map(w => w.page))].sort((a, b) => a - b);
        for (const p of uniquePages.slice(0, 15)) {
            const btn = document.createElement('button');
            btn.type = 'button';
            btn.className = 'btn btn-secondary btn-xs';
            btn.textContent = `Page ${p}`;
            btn.addEventListener('click', () => {
                setReviewFilter('all', p);
            });
            pageBox.appendChild(btn);
        }
        banner.classList.remove('hidden');
    }

    function buildReviewPageList(filter, meta) {
        const details = (meta && meta.page_details) || [];
        if (filter === 'needs') {
            return details.filter(p => p.needs_review).map(p => p.number);
        }
        if (details.length) {
            return details.map(p => p.number);
        }
        const total = Math.max(1, (meta && meta.total_pages) || 1);
        return Array.from({ length: total }, (_, idx) => idx + 1);
    }

    function setReviewFilter(filter, jumpToPage = null) {
        state.review.filter = filter;
        $('review-filter-all').classList.toggle('active', filter === 'all');
        $('review-filter-needs').classList.toggle('active', filter === 'needs');
        state.review.pageList = buildReviewPageList(filter, state.review.meta);
        const target = jumpToPage && state.review.pageList.includes(jumpToPage)
            ? jumpToPage
            : (state.review.pageList[0] || 1);
        loadReviewPage(target, 0);
    }

    function resolvePageAfterRerun(currentPage) {
        const meta = state.review.meta || {};
        if (state.review.filter === 'needs') {
            const flagged = buildReviewPageList('needs', meta);
            if (flagged.includes(currentPage)) {
                state.review.pageList = flagged;
                return currentPage;
            }
            if (flagged.length > 0) {
                state.review.pageList = flagged;
                const nextFlagged = flagged.find(n => n > currentPage);
                return nextFlagged !== undefined ? nextFlagged : flagged[0];
            }
            state.review.filter = 'all';
            $('review-filter-all').classList.toggle('active', true);
            $('review-filter-needs').classList.toggle('active', false);
            state.review.pageList = buildReviewPageList('all', meta);
            return state.review.pageList.includes(currentPage)
                ? currentPage
                : (state.review.pageList[0] || 1);
        }
        state.review.pageList = buildReviewPageList('all', meta);
        return state.review.pageList.includes(currentPage)
            ? currentPage
            : (state.review.pageList[0] || 1);
    }

    $('review-filter-all').addEventListener('click', () => setReviewFilter('all'));
    $('review-filter-needs').addEventListener('click', () => setReviewFilter('needs'));

    async function loadReviewPage(pageNum, offset = 0) {
        const jobId = state.review.jobId;
        const rev = state.review.revision;
        const meta = state.review.meta;
        if (!state.review.open || !jobId || !meta) return;
        state.review.pageNum = pageNum;
        state.review.offset = offset;
        state.review.pagePayload = null;

        const isCurrent = () => (
            state.review.open
            && state.review.jobId === jobId
            && state.review.revision === rev
            && state.review.pageNum === pageNum
            && state.review.offset === offset
        );

        const list = state.review.pageList;
        const idx = list.indexOf(pageNum);
        $('review-page-input').value = String(pageNum);
        $('review-page-total').textContent = `of ${meta.total_pages || 1}`;
        $('btn-page-prev').disabled = idx <= 0;
        $('btn-page-next').disabled = idx === -1 || idx >= list.length - 1;
        syncRerunButton(jobId, null);

        // Render Markdown (streamed per page, cached with LRU cap)
        const cacheKey = `${jobId}:${rev}:${pageNum}:${offset}`;
        $('review-md-skeleton').classList.remove('hidden');
        $('review-md-rendered').classList.add('hidden');
        $('review-md-raw').classList.add('hidden');

        try {
            let payload = state.review.mdCache.get(cacheKey);
            if (!payload) {
                if (meta.page_map_damaged) {
                    const url = `/api/jobs/${encodeURIComponent(jobId)}/pages?offset=${offset}`;
                    const unpaginated = offset === 0 && typeof meta.markdown === 'string'
                        ? meta
                        : await (await api(url)).json();
                    payload = {
                        markdown: (unpaginated.preview_warning ? `> ${unpaginated.preview_warning}\n\n` : '') + (unpaginated.markdown || ''),
                        detail: null,
                        offset: unpaginated.offset || offset,
                        next_offset: unpaginated.next_offset ?? null,
                        total_chars: unpaginated.total_chars ?? (unpaginated.markdown || '').length,
                        rerun_available: false,
                        rerun_unavailable_reason: unpaginated.rerun_unavailable_reason || meta.rerun_unavailable_reason || '',
                    };
                } else {
                    const url = `/api/jobs/${encodeURIComponent(jobId)}/pages?page=${pageNum}&offset=${offset}`;
                    payload = await (await api(url)).json();
                }
                if (!isCurrent()) return;
                lruSet(state.review.mdCache, cacheKey, payload, PAGE_MD_CACHE_MAX);
            }
            if (!isCurrent()) return;
            state.review.pagePayload = payload;
            syncRerunButton(jobId, payload);
            renderPageBadges(payload.detail);
            const displayMd = payload.skipped
                ? 'This page was skipped (outside the converted page range).'
                : (payload.markdown || '');
            $('review-md-raw').textContent = displayMd;
            renderSafeMarkdown($('review-md-rendered'), displayMd);
            $('review-md-skeleton').classList.add('hidden');
            applyMdMode();

            // Non-PDF chunk pagination controls
            const chunkPager = $('review-chunk-pager');
            const hasChunks = offset > 0 || payload.next_offset != null;
            chunkPager.classList.toggle('hidden', !hasChunks);
            if (hasChunks) {
                state.review.nextOffset = payload.next_offset;
                $('btn-chunk-prev').disabled = offset <= 0;
                $('btn-chunk-next').disabled = payload.next_offset == null;
                const endChar = payload.next_offset || payload.total_chars || (payload.markdown || '').length;
                $('review-chunk-info').textContent =
                    `Characters ${(offset + 1).toLocaleString()}–${endChar.toLocaleString()} of ${(payload.total_chars || endChar).toLocaleString()}`;
            }
        } catch (err) {
            if (!isCurrent()) return;
            $('review-md-skeleton').classList.add('hidden');
            $('review-md-raw').textContent = plainEnglishError(err.message);
            $('review-md-raw').classList.remove('hidden');
        }

        if (!isCurrent()) return;
        // Lazy-load original page image (capped LRU blob cache)
        loadReviewPageImage(jobId, rev, pageNum, offset, meta.has_source_preview);
    }

    function renderPageBadges(detail) {
        const box = $('review-page-badges');
        box.replaceChildren();
        if (!detail) return;
        const addPill = (text, cls = 'pill') => {
            const s = document.createElement('span');
            s.className = cls;
            s.textContent = text;
            box.appendChild(s);
        };
        if (detail.status === 'failed') addPill('Failed page', 'pill failed');
        else if (detail.status === 'skipped') addPill('Skipped', 'pill');
        else if (detail.status === 'blank') addPill('Blank', 'pill review');
        else if (detail.low_text) addPill(`Low text (${detail.chars} chars)`, 'pill review');
        for (const label of detail.bates || []) addPill(label, 'pill');
        for (const reason of detail.reasons || []) {
            if (!/^(Low text|Used fallback OCR|OCR or extraction failed)/.test(reason)) addPill(reason, 'pill review');
        }
        if (detail.triage) {
            const triageCls = detail.triage === 'scan_hard' ? 'pill review' : 'pill';
            addPill(detail.triage.replace(/_/g, ' '), triageCls);
        }
        if (detail.engine) addPill(detail.engine, 'pill');
        if (detail.fallback) addPill('Fallback OCR', 'pill review');
    }

    async function loadReviewPageImage(jobId, rev, pageNum, offset, hasPreview) {
        const img = $('review-page-img');
        const skel = $('review-image-skeleton');
        const empty = $('review-image-empty');
        const isCurrentImage = () => (
            state.review.open
            && state.review.jobId === jobId
            && state.review.revision === rev
            && state.review.pageNum === pageNum
            && state.review.offset === offset
        );
        if (!hasPreview) {
            img.classList.add('hidden');
            skel.classList.add('hidden');
            empty.classList.remove('hidden');
            return;
        }
        empty.classList.add('hidden');
        const imgCacheKey = `${jobId}:${rev}:${pageNum}`;
        if (state.review.imageCache.has(imgCacheKey)) {
            const url = state.review.imageCache.get(imgCacheKey);
            lruSet(state.review.imageCache, imgCacheKey, url, IMAGE_CACHE_MAX);
            img.src = url;
            skel.classList.add('hidden');
            img.classList.remove('hidden');
            applyZoom();
            return;
        }
        img.classList.add('hidden');
        skel.classList.remove('hidden');
        try {
            const blob = await (await api(`/api/jobs/${encodeURIComponent(jobId)}/page/${pageNum}/image?dpi=120`)).blob();
            if (!isCurrentImage()) return;
            const url = URL.createObjectURL(blob);
            lruSet(state.review.imageCache, imgCacheKey, url, IMAGE_CACHE_MAX, oldUrl => URL.revokeObjectURL(oldUrl));
            img.src = url;
            skel.classList.add('hidden');
            img.classList.remove('hidden');
            applyZoom();
        } catch {
            if (!isCurrentImage()) return;
            skel.classList.add('hidden');
            empty.textContent = 'Could not render this page image.';
            empty.classList.remove('hidden');
        }
    }

    function applyMdMode() {
        const raw = state.review.mdMode === 'raw';
        $('btn-md-rendered').classList.toggle('active', !raw);
        $('btn-md-raw').classList.toggle('active', raw);
        $('review-md-rendered').classList.toggle('hidden', raw);
        $('review-md-raw').classList.toggle('hidden', !raw);
    }

    $('btn-md-rendered').addEventListener('click', () => { state.review.mdMode = 'rendered'; applyMdMode(); });
    $('btn-md-raw').addEventListener('click', () => { state.review.mdMode = 'raw'; applyMdMode(); });

    function applyZoom() {
        const img = $('review-page-img');
        const fitBtn = $('btn-zoom-fit');
        if (state.review.fit) {
            img.style.width = '';
            img.style.maxWidth = '100%';
            if (fitBtn) fitBtn.textContent = 'Fit';
        } else {
            img.style.maxWidth = 'none';
            img.style.width = Math.round(state.review.zoom * 100) + '%';
            if (fitBtn) fitBtn.textContent = Math.round(state.review.zoom * 100) + '%';
        }
    }

    $('btn-zoom-in').addEventListener('click', () => {
        state.review.fit = false;
        state.review.zoom = Math.min(2.5, state.review.zoom + 0.25);
        applyZoom();
    });
    $('btn-zoom-out').addEventListener('click', () => {
        state.review.fit = false;
        state.review.zoom = Math.max(0.5, state.review.zoom - 0.25);
        applyZoom();
    });
    $('btn-zoom-fit').addEventListener('click', () => {
        state.review.fit = true;
        state.review.zoom = 1;
        applyZoom();
    });

    function stepPage(delta) {
        const list = state.review.pageList;
        const idx = list.indexOf(state.review.pageNum);
        if (idx === -1) return;
        const nextIdx = idx + delta;
        if (nextIdx >= 0 && nextIdx < list.length) {
            loadReviewPage(list[nextIdx], 0);
        }
    }

    $('btn-page-prev').addEventListener('click', () => stepPage(-1));
    $('btn-page-next').addEventListener('click', () => stepPage(1));
    $('review-page-input').addEventListener('change', () => {
        const num = Number($('review-page-input').value);
        const total = (state.review.meta && state.review.meta.total_pages) || 1;
        if (num >= 1 && num <= total) {
            if (!state.review.pageList.includes(num)) setReviewFilter('all', num);
            else loadReviewPage(num, 0);
        }
    });

    $('btn-chunk-prev').addEventListener('click', () => {
        loadReviewPage(state.review.pageNum, Math.max(0, state.review.offset - 60000));
    });
    $('btn-chunk-next').addEventListener('click', () => {
        if (state.review.nextOffset != null) loadReviewPage(state.review.pageNum, state.review.nextOffset);
    });

    $('btn-copy-page').addEventListener('click', async () => {
        // Copy only a page whose load finished; a re-run or navigation clears pagePayload,
        // and the hidden text may still belong to the previous page.
        if (!state.review.pagePayload) {
            showToast('This page is not loaded yet.');
            return;
        }
        try {
            await navigator.clipboard.writeText($('review-md-raw').textContent || '');
            showToast(`Copied page ${state.review.pageNum} Markdown.`);
        } catch {
            showToast('Unable to access clipboard.');
        }
    });

    $('btn-review-copy').addEventListener('click', () => {
        if (state.review.jobId) copyJobMarkdown(state.review.jobId);
    });
    $('btn-review-finder').addEventListener('click', () => {
        if (state.review.jobId) revealJobInFinder(state.review.jobId);
    });
    $('btn-review-download').addEventListener('click', () => {
        const job = state.jobs.get(state.review.jobId);
        if (job) downloadJob(job);
    });
    $('btn-review-volumes').addEventListener('click', () => {
        const job = state.jobs.get(state.review.jobId);
        if (job) downloadJob(job, 'volumes');
    });

    $('btn-rerun-page').addEventListener('click', async () => {
        const jobId = state.review.jobId;
        const pageNum = state.review.pageNum;
        const avail = rerunAvailability(state.review.meta, state.review.pagePayload, pageNum);
        if (!avail.available) return;
        if (!jobId || state.review.rerunningJobs.has(jobId)) return;
        const modeSelect = $('rerun-mode');
        const mode = modeSelect ? modeSelect.value : 'auto';
        const body = {};
        if (mode === 'ocr') body.force_ocr = true;
        else if (mode === 'text') body.force_ocr = false;
        state.review.rerunningJobs.add(jobId);
        state.review.revision += 1;
        syncRerunButton(jobId);
        try {
            const res = await (await api(`/api/jobs/${encodeURIComponent(jobId)}/page/${pageNum}/rerun`, {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify(body),
            })).json();
            let targetPage = pageNum;
            if (res.job) {
                state.jobs.set(jobId, res.job);
                if (state.review.open && state.review.jobId === jobId && state.review.meta) {
                    state.review.meta.page_details = res.job.page_details || state.review.meta.page_details;
                    state.review.meta.status = res.job.status;
                    state.review.meta.accounting = res.job.accounting;
                    state.review.meta.trust_summary = res.job.trust_summary;
                    state.review.meta.failed_pages = res.job.failed_pages || [];
                    state.review.meta.warnings = res.job.warnings || state.review.meta.warnings;
                    state.review.meta.screen_findings = res.job.screen_findings;
                    refreshReviewHeader(jobId);
                    targetPage = resolvePageAfterRerun(pageNum);
                }
                renderQueue();
                renderHistory();
            }
            if (state.review.open && state.review.jobId === jobId) {
                state.review.revision += 1;
                state.review.mdCache.clear();
                await loadReviewPage(targetPage, 0);
            }
            const usedOcr = Boolean(res.force_ocr);
            showToast(usedOcr ? `Re-ran page ${pageNum} with OCR.` : `Re-ran page ${pageNum}.`);
        } catch (err) {
            const msg = plainEnglishError(err.message);
            showToast(msg);
            const status = err && typeof err.status === 'number' ? err.status : 0;
            const isRecoveryOrConflict = status === 500 || status === 409
                || Boolean(err && err.data && err.data.recovery_pending);
            if (isRecoveryOrConflict) {
                let errRev = null;
                if (state.review.open && state.review.jobId === jobId) {
                    state.review.revision += 1;
                    errRev = state.review.revision;
                    state.review.mdCache.clear();
                    state.review.pagePayload = null;
                }
                let refreshed = null;
                try {
                    refreshed = await (await api('/api/convert/status/' + encodeURIComponent(jobId))).json();
                } catch {
                    if (err && err.data && err.data.job) {
                        refreshed = err.data.job;
                    } else if (err && err.data && err.data.recovery_pending) {
                        refreshed = {
                            ...(state.jobs.get(jobId) || { job_id: jobId }),
                            status: 'error',
                            recovery_pending: true,
                            error: err.message,
                        };
                    }
                }
                if (refreshed) {
                    state.jobs.set(jobId, refreshed);
                    renderQueue();
                    renderHistory();
                }
                if (state.review.open && state.review.jobId === jobId && state.review.revision === errRev) {
                    const effective = refreshed || state.jobs.get(jobId) || {};
                    const failedOrPending = effective.status === 'error'
                        || Boolean(effective.recovery_pending)
                        || Boolean(effective.record_invalid);
                    if (failedOrPending) {
                        const instruction = plainEnglishError(effective.error || err.message, effective);
                        state.review.revision += 1;
                        state.review.mdCache.clear();
                        state.review.meta = {
                            ...(state.review.meta || {}),
                            status: effective.status || 'error',
                            recovery_pending: Boolean(effective.recovery_pending),
                            record_invalid: Boolean(effective.record_invalid),
                            read_only: true,
                            error: instruction,
                            rerun_available: false,
                            rerun_unavailable_reason: instruction,
                            page_details: effective.page_details || (state.review.meta && state.review.meta.page_details) || [],
                        };
                        refreshReviewHeader(jobId);
                        $('review-accounting').textContent = instruction;
                        $('review-md-skeleton').classList.add('hidden');
                        $('review-md-raw').textContent = instruction;
                        renderSafeMarkdown($('review-md-rendered'), '> ' + instruction);
                        applyMdMode();
                        $('review-page-img').classList.add('hidden');
                        syncRerunButton(jobId, null);
                    } else {
                        try {
                            const updatedMeta = await (await api('/api/jobs/' + encodeURIComponent(jobId) + '/pages')).json();
                            if (state.review.open && state.review.jobId === jobId && state.review.revision === errRev) {
                                state.review.meta = updatedMeta;
                                refreshReviewHeader(jobId);
                                syncRerunButton(jobId, null);
                            }
                        } catch (refreshErr) {
                            if (state.review.open && state.review.jobId === jobId && state.review.revision === errRev && state.review.meta) {
                                const instruction = plainEnglishError(refreshErr.message || err.message);
                                state.review.revision += 1;
                                state.review.mdCache.clear();
                                state.review.meta.status = 'error';
                                state.review.meta.read_only = true;
                                state.review.meta.rerun_available = false;
                                state.review.meta.rerun_unavailable_reason = instruction;
                                refreshReviewHeader(jobId);
                                $('review-md-raw').textContent = instruction;
                                renderSafeMarkdown($('review-md-rendered'), '> ' + instruction);
                                applyMdMode();
                                syncRerunButton(jobId, null);
                            }
                        }
                    }
                }
            } else if (state.review.open && state.review.jobId === jobId) {
                // The output is unchanged (e.g. 422), but starting the re-run invalidated the
                // pending page load: load the page on screen again.
                state.review.revision += 1;
                state.review.mdCache.clear();
                await loadReviewPage(state.review.pageNum, state.review.offset || 0);
            }
        } finally {
            state.review.rerunningJobs.delete(jobId);
            if (state.review.open) syncRerunButton(state.review.jobId);
        }
    });

    // ---- Settings (local-only: no cloud fields) ----
    const inputRoots = $('input-roots');
    const retentionDays = $('retention-days');
    const localUrl = $('local-url');
    const localModel = $('local-model');
    const localVision = $('local-vision');
    const localAcknowledged = $('local-acknowledged');

    localUrl.addEventListener('input', () => {
        localAcknowledged.checked = false;
    });

    async function loadSettings() {
        try {
            const cfg = await (await api('/api/config')).json();
            state.config = cfg;
            inputRoots.value = (cfg.input_roots || []).join('\n');
            retentionDays.value = cfg.retention_days || 7;
            localUrl.value = cfg.local_base_url || 'http://127.0.0.1:11434/v1';
            localModel.value = cfg.local_model || '';
            localVision.checked = Boolean(cfg.local_vision);
            localAcknowledged.checked = Boolean(cfg.local_acknowledged);
            $('history-retention-note').textContent =
                `Recent conversions stored privately on this computer for ${cfg.retention_days || 7} days.`;
            syncLocalAiAvailability();
        } catch (err) {
            showToast(plainEnglishError(err.message));
        }
    }

    $('btn-save-settings').addEventListener('click', async () => {
        const btn = $('btn-save-settings');
        const statusEl = $('settings-save-status');
        btn.disabled = true;
        statusEl.textContent = 'Saving…';
        const payload = {
            active_provider: 'local',
            default_model: localModel.value.trim(),
            local_base_url: localUrl.value.trim(),
            local_model: localModel.value.trim(),
            local_vision: localVision.checked,
            local_acknowledged: localAcknowledged.checked,
            retention_days: Number(retentionDays.value),
            input_roots: String(inputRoots.value || '').split('\n').map(s => s.trim()).filter(Boolean),
        };
        try {
            const res = await (await api('/api/config', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify(payload),
            })).json();
            state.config = res.config;
            syncLocalAiAvailability();
            statusEl.textContent = 'Settings saved.';
            showToast('Settings saved.');
        } catch (err) {
            statusEl.textContent = '';
            showToast(plainEnglishError(err.message));
        } finally {
            btn.disabled = false;
        }
    });

    $('btn-test-local-ai').addEventListener('click', async () => {
        const out = $('local-ai-test-result');
        out.className = 'test-conn-result';
        out.textContent = 'Testing local server…';
        try {
            const res = await (await api('/api/local-ai/test', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({
                    local_base_url: localUrl.value.trim(),
                    local_model: localModel.value.trim(),
                }),
            })).json();
            if (res.ok) {
                out.className = 'test-conn-result ok';
                out.textContent = res.message || 'Connected locally.';
            } else {
                out.className = 'test-conn-result err';
                out.textContent = res.error || 'Could not connect.';
            }
        } catch (err) {
            out.className = 'test-conn-result err';
            out.textContent = plainEnglishError(err.message);
        }
    });

    async function loadOcrModelsStatus() {
        try {
            const data = await (await api('/api/ocr-models')).json();
            const statusText = $('ocr-models-status-text');
            const dlBox = $('ocr-download-box');
            if (!data.available) {
                statusText.textContent = data.message || 'Using local Tesseract OCR.';
                dlBox.classList.add('hidden');
                return;
            }
            const mb = data.bytes ? (data.bytes / 1e6).toFixed(0) : '0';
            const expMb = data.expected_bytes ? (data.expected_bytes / 1e6).toFixed(0) : '?';
            statusText.textContent = data.ready
                ? `Docling OCR models are installed and verified locally (${mb} MB).`
                : `Docling OCR models need to be downloaded (${mb} / ${expMb} MB present).`;
            dlBox.classList.toggle('hidden', Boolean(data.ready));
        } catch {
            $('ocr-models-status-text').textContent = 'Unable to check OCR model status.';
        }
    }

    $('btn-download-ocr-models').addEventListener('click', async () => {
        if (!confirm('Download public OCR model weights from the internet? This is the only network action in Doc-2-Markdown. No documents are uploaded.')) {
            return;
        }
        const btn = $('btn-download-ocr-models');
        btn.disabled = true;
        try {
            const res = await (await api('/api/ocr-models/download', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ confirm_network: true }),
            })).json();
            showToast(res.message || 'Downloading OCR models…');
            setTimeout(loadOcrModelsStatus, 2000);
        } catch (err) {
            showToast(plainEnglishError(err.message));
        } finally {
            btn.disabled = false;
        }
    });

    $('btn-view-logs').addEventListener('click', async () => {
        const pre = $('recent-logs');
        if (!pre.classList.contains('hidden')) {
            pre.classList.add('hidden');
            return;
        }
        try {
            pre.textContent = await (await api('/api/logs?lines=300')).text();
            pre.classList.remove('hidden');
        } catch (err) {
            showToast(plainEnglishError(err.message));
        }
    });

    // ---- Keyboard Shortcuts ----
    document.addEventListener('keydown', e => {
        const tag = (e.target && e.target.tagName) ? e.target.tagName.toLowerCase() : '';
        const inField = tag === 'input' || tag === 'textarea' || tag === 'select';

        if (e.key === 'Escape' && state.review.open) {
            e.preventDefault();
            closeReviewModal();
            return;
        }
        if (state.review.open && !inField) {
            if (e.key === 'ArrowLeft') { e.preventDefault(); stepPage(-1); return; }
            if (e.key === 'ArrowRight') { e.preventDefault(); stepPage(1); return; }
        }
        if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === 'o') {
            e.preventDefault();
            switchView('convert');
            fileInput.click();
            return;
        }
        if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === 'v' && !inField && !state.review.open) {
            switchView('convert');
            localPathInput.focus();
            return;
        }
        if (e.key === 'Enter' && !inField && !state.review.open && tag !== 'button') {
            if (state.stagedFiles.length > 0 || state.stagedPath) {
                e.preventDefault();
                startStagedConversion();
            }
        }
    });

    document.addEventListener('paste', e => {
        const tag = (e.target && e.target.tagName) ? e.target.tagName.toLowerCase() : '';
        if (tag === 'input' || tag === 'textarea' || state.review.open) return;
        const pasted = (e.clipboardData && e.clipboardData.getData('text')) || '';
        if (/^(?:[a-z]:[\\/]|\\\\|\/|~)/i.test(pasted.trim())) {
            e.preventDefault();
            switchView('convert');
            localPathInput.value = pasted.trim();
            localPathInput.focus();
            inspectLocalPath();
        }
    });

    // ---- Boot ----
    loadStatus();
    loadSettings();
    loadAbout();
    loadExistingJobs();

    return { state, setPreset, plainEnglishError, deriveJobStatus, lruSet };
}

if (typeof document !== 'undefined') {
    document.addEventListener('DOMContentLoaded', initDoc2MdApp);
}

if (typeof module !== 'undefined' && module.exports) {
    module.exports = {
        formatDuration,
        plainEnglishError,
        deriveJobStatus,
        lruSet,
        renderSafeMarkdown,
        collectDroppedFiles,
        initDoc2MdApp,
        IMAGE_CACHE_MAX,
        PAGE_MD_CACHE_MAX,
    };
}
