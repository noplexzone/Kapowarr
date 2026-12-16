const importReviewFilePath = file => `/activity/bundle-imports/${file.id}`;

function showReviewCover(container, url, alt, loading, unavailable) {
    const message = Object.assign(document.createElement('p'), {textContent: url ? loading : unavailable});
    container.replaceChildren(message);
    if (!url) return;
    const image = Object.assign(document.createElement('img'), {alt, hidden: true, referrerPolicy: 'no-referrer'});
    image.onload = () => { message.remove(); image.hidden = false; };
    image.onerror = () => { image.remove(); message.textContent = unavailable; };
    container.append(image);
    image.src = url;
}

async function importReviewRequest(apiKey, method, path, body = {}, params = {}) {
    const response = await sendAPI(method, path, apiKey, params, body).catch(error => {
        if (error instanceof Response) return error;
        throw error;
    });
    if (!response?.ok) {
        if (!response) throw new Error('Request not confirmed.');
        const data = await response.json().catch(() => null);
        throw new Error(data?.result?.message || `Request not confirmed (HTTP ${response.status}).`);
    }
    return response;
}

// Process only the explicitly reviewed entries. Each is independent; surface partial failures.
async function runImportReviewActions(actions, report, refresh, refreshError) {
    let completed = 0;
    const failures = [];
    for (const {label, run} of actions) {
        try { await run(); completed++; }
        catch (error) { failures.push(`${label}: ${error.message}`); }
    }
    const updated = await refresh();
    if (failures.length) report.textContent = `${completed} of ${actions.length} confirmed. ${failures.join(' ')}`;
    else if (!updated) report.textContent = refreshError;
    return {ok: !failures.length && updated, updated};
}

