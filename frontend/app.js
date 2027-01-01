document.addEventListener('DOMContentLoaded', () => {
    const token = document.querySelector('meta[name="session-token"]').content;
    async function api(url, options = {}) {
        const response = await fetch(url, {
            ...options, mode: 'same-origin', redirect: 'error',
            headers: {...options.headers, 'X-Session-Token': token},
        });
        if (!response.ok) {
            const data = await response.json().catch(() => ({}));
            throw new Error(data.error || 'Request failed (' + response.status + ')');
        }
        return response;
    }
    document.getElementById('view-logs').addEventListener('click', async event => {
        event.preventDefault();
        const logs = document.getElementById('recent-logs');
        try {
            logs.textContent = await (await api('/api/logs?lines=500')).text();
            logs.classList.remove('hidden');
        } catch (error) { showToast(error.message); }
    });

    // Navigation
    const navConvert = document.getElementById('nav-convert');
    const navSettings = document.getElementById('nav-settings');
    const viewConvert = document.getElementById('view-convert');
    const viewSettings = document.getElementById('view-settings');
    const backendStatus = document.getElementById('backend-status');
    const statusDot = document.querySelector('.dot');

    navConvert.addEventListener('click', (e) => {
        e.preventDefault();
        navConvert.classList.add('active');
        navSettings.classList.remove('active');
        viewConvert.classList.add('active');
        viewSettings.classList.remove('active');
    });

    navSettings.addEventListener('click', (e) => {
        e.preventDefault();
        navSettings.classList.add('active');
        navConvert.classList.remove('active');
        viewSettings.classList.add('active');
        viewConvert.classList.remove('active');
        loadSettings();
    });

    // Backend status
    api('/api/status')
        .then(res => res.json())
        .then(data => {
            if (data.status === 'online') {
                backendStatus.textContent = 'Backend Connected';
                statusDot.classList.add('online');
            }
        })
        .catch(() => {
            backendStatus.textContent = 'Backend Offline';
            statusDot.classList.remove('online');
        });

    // Drop zone
    const dropZone = document.getElementById('drop-zone');
    const fileInput = document.getElementById('file-input');

    ['dragenter', 'dragover', 'dragleave', 'drop'].forEach(ev => {
        dropZone.addEventListener(ev, (e) => { e.preventDefault(); e.stopPropagation(); }, false);
    });
    ['dragenter', 'dragover'].forEach(ev => {
        dropZone.addEventListener(ev, () => dropZone.classList.add('dragover'), false);
    });
    ['dragleave', 'drop'].forEach(ev => {
        dropZone.addEventListener(ev, () => dropZone.classList.remove('dragover'), false);
    });

    dropZone.addEventListener('click', () => { if (!fileInput.disabled) fileInput.click(); });
    fileInput.addEventListener('change', function() {
        if (this.files.length > 0) startBatch([...this.files]);
        this.value = '';   // allow re-selecting the same file later
    });
    dropZone.addEventListener('drop', (e) => {
        const files = [...(e.dataTransfer.files || [])];
        if (files.length > 0) startBatch(files);
    }, false);

    // Convert View elements
    const useAiToggle = document.getElementById('use-ai-toggle');
    const useOcrToggle = document.getElementById('use-ocr-toggle');
    const uploadModel = document.getElementById('upload-model');
    const uploadModelCost = document.getElementById('upload-model-cost');
    const visionHint = document.getElementById('vision-hint');
    const jobsContainer = document.getElementById('jobs-container');

    const destination = document.getElementById('destination');
    let revision = 0;
    let models = {};
    let ready = false;
    let saving = false;
    let estimateMap = {};
    const PROVIDER_LABEL = {
        local: 'Local', datalab: 'DataLabs', openrouter: 'OpenRouter',
        openai: 'OpenAI', anthropic: 'Anthropic', google: 'Google',
    };

    function fmtRate(rate) {
        if (rate == null || rate === 0) return '–';
        if (rate < 0.01) return '$' + rate.toFixed(4);
        return '$' + rate.toFixed(2);
    }
    function fmtEst(cost) {
        if (cost == null) return '';
        if (cost < 0.005) return '<$0.01';
        if (cost < 1) return '$' + cost.toFixed(3);
        return '$' + cost.toFixed(2);
    }
    function parseCompositeKey(compositeKey) {
        const idx = compositeKey.indexOf('::');
        if (idx === -1) return { provider: null, modelId: compositeKey };
        return { provider: compositeKey.slice(0, idx), modelId: compositeKey.slice(idx + 2) };
    }
    function modelLabel(compositeKey, meta) {
        const { provider } = parseCompositeKey(compositeKey);
        const provLabel = PROVIDER_LABEL[provider] || provider || '?';
        const display = meta.name || parseCompositeKey(compositeKey).modelId;
        const rate = `${fmtRate(meta.input)} in / ${fmtRate(meta.output)} out per 1M`;
        const est = estimateMap[compositeKey];
        const estPart = est ? `  •  est ${fmtEst(est.total_cost)}` : '';
        const visionBadge = meta.vision ? '  👁' : '';
        return `[${provLabel}] ${display} — ${rate}${estPart}${visionBadge}`;
    }
    function updateChoice() {
        const ai = useAiToggle.checked;
        const key = uploadModel.value;
        const meta = ready && Object.hasOwn(models, key) && models[key];
        fileInput.disabled = saving || (ai && !meta);
        dropZone.setAttribute('aria-disabled', String(fileInput.disabled));
        uploadModel.disabled = !ai || !ready || saving;
        visionHint.classList.toggle('hidden', !useOcrToggle.checked);
        uploadModelCost.textContent = '';
        if (!ai) {
            destination.textContent = 'Local conversion on this computer' +
                (useOcrToggle.checked ? ' with Tesseract' : '');
        } else if (meta) {
            const { provider, modelId } = parseCompositeKey(key);
            const scope = provider === 'datalab' ? 'whole PDF' :
                (useOcrToggle.checked ? 'page images' : 'extracted text');
            destination.textContent = [PROVIDER_LABEL[provider], modelId, scope].join(' · ');
            if (estimateMap[key]) uploadModelCost.textContent = 'Est. ' + fmtEst(estimateMap[key].total_cost);
        } else {
            destination.textContent = ready ? 'Choose a compatible model or configure one in Settings.' :
                'Waiting for models…';
        }
    }

    async function loadUploadModels() {
        const current = ++revision;
        ready = false;
        models = {};
        uploadModel.replaceChildren();
        updateChoice();
        if (!useAiToggle.checked || saving) return;
        try {
            const url = '/api/models?all_providers=true&vision_only=' + useOcrToggle.checked;
            const data = await (await api(url)).json();
            if (current !== revision) return;
            models = data.models;
            uploadModel.add(new Option('Choose a model', ''));
            for (const [key, meta] of Object.entries(models)) {
                uploadModel.add(new Option(modelLabel(key, meta), key));
            }
            const key = data.active_provider + '::' + data.default;
            uploadModel.value = Object.hasOwn(models, key) ? key : '';
            ready = true;
            updateChoice();
        } catch (error) {
            if (current === revision) destination.textContent = error.message;
        }
    }
    uploadModel.addEventListener('change', updateChoice);
    useAiToggle.addEventListener('change', loadUploadModels);
    useOcrToggle.addEventListener('change', loadUploadModels);
    loadUploadModels();

    async function estimateForFile(file) {
        const current = revision;
        const fd = new FormData();
        fd.append('file', file);
        fd.append('all_providers', 'true');
        try {
            const data = await (await api('/api/estimate', { method: 'POST', body: fd })).json();
            if (current === revision) {
                estimateMap = data.estimates;
                updateChoice();
            }
        } catch (error) { showToast(error.message); }
    }

    // ---- Job card UI ----
    // Each upload creates a card with progress bar, status, and (on done)
    // a download button + collapsed preview.
    function createJobCard(file) {
        const card = document.createElement('div');
        card.className = 'job-card';
        card.innerHTML = `
            <div class="job-card-header">
                <div class="job-card-name" title="${escapeAttr(file.name)}">${escapeHtml(file.name)}</div>
                <div class="job-card-status">Queued…</div>
                <div class="job-card-actions"></div>
            </div>
            <div class="progress-bar-bg">
                <div class="progress-bar-fill" style="width:0%"></div>
            </div>
            <div class="job-card-message"></div>
        `;
        jobsContainer.prepend(card);
        return card;
    }

    function escapeHtml(s) {
        return String(s).replace(/[&<>"']/g, c => ({
            '&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'
        }[c]));
    }
    function escapeAttr(s) {
        return escapeHtml(s);
    }

    // ---- Batch upload ----
    function startBatch(files) {
        if (fileInput.disabled) return showToast('Wait for settings or select a valid model.');
        if (useAiToggle.checked && files.length === 1) estimateForFile(files[0]);
        files.forEach(file => startOne(file));
    }

    const localPath = document.getElementById('local-path');
    const pathEstimate = document.getElementById('path-estimate');
    const splitPages = document.getElementById('split-pages');
    document.getElementById('check-path').addEventListener('click', async () => {
        const path = localPath.value.trim();
        if (!path) return showToast('Enter the full path of a file.');
        pathEstimate.textContent = 'Checking…';
        try {
            const data = await (await api('/api/inspect', {
                method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({path}),
            })).json();
            pathEstimate.textContent = data.pages ? [data.summary,
                data.over_limit ? 'Over the page limit' : ''].filter(Boolean).join(' · ') :
                (data.supported ? 'Ready to convert.' : 'Unsupported format.');
        } catch (error) { pathEstimate.textContent = error.message; }
    });
    document.getElementById('convert-path').addEventListener('click', () => {
        const path = localPath.value.trim();
        if (!path) return showToast('Enter the full path of a file.');
        if (fileInput.disabled) return showToast('Wait for settings or select a valid model.');
        startOne({name: path.split('/').pop() || path}, path);
    });

    function startOne(file, path) {
        const card = createJobCard(file);
        const formData = new FormData();
        if (path) formData.append('path', path);
        else formData.append('file', file);
        const split = Number(splitPages.value || 0);
        if (split > 0) formData.append('split_pages', String(Math.floor(split)));
        formData.append('use_ai', useAiToggle.checked);
        formData.append('use_ocr', useOcrToggle.checked);
        // Composite key "<provider>::<model_id>" — split before sending.
        if (useAiToggle.checked && uploadModel.value) {
            const { provider, modelId } = parseCompositeKey(uploadModel.value);
            if (provider) formData.append('provider', provider);
            if (modelId) formData.append('model', modelId);
            // When Force OCR is on, the picked model also acts as the
            // vision model used for the per-page image pass.
            if (useOcrToggle.checked && modelId) {
                formData.append('vision_model', modelId);
            }
        }

        api('/api/convert', { method: 'POST', body: formData })
            .then(r => r.json())
            .then(data => {
                if (data.error || !data.job_id) {
                    renderError(card, data.error || 'Failed to start conversion');
                    return;
                }
                pollJob(data.job_id, card);
            })
            .catch(err => renderError(card, err.message));
    }

    const cards = new Map();
    function removeCard(id) {
        cards.get(id)?.remove();
        cards.delete(id);
    }

    function addDeleteButton(actions, id) {
        const button = document.createElement('button');
        button.className = 'btn';
        button.textContent = 'Delete';
        button.addEventListener('click', async () => {
            if (!confirm('Permanently delete this job and its saved files?')) return;
            try {
                await api('/api/jobs/' + encodeURIComponent(id), {method: 'DELETE'});
                removeCard(id);
            } catch (error) { showToast(error.message); }
        });
        actions.appendChild(button);
    }

    document.getElementById('delete-all-jobs').addEventListener('click', async () => {
        if (!confirm('Permanently delete all finished jobs, including results and interrupted checkpoints?')) return;
        try {
            const result = await (await api('/api/jobs', {method: 'DELETE'})).json();
            result.deleted.forEach(removeCard);
        } catch (error) { showToast(error.message); }
    });

    api('/api/jobs').then(response => response.json()).then(jobs => {
        for (const job of jobs) {
            if (cards.has(job.job_id)) continue;
            const card = createJobCard({name: job.input_name || job.filename});
            pollJob(job.job_id, card, job);
        }
    }).catch(error => showToast(error.message));

    async function pollJob(jobId, card, savedState) {
        cards.set(jobId, card);
        const fill = card.querySelector('.progress-bar-fill');
        const statusEl = card.querySelector('.job-card-status');
        const messageEl = card.querySelector('.job-card-message');
        const actionsEl = card.querySelector('.job-card-actions');
        try {
            const state = savedState || await (await api('/api/convert/status/' + encodeURIComponent(jobId))).json();
            const effective = state.model ? state.provider + ' / ' + state.model : 'Local';
            const paged = Boolean(state.pages);
            if (state.status === 'error') {
                card.cancelButton?.remove();
                card.cancelButton = null;
                if (paged && state.resumable) addResumeButton(actionsEl, card, jobId);
                if (state.unverified) addReviewDownload(actionsEl, state);
                addDeleteButton(actionsEl, jobId);
                return renderError(card, effective + ' · ' + state.error +
                    (state.resumable && !paged ? ' Re-upload the same file to resume.' : ''));
            }
            fill.style.width = (state.percent || 0) + '%';
            statusEl.textContent = (state.percent || 0) + '%';
            messageEl.textContent = [state.message, state.estimate].filter(Boolean)
                .filter((text, i, all) => all.indexOf(text) === i).join(' · ');
            if ((state.status === 'running' || state.status === 'queued') && !card.cancelButton) {
                addCancelButton(actionsEl, card, jobId);
            }
            if (state.status === 'done' || state.status === 'partial') {
                const partial = state.status === 'partial';
                card.classList.add(partial ? 'error' : 'done');
                fill.style.animation = 'none';
                statusEl.textContent = partial ? 'Partial · check pages ' + state.failed_pages.join(', ') : 'Done';
                const info = state.cost_info || {};
                const tokens = (info.estimated_tokens ? 'Approx. ' : '') + (info.output_tokens || 0).toLocaleString();
                messageEl.textContent = [effective, tokens + ' output tokens',
                    info.cost ? '$' + info.cost.toFixed(4) : '', state.accounting,
                    ...(state.warnings || [])].filter(Boolean).join(' · ');
                card.cancelButton = null;
                renderDownload(actionsEl, card, state);
                return addDeleteButton(actionsEl, jobId);
            }
            setTimeout(() => pollJob(jobId, card), 700);
        } catch (error) { renderError(card, error.message); }
    }

    function addCancelButton(actionsEl, card, id) {
        const button = document.createElement('button');
        button.className = 'btn';
        button.textContent = 'Cancel';
        button.addEventListener('click', async () => {
            button.disabled = true;
            try {
                await api('/api/jobs/' + encodeURIComponent(id) + '/cancel', {method: 'POST'});
            } catch (error) { showToast(error.message); }
        });
        card.cancelButton = button;
        actionsEl.appendChild(button);
    }

    // Output of a job never recorded as finished: offered for review only, named .partial.
    function addReviewDownload(actionsEl, state) {
        const button = document.createElement('button');
        button.className = 'btn';
        button.textContent = 'Download for review';
        button.addEventListener('click', async () => {
            try {
                const result = await api('/api/download?review=1&job_id=' + encodeURIComponent(state.job_id));
                const link = document.createElement('a');
                link.href = URL.createObjectURL(await result.blob());
                link.download = state.download_name;
                link.click();
                setTimeout(() => URL.revokeObjectURL(link.href), 30000);
            } catch (error) { showToast(error.message); }
        });
        actionsEl.appendChild(button);
    }

    function addResumeButton(actionsEl, card, id) {
        const button = document.createElement('button');
        button.className = 'btn btn-primary';
        button.textContent = 'Resume';
        button.addEventListener('click', async () => {
            button.disabled = true;
            try {
                await api('/api/jobs/' + encodeURIComponent(id) + '/resume', {method: 'POST'});
                card.classList.remove('error');
                card.querySelector('.job-card-error')?.remove();
                const fill = card.querySelector('.progress-bar-fill');
                fill.style.background = '';
                fill.style.animation = '';
                actionsEl.innerHTML = '';
                pollJob(id, card);
            } catch (error) {
                button.disabled = false;
                showToast(error.message);
            }
        });
        actionsEl.appendChild(button);
    }

    function renderDownload(actionsEl, card, state) {
        actionsEl.innerHTML = '';
        const btn = document.createElement('button');
        btn.className = 'btn btn-primary';
        btn.textContent = 'Download';
        btn.addEventListener('click', async () => {
            try {
                const result = await api('/api/download?job_id=' + encodeURIComponent(state.job_id));
                const link = document.createElement('a');
                link.href = URL.createObjectURL(await result.blob());
                link.download = state.download_name || state.filename;
                link.click();
                setTimeout(() => URL.revokeObjectURL(link.href), 30000);
            } catch (error) { showToast(error.message); }
        });
        actionsEl.appendChild(btn);

        if (state.volumes && state.volumes.length) {
            const zip = document.createElement('button');
            zip.className = 'btn';
            zip.textContent = 'Volumes';
            zip.title = state.volumes.join(', ');
            zip.addEventListener('click', async () => {
                try {
                    const result = await api('/api/download?part=volumes&job_id=' + encodeURIComponent(state.job_id));
                    const link = document.createElement('a');
                    link.href = URL.createObjectURL(await result.blob());
                    link.download = state.volumes_name || state.filename.replace(/\.md$/, '') + '.volumes.zip';
                    link.click();
                    setTimeout(() => URL.revokeObjectURL(link.href), 30000);
                } catch (error) { showToast(error.message); }
            });
            actionsEl.appendChild(zip);
        }

        const toggle = document.createElement('button');
        toggle.className = 'btn';
        toggle.style.background = 'rgba(255,255,255,0.08)';
        toggle.style.color = 'var(--text-main)';
        toggle.textContent = 'Preview';
        toggle.addEventListener('click', async () => {
            let pre = card.querySelector('.job-card-preview');
            if (pre) {
                pre.remove();
                toggle.textContent = 'Preview';
            } else {
                pre = document.createElement('div');
                pre.className = 'job-card-preview';
                toggle.disabled = true;
                try {
                    const result = await api('/api/download?job_id=' + encodeURIComponent(state.job_id));
                    pre.textContent = await result.text();
                } catch (error) {
                    return showToast(error.message);
                } finally {
                    toggle.disabled = false;
                }
                card.appendChild(pre);
                toggle.textContent = 'Hide preview';
            }
        });
        actionsEl.appendChild(toggle);
    }

    function renderError(card, msg) {
        card.classList.add('error');
        const statusEl = card.querySelector('.job-card-status');
        const fill = card.querySelector('.progress-bar-fill');
        statusEl.textContent = 'Error';
        fill.style.animation = 'none';
        fill.style.background = '#ff453a';
        const err = document.createElement('div');
        err.className = 'job-card-error';
        err.textContent = msg;
        card.appendChild(err);
    }

    // ---- Settings View ----
    const providerSelect = document.getElementById('setting-provider');
    const modelSelect = document.getElementById('setting-model');
    const localUrl = document.getElementById('local-url');
    const localModel = document.getElementById('local-model');
    const retentionDays = document.getElementById('retention-days');
    const inputRoots = document.getElementById('input-roots');
    const localAcknowledged = document.getElementById('local-acknowledged');
    localUrl.addEventListener('input', () => { localAcknowledged.checked = false; });
    const localVision = document.getElementById('local-vision');
    const saveButton = document.getElementById('btn-save-settings');
    const keyInputs = [...document.querySelectorAll('[id^="setting-key-"]')];
    let settingsRevision = 0;

    function updateSave() {
        saveButton.disabled = saving || providerSelect.disabled ||
            (providerSelect.value !== 'local' && !modelSelect.value);
    }

    async function populateModels(selectedModel = '') {
        const current = ++settingsRevision;
        const provider = providerSelect.value;
        modelSelect.replaceChildren();
        document.getElementById('default-model-group').hidden = provider === 'local';
        updateSave();
        if (provider === 'local') return;
        try {
            const url = '/api/models?provider=' + encodeURIComponent(provider);
            const data = await (await api(url)).json();
            if (current !== settingsRevision) return;
            modelSelect.add(new Option('Choose a model', ''));
            for (const [id, meta] of Object.entries(data.models)) {
                modelSelect.add(new Option(meta.name + ' — ' + id, id));
            }
            modelSelect.value = Object.hasOwn(data.models, selectedModel) ? selectedModel : '';
            updateSave();
        } catch (error) {
            if (current === settingsRevision) showToast(error.message);
        }
    }
    providerSelect.addEventListener('change', () => populateModels());
    modelSelect.addEventListener('change', updateSave);

    async function loadSettings() {
        if (saving) return;
        const current = ++settingsRevision;
        saveButton.disabled = providerSelect.disabled = true;
        try {
            const data = await (await api('/api/config')).json();
            if (current !== settingsRevision) return;
            providerSelect.value = data.active_provider;
            localUrl.value = data.local_base_url;
            localModel.value = data.local_model;
            localVision.checked = data.local_vision;
            localAcknowledged.checked = data.local_acknowledged;
            retentionDays.value = data.retention_days;
            inputRoots.value = (data.input_roots || []).join('\n');
            for (const input of keyInputs) {
                input.value = '';
                input.placeholder = data.api_keys[input.id.slice(12)] ? 'Saved · leave blank to keep' : 'No key saved';
            }
            providerSelect.disabled = false;
            await populateModels(data.default_model);
        } catch (error) { showToast(error.message); }
    }

    saveButton.addEventListener('click', async () => {
        const apiKeys = {};
        for (const input of keyInputs) {
            if (input.value.trim()) apiKeys[input.id.slice(12)] = input.value.trim();
        }
        const payload = {
            active_provider: providerSelect.value,
            api_keys: apiKeys,
            default_model: providerSelect.value === 'local' ? localModel.value.trim() : modelSelect.value,
            local_base_url: localUrl.value.trim(),
            local_model: localModel.value.trim(),
            local_vision: localVision.checked,
            local_acknowledged: localAcknowledged.checked,
            retention_days: Number(retentionDays.value),
            input_roots: String(inputRoots.value || '').split('\n').map(line => line.trim()).filter(Boolean),
        };
        saving = true;
        saveButton.disabled = providerSelect.disabled = true;
        loadUploadModels();
        try {
            await api('/api/config', {
                method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(payload),
            });
            estimateMap = {};
            keyInputs.forEach(input => { input.value = ''; });
            showToast('Settings saved.');
        } catch (error) { showToast(error.message); }
        finally {
            saving = providerSelect.disabled = false;
            updateSave();
            loadUploadModels();
        }
    });

    function showToast(msg) {
        const toast = document.getElementById('toast');
        toast.textContent = msg;
        toast.classList.remove('hidden');
        setTimeout(() => toast.classList.add('hidden'), 3000);
    }
});