function createImportReview({apiKey, getEntries, refresh, onStaged,
    refreshError = 'Action confirmed, but the queue could not be refreshed. Close and refresh before taking another action.'}) {
    const q = selector => document.querySelector(selector);
    const request = (...args) => importReviewRequest(apiKey, ...args);
    const queuePath = entry => `/activity/queue/${entry.id}`;
    let busy = false, reviewKeys;
    const manual = q('#bundle-import-review');
    const reviewList = q('#bundle-import-files');
    const reviewMessage = q('#bundle-import-message');
    const importReady = q('#retry-usenet-import');
    const replaceAll = q('#review-replace-all');
    const selectedFiles = new Set();
    const matchDialog = q('#review-match');
    const matchSeries = q('#review-match-series');
    const volumeFilter = q('#review-volume-filter');
    const bulkEdit = q('#review-bulk-edit');
    const matchIssue = q('#review-match-issue');
    const matchSave = q('#review-match-save');
    const matchStatus = q('#review-match-status');
    let matchGeneration = 0;

    function confirmFile(label, detail, danger) {
        const dialog = q('#queue-file-confirm');
        const button = q('#queue-file-submit');
        q('#queue-file-heading').textContent = label;
        q('#queue-file-help').textContent = detail;
        button.textContent = label;
        button.className = danger ? 'queue-danger' : 'queue-primary';
        dialog.returnValue = '';
        dialog.showModal();
        return new Promise(resolve => dialog.addEventListener('close', () => resolve(dialog.returnValue === 'confirm'), {once: true}));
    }

    function fileAction(file, action) {
        return {label: file.name, run: () => request('POST', importReviewFilePath(file), {action, token: file.token})};
    }

    function openReview(keys) {
        reviewKeys = keys;
        selectedFiles.clear();
        const ready = getEntries(keys).flatMap(entry => entry.files || []).filter(file => file.can_import);
        const counts = new Map();
        for (const file of ready) counts.set(file.issue_id, (counts.get(file.issue_id) || 0) + 1);
        for (const file of ready) {
            if (!file.competing_copy && !file.existing.length && counts.get(file.issue_id) === 1) selectedFiles.add(file.id);
        }
        q('#review-select-all').disabled = false;
        importReady.disabled = false;
        reviewMessage.textContent = '';
        renderReview();
        manual.showModal();
    }

    function renderReview() {
        const entries = getEntries(reviewKeys);
        const actions = [];
        const files = entries.flatMap(entry => entry.files || []);
        const active = files.filter(file => selectedFiles.has(file.id));
        const targetCounts = new Map();
        for (const file of active) if (file.can_import) {
            targetCounts.set(file.issue_id, (targetCounts.get(file.issue_id) || 0) + 1);
        }
        const selectFiles = q('#review-select-all');
        q('#review-batch-controls').hidden = !files.length;
        q('#review-cover-hint').hidden = !files.some(file => file.verified);
        const bulkEligible = files.filter(file => !file.competing_copy);
        selectFiles.checked = Boolean(bulkEligible.length && bulkEligible.every(file => selectedFiles.has(file.id)));
        selectFiles.indeterminate = active.length > 0 && !selectFiles.checked;
        selectFiles.onchange = () => {
            for (const file of files) {
                if (selectFiles.checked && file.competing_copy) continue;
                if (selectFiles.checked) selectedFiles.add(file.id);
                else selectedFiles.delete(file.id);
            }
            renderReview();
        };
        const unverified = active.some(file => !file.verified);
        bulkEdit.disabled = !active.length || unverified;
        q('#review-bulk-help').textContent = unverified ? 'Deselect unverified files to bulk edit.' : '';
        bulkEdit.onchange = () => {
            const operation = bulkEdit.value;
            bulkEdit.value = '';
            if (operation === 'volume') openMatch(active, true);
        };
        const importable = active.filter(file => file.can_import && !file.competing_copy
            && targetCounts.get(file.issue_id) === 1);
        const replacements = importable.filter(file => file.existing.length);
        const duplicates = active.some(file => file.competing_copy || targetCounts.get(file.issue_id) > 1);
        reviewList.replaceChildren();
        q('#manual-import-title').textContent = entries.length === 1 ? entries[0].title : `${entries.length} entries awaiting import`;
        for (const entry of entries) {
            if (!entry.files) {
                const item = addReviewItem(entry.title, entry.import_message || 'Review this completed Usenet job.', '');
                const choose = Object.assign(document.createElement('button'), {type: 'button', textContent: 'Review completed files'});
                choose.onclick = async () => {
                    if (busy || matchDialog.open) return;
                    choose.disabled = true;
                    const path = `${queuePath(entry)}/import/review`;
                    try {
                        const {result} = await fetchAPI(path, apiKey);
                        if (!manual.open || !choose.isConnected) return;
                        if (!result.files) return await openMatch([result], false, path);
                        const detail = `Prepare these files for individual matching? The original download will be kept.\n\n${result.files.map(file => file.name).join('\n')}`;
                        if (!onStaged || !await confirmFile('Prepare files for review', detail, false) || busy || !manual.open || !choose.isConnected) return;
                        let group;
                        const outcome = await applyReview([{label: entry.title, run: async () => {
                            const response = await request('POST', path, {action: 'stage', token: result.token});
                            group = (await response.json()).result.group;
                        }}]);
                        if (outcome?.ok) {
                            if (manual.open) manual.close();
                            onStaged(group);
                        }
                    } catch (error) {
                        const data = error instanceof Response ? await error.json().catch(() => null) : null;
                        if (choose.isConnected) reviewMessage.textContent = data?.result?.message || 'Could not review the completed file.';
                    } finally {
                        choose.disabled = false;
                    }
                };
                item.append(choose);
                if (!active.length) actions.push({label: entry.title, run: () => request('POST', `${queuePath(entry)}/import`)});
                continue;
            }
            for (const file of entry.files) {
                const item = addReviewItem(file.name, file.competing_copy
                    ? 'Two or more staged files match this issue. Choose which copy to import.' : file.reason,
                    file.existing.join(', '));
                const checkbox = Object.assign(document.createElement('input'), {type: 'checkbox', checked: selectedFiles.has(file.id)});
                checkbox.dataset.fileId = file.id;
                checkbox.setAttribute('aria-label', `Select file ${file.name}`);
                checkbox.onchange = () => {
                    if (checkbox.checked) selectedFiles.add(file.id);
                    else selectedFiles.delete(file.id);
                    renderReview();
                    reviewList.querySelector(`[data-file-id="${file.id}"]`)?.focus();
                };
                item.parentElement.prepend(checkbox);
                const match = Object.assign(document.createElement(file.verified ? 'button' : 'span'), {
                    textContent: `${file.volume_title || 'Choose series'}${file.volume_year ? ` (${file.volume_year})` : ''} · ${file.issue_number === null ? 'Choose issue' : `Issue #${file.issue_number}`}`
                });
                if (file.verified) {
                    match.type = 'button';
                    match.title = 'Compare covers or edit series and issue';
                    match.onclick = () => openMatch([file], false);
                }
                item.prepend(match);
                if (file.can_import) {
                    const replace = file.existing.length > 0;
                    addFileButton(item, replace ? 'Import and replace' : 'Import', replace
                        ? `Replace these library files with ${file.name}?\n${file.existing.join('\n')}` : `Import ${file.name}?`, 'import', file);
                }
                addFileButton(item, file.completed_review ? 'Skip file' : file.uploaded ? 'Discard upload' : 'Discard download',
                    file.completed_review ? `Skip ${file.name}? The original download will be kept.`
                        : `Discard ${file.name}? Existing library files will be kept.`, 'discard', file);
            }
        }
        actions.push(...importable.filter(file => !file.existing.length).map(file => fileAction(file, 'import')));
        if (!entries.length) reviewMessage.textContent = 'No staged files or completed jobs remain for this selection.';
        else if (duplicates) reviewMessage.textContent = 'Competing copies are excluded from bulk import. Review them individually.';
        else if (files.some(file => file.can_import && file.existing.length)) {
            reviewMessage.textContent = 'Select the files you want to import or replace before using Import and replace all.';
        } else reviewMessage.textContent = '';
        importReady.hidden = !actions.length;
        importReady.textContent = !active.length ? 'Retry Import'
            : `${files.length === actions.length && entries.every(entry => entry.files) ? 'Import All' : 'Import Selected'} (${actions.length})`;
        importReady.onclick = () => applyReview(actions);
        replaceAll.hidden = !replacements.length;
        replaceAll.disabled = busy;
        replaceAll.textContent = `Import and replace all (${importable.length})`;
        replaceAll.onclick = async () => {
            if (busy || !replacements.length) return;
            const batch = importable.map(file => fileAction(file, 'import'));
            const detail = `Import ${batch.length} selected files? ${replacements.length} will replace existing library copies. `
                + 'Only the files listed below will be imported.\n\n'
                + importable.map(file => `${file.name}${file.existing.length ? `\nReplaces: ${file.existing.join(', ')}` : ''}`).join('\n\n');
            if (await confirmFile('Import and replace all', detail, true) && manual.open) await applyReview(batch);
        };
    }

    async function openMatch(files, seriesOnly, completedPath = null) {
        if (busy || matchDialog.open) return;
        const generation = ++matchGeneration;
        const isCurrent = () => generation === matchGeneration && matchDialog.open;
        const original = files[0];
        const covers = q('#review-covers');
        const sourceCover = q('#review-source-cover');
        const catalogCover = q('#review-catalog-cover');
        let catalogRequest, coverTimer;
        const stopCatalogRequest = () => {
            clearTimeout(coverTimer);
            catalogRequest?.abort();
            catalogRequest = null;
        };
        matchDialog.addEventListener('close', () => {
            stopCatalogRequest();
            if (generation === matchGeneration) {
                sourceCover.replaceChildren();
                catalogCover.replaceChildren();
            }
        }, {once: true});
        const coverURL = (path, params = {}) => `${url_base}/api${path}/cover?${new URLSearchParams({api_key: apiKey, ...params})}`;
        const updateCatalogCover = () => {
            stopCatalogRequest();
            if (seriesOnly) return;
            if (!matchIssue.value) {
                showReviewCover(catalogCover, null, '', '', 'Choose an issue to see its cover.');
                return;
            }
            const issueId = matchIssue.value;
            const {signal} = catalogRequest = new AbortController();
            const unavailable = 'Catalog cover unavailable.';
            const isSelected = () => isCurrent() && !signal.aborted && matchIssue.value === issueId;
            showReviewCover(catalogCover, null, '', '', 'Loading catalog cover…');
            coverTimer = setTimeout(async () => {
                let url = null;
                try {
                    const response = await fetch(coverURL(`/issues/${issueId}`), {signal});
                    if (response.ok) url = (await response.json()).result.url;
                } catch { /* A missing preview does not block a manual match. */ }
                if (isSelected()) showReviewCover(catalogCover, url, 'Cover of the selected catalog issue',
                    'Loading catalog cover…', unavailable);
            }, 180);
        };
        covers.hidden = seriesOnly;
        if (!seriesOnly) {
            q('#review-source-cover-label').textContent = completedPath ? 'Completed file cover' : 'Staged file cover';
            showReviewCover(sourceCover, completedPath ? coverURL(completedPath, {token: original.token})
                : coverURL(importReviewFilePath(original)), 'Cover from the comic archive',
            'Loading file cover…', 'File cover unavailable.');
        }
        q('#review-match-heading').textContent = seriesOnly ? 'Manual Import – Select Volume' : 'Match Comic';
        q('#review-match-name').textContent = seriesOnly
            ? `${files.length} selected ${files.length === 1 ? 'file' : 'files'}. Applying a volume attempts to match each issue again. Nothing is imported yet.`
            : files[0].name;
        q('#review-match-series-label').textContent = seriesOnly ? 'Volume' : 'Series';
        q('#review-volume-filter-label').hidden = !seriesOnly;
        volumeFilter.value = '';
        volumeFilter.disabled = true;
        q('#review-match-issue-label').hidden = seriesOnly;
        matchSeries.replaceChildren(new Option(seriesOnly ? 'Choose volume' : 'Choose series', ''));
        matchIssue.replaceChildren(new Option('Choose issue', ''));
        updateCatalogCover();
        matchSave.textContent = completedPath ? 'Confirm Import' : seriesOnly ? 'Apply Volume' : 'Save Match';
        matchSave.disabled = true;
        matchStatus.textContent = 'Loading library…';
        matchDialog.showModal();
        let loading = 0;
        const loadIssues = async (preferred = '') => {
            const current = ++loading;
            matchIssue.replaceChildren(new Option('Choose issue', ''));
            updateCatalogCover();
            matchSave.disabled = !seriesOnly || !matchSeries.value;
            matchStatus.textContent = '';
            if (seriesOnly || !matchSeries.value) return;
            matchStatus.textContent = 'Loading issues…';
            try {
                const {result} = await fetchAPI(`/volumes/${matchSeries.value}`, apiKey);
                if (!isCurrent() || current !== loading) return;
                for (const issue of result.issues) {
                    const details = [issue.title, issue.date].filter(Boolean).join(' · ');
                    matchIssue.add(new Option(`#${issue.issue_number}${details ? ` · ${details}` : ''}`, issue.id));
                }
                matchIssue.value = [...matchIssue.options].some(option => option.value === preferred) ? preferred : '';
                matchSave.disabled = !matchIssue.value;
                updateCatalogCover();
                matchStatus.textContent = result.issues.length ? '' : 'This series has no issues.';
            } catch {
                if (isCurrent() && current === loading) matchStatus.textContent = 'Could not load issues.';
            }
        };
        matchSeries.onchange = () => loadIssues(matchSeries.value === String(original.volume_id) ? String(original.issue_id || '') : '');
        matchIssue.onchange = () => { matchSave.disabled = !matchIssue.value; updateCatalogCover(); };
        matchSave.onclick = async () => {
            const volumeId = Number(matchSeries.value);
            const issueId = seriesOnly ? null : Number(matchIssue.value);
            matchDialog.close();
            if (completedPath) {
                const file = files[0];
                return applyReview([{label: file.name, run: () => request('POST', completedPath, {
                    token: file.token, volume_id: volumeId, issue_id: issueId
                })}]);
            }
            if (seriesOnly) {
                return applyReview([{label: 'Change volume', run: () => request('POST', '/activity/bundle-imports/volume', {
                    volume_id: volumeId, files: files.map(({id, token}) => ({id, token}))
                })}]);
            }
            await applyReview([{label: original.name, run: () => request('POST', importReviewFilePath(original), {
                action: 'match', token: original.token, volume_id: volumeId, issue_id: issueId
            })}], {id: original.id, issueId});
        };
        try {
            const {result} = await fetchAPI('/volumes', apiKey);
            if (!isCurrent()) return;
            const volumes = result.map(volume => ({id: String(volume.id),
                label: `${volume.title}${volume.year ? ` (${volume.year})` : ''}${volume.volume_number > 1 ? ` · Vol. ${volume.volume_number}` : ''}`}));
            const populateVolumes = async (preferred = matchSeries.value) => {
                const query = volumeFilter.value.trim().toLocaleLowerCase();
                const choices = volumes.filter(({label}) => label.toLocaleLowerCase().includes(query));
                matchSeries.replaceChildren(new Option(seriesOnly ? 'Choose volume' : 'Choose series', ''),
                    ...choices.map(({id, label}) => new Option(label, id)));
                matchSeries.value = choices.some(({id}) => id === preferred) ? preferred : '';
                await matchSeries.onchange();
                if (!choices.length) matchStatus.textContent = 'No matching volumes.';
            };
            if (seriesOnly) {
                volumeFilter.disabled = false;
                volumeFilter.oninput = () => populateVolumes();
            }
            await populateVolumes(files.every(file => file.volume_id === original.volume_id) ? String(original.volume_id) : '');
        } catch {
            if (isCurrent()) matchStatus.textContent = 'Could not load library series.';
        }
    }

    function addReviewItem(name, details, existing) {
        const item = document.createElement('li');
        const content = document.createElement('div');
        content.append(Object.assign(document.createElement('strong'), {textContent: name}),
            Object.assign(document.createElement('p'), {textContent: details}));
        if (existing) content.append(Object.assign(document.createElement('p'), {textContent: `In library: ${existing}`}));
        const controls = document.createElement('div');
        controls.className = 'import-file-actions';
        item.append(content, controls);
        reviewList.append(item);
        return controls;
    }

    function addFileButton(controls, label, detail, action, file) {
        const button = Object.assign(document.createElement('button'), {type: 'button', textContent: label});
        button.onclick = async () => {
            if (!busy && await confirmFile(label, detail, action === 'discard' || file.existing.length > 0)) {
                await applyReview([fileAction(file, action)]);
            }
        };
        controls.append(button);
    }

    async function applyReview(actions, savedMatch = null) {
        if (busy) return;
        busy = true;
        importReady.disabled = true;
        replaceAll.disabled = true;
        reviewList.querySelectorAll('button, input').forEach(control => control.disabled = true);
        q('#review-select-all').disabled = true;
        bulkEdit.disabled = true;
        reviewMessage.textContent = 'Working…';
        const {ok, updated} = await runImportReviewActions(actions, reviewMessage, () => refresh(reviewKeys), refreshError);
        const feedback = reviewMessage.textContent;
        if (updated) {
            if (ok && savedMatch) {
                const files = getEntries(reviewKeys).flatMap(entry => entry.files || []);
                const matched = files.find(file => file.id === savedMatch.id);
                if (matched?.can_import && matched.issue_id === savedMatch.issueId && !matched.existing.length
                    && !files.some(file => file !== matched && file.can_import && file.issue_id === matched.issue_id
                        && selectedFiles.has(file.id))) {
                    selectedFiles.add(matched.id);
                }
            }
            reviewMessage.textContent = '';
            renderReview();
            if (!ok) reviewMessage.textContent = feedback;
        }
        busy = false;
        q('#review-select-all').disabled = !updated;
        importReady.disabled = !updated;
        replaceAll.disabled = !updated;
        if (ok && !getEntries(reviewKeys).length) manual.close();
        return {ok, updated};
    }

    const guard = event => { if (busy) event.preventDefault(); };
    manual.addEventListener('cancel', guard);
    manual.querySelector('form').addEventListener('submit', guard);
    return {
        open(keys) {
            if (!busy && !manual.open) openReview(keys);
        }
    };
}
