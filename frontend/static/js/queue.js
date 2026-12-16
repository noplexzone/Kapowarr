const q = selector => document.querySelector(selector);
const queue = q('#queue');
const removal = q('#queue-remove-dialog');
const refreshButton = q('#queue-refresh');
const selectAll = q('#queue-select-all');
const removeSelected = q('#queue-remove-selected');
const importSelected = q('#queue-import-selected');
const removeConfirm = q('#queue-remove-confirm');
const rows = new Map();
const selected = new Set();

let apiKey, refresh, refreshAgain, loaded, importReview, statusTooltip;

const canReview = entry => entry.files || (entry.type === 'sabnzbd' && entry.status === 'needs import');
const canBlock = entry => !entry.files && (entry.type !== 'sabnzbd' ||
    entry.status === 'needs import' || (entry.status === 'failed' && Boolean(entry.failure_message)));
const queuePath = entry => `/activity/queue/${entry.id}`;

function selectionState() {
    selectAll.disabled = !rows.size;
    selectAll.checked = rows.size > 0 && selected.size === rows.size;
    selectAll.indeterminate = selected.size > 0 && !selectAll.checked;
    removeSelected.disabled = !selected.size;
    importSelected.disabled = ![...selected].some(key => canReview(rows.get(key).entry));
    q('#empty-window').hidden = !loaded || rows.size > 0;
}

function setStatus(row, status, detail) {
    const label = status.charAt(0).toUpperCase() + status.slice(1);
    const text = detail ? `${label}: ${detail}` : label;
    const tooltip = row.querySelector('.import-message');
    const icon = row.querySelector('.queue-status');
    tooltip.textContent = text;
    icon.setAttribute('aria-label', text);
    if (!tooltip.showPopover) icon.parentElement.title = text;
    if (statusTooltip === tooltip) positionStatusTooltip();
    row.dataset.tone = detail || ['failed', 'needs import'].includes(status) ? 'attention' :
        ['downloading', 'importing', 'extracting'].includes(status) ? 'active' : 'idle';
}

function hideStatusTooltip() {
    statusTooltip?.hidePopover();
    statusTooltip = null;
}

function positionStatusTooltip() {
    if (!statusTooltip) return;
    const wrap = statusTooltip.parentElement;
    const anchor = wrap.getBoundingClientRect();
    const table = queue.closest('.queue-table').getBoundingClientRect();
    const viewport = document.documentElement;
    if (wrap.hidden || !wrap.isConnected || anchor.bottom <= Math.max(0, table.top) ||
        anchor.top >= Math.min(viewport.clientHeight, table.bottom) || anchor.right <= table.left || anchor.left >= table.right) {
        hideStatusTooltip();
        return;
    }
    const width = statusTooltip.offsetWidth, height = statusTooltip.offsetHeight;
    const left = Math.max(8, Math.min(anchor.left, viewport.clientWidth - width - 8));
    const top = anchor.bottom + height <= viewport.clientHeight - 8 ? anchor.bottom : anchor.top - height;
    statusTooltip.style.left = `${left}px`;
    statusTooltip.style.top = `${Math.max(8, top)}px`;
}

function wireStatusTooltip(row) {
    const wrap = row.querySelector('.status-wrap');
    const icon = wrap.querySelector('.queue-status');
    const tooltip = wrap.querySelector('.import-message');
    if (!tooltip.showPopover) return;
    const show = () => {
        if (statusTooltip !== tooltip) {
            hideStatusTooltip();
            tooltip.showPopover();
            statusTooltip = tooltip;
        }
        positionStatusTooltip();
    };
    const hide = () => {
        if (statusTooltip === tooltip && !wrap.matches(':hover, :focus-within')) hideStatusTooltip();
    };
    wrap.addEventListener('pointerenter', event => { if (event.pointerType !== 'touch') show(); });
    wrap.addEventListener('pointerleave', hide);
    icon.addEventListener('focus', show);
    icon.addEventListener('blur', () => { if (statusTooltip === tooltip && !wrap.matches(':hover')) hideStatusTooltip(); });
}

window.addEventListener('scroll', positionStatusTooltip, {capture: true, passive: true});
window.addEventListener('resize', positionStatusTooltip);
document.addEventListener('keydown', event => { if (event.key === 'Escape') hideStatusTooltip(); });

function renderRow(key, entry) {
    let row = rows.get(key)?.row;
    if (!row) {
        row = q('.pre-build-els .queue-entry').cloneNode(true);
        wireStatusTooltip(row);
        const checkbox = row.querySelector('.select-entry');
        checkbox.onchange = () => {
            if (checkbox.checked) selected.add(key);
            else selected.delete(key);
            selectionState();
        };
        row.querySelector('.remove-dl').onclick = () => openRemove([rows.get(key).entry]);
        row.querySelector('.import-dl').onclick = () => {
            const current = rows.get(key)?.entry;
            if (current && canReview(current)) importReview.open([key]);
        };
        if (entry.files || entry.type === 'sabnzbd') {
            row.querySelectorAll('.move-up-dl, .move-down-dl').forEach(button => button.remove());
        } else {
            row.dataset.reorderable = 'true';
            for (const [direction, offset] of [['up', -1], ['down', 1]]) {
                row.querySelector(`.move-${direction}-dl`).onclick = async () => {
                    const index = [...queue.querySelectorAll('tr[data-id]')].indexOf(row) + offset;
                    try { await request('PUT', queuePath(entry), {}, {index}); }
                    catch { pageMessage('Could not move this download. Refresh the queue to check its position.'); return; }
                    refreshQueue();
                };
            }
        }
        if (entry.files) row.dataset.group = entry.group;
        else row.dataset.id = entry.id;
    }
    rows.set(key, {row, entry});
    row.dataset.status = entry.status;
    const checkbox = row.querySelector('.select-entry');
    checkbox.checked = selected.has(key);
    checkbox.setAttribute('aria-label', `Select ${entry.title}`);

    const title = row.querySelector('.title-column a');
    title.textContent = entry.title;
    title.href = `${url_base}/volumes/${entry.volume_id}`;
    const source = row.querySelector('.source-column a');
    const name = entry.uploaded ? 'Browser upload' : entry.files ? 'Direct download' : entry.source_name || '';
    source.textContent = entry.type === 'sabnzbd' ? name : name.charAt(0).toUpperCase() + name.slice(1);
    if (entry.web_link) source.href = entry.web_link;
    else source.removeAttribute('href');
    source.title = [entry.web_title, entry.web_sub_title].filter(Boolean).join('\n');
    const fallback = {
        'not found in sabnzbd': 'This job is not in SABnzbd queue or history. Kapowarr will keep checking.',
        'needs import': 'This download could not be imported.',
        'status unavailable': 'Could not check download status. Kapowarr will keep trying.'
    };
    const detail = entry.import_message || entry.warning_message || entry.failure_message || fallback[entry.status];
    const needsAttention = ['needs import', 'failed', 'status unavailable', 'not found in sabnzbd'].includes(entry.status);
    const blocker = row.querySelector('.queue-blocker');
    blocker.textContent = detail || 'Download failed.';
    // Import holds use the orange status icon; other errors keep their inline message.
    const importHold = entry.status === 'needs import';
    blocker.hidden = !needsAttention || importHold;
    row.querySelector('.status-wrap').hidden = needsAttention && !importHold;
    setStatus(row, entry.status, detail);
    const checkClient = entry.type === 'sabnzbd' && needsAttention && (entry.status !== 'needs import' || entry.mapping_blocked);
    const clientHelp = row.querySelector('.client-help');
    clientHelp.hidden = !checkClient;
    clientHelp.textContent = entry.mapping_blocked ? 'Check completed folder mapping' : 'Check download client';
    clientHelp.hash = entry.mapping_blocked ? 'remote-path-mappings' : '';
    const action = row.querySelector('.import-dl');
    action.hidden = !canReview(entry);
    action.textContent = entry.uploaded ? 'Review uploaded files' : entry.files ? 'Review unmatched files' : 'Review Import';
    row.querySelector('.queue-size').textContent = entry.files || entry.size < 0 ? '—' : convertSize(entry.size, 1);
    row.querySelector('.queue-speed').textContent = entry.files ? '—' : `${minDecimalPoints(Math.round(entry.speed / 100000) / 10, 2)} MB/s`;
    row.querySelector('.queue-progress').textContent = entry.files ? '—' : entry.size === -1 && entry.type !== 'sabnzbd'
        ? convertSize(entry.progress, 1) : `${minDecimalPoints(Math.round(entry.progress * 10) / 10, 2)}%`;
    return row;
}

function pageMessage(text) {
    const status = q('#bundle-load-error');
    status.textContent = text;
    status.hidden = !text;
}

function refreshQueue(recheck = false) {
    if (refresh) {
        if (recheck) refreshAgain = true;
        return refresh;
    }
    refreshButton.disabled = true;
    refresh = (async () => {
        do {
            refreshAgain = false;
            try {
                const [downloads, staged] = await Promise.all([
                    fetchAPI('/activity/queue', apiKey), fetchAPI('/activity/bundle-imports', apiKey)
                ]);
                const entries = new Map(downloads.result.map(entry => [`job:${entry.id}`, entry]));
                for (const file of staged.result) {
                    const key = `bundle:${file.group}`;
                    if (!entries.has(key)) entries.set(key, {...file, files: [], status: 'needs import'});
                    entries.get(key).files.push(file);
                }
                for (const entry of entries.values()) {
                    if (entry.files) {
                        const reasons = [...new Set(entry.files.map(file => file.reason).filter(Boolean))];
                        entry.import_message = reasons.length ? reasons.join(' ') : 'Staged files require a manual match.';
                    }
                }
                for (const [key, {row}] of rows) {
                    if (!entries.has(key)) {
                        if (statusTooltip && row.contains(statusTooltip)) hideStatusTooltip();
                        row.remove();
                        rows.delete(key);
                        selected.delete(key);
                    }
                }
                let next = queue.firstElementChild;
                for (const [key, entry] of entries) {
                    const row = renderRow(key, entry);
                    if (row !== next) queue.insertBefore(row, next);
                    next = row.nextElementSibling;
                }
                loaded = true;
                pageMessage('');
                updateActivityBadge(rows.size);
                selectionState();
            } catch {
                pageMessage('Could not refresh the queue. Previously loaded items are still shown.');
                return false;
            }
        } while (refreshAgain);
        return true;
    })().finally(() => {
        refresh = null;
        refreshButton.disabled = false;
    });
    return refresh;
}

const request = (...args) => importReviewRequest(apiKey, ...args);

function openRemove(entries) {
    const action = q('#queue-remove-action');
    const message = q('#queue-remove-message');
    const help = q('#queue-remove-help');
    q('#queue-remove-title').textContent = entries.length === 1
        ? `Are you sure you want to remove “${entries[0].title}” from the queue?`
        : `Are you sure you want to remove ${entries.length} selected queue entries?`;
    const methods = new Set(entries.map(entry => entry.files
        ? `Discard ${entry.files.length} staged file(s) from ${entry.title}. Library files will be kept.`
        : entry.type === 'sabnzbd' ? 'Stop tracking in Kapowarr. The SABnzbd job and files will be kept.'
        : 'Cancel the direct download and remove it from the queue.'));
    help.replaceChildren(...[...methods].map(text => Object.assign(document.createElement('li'), {textContent: text})));
    const eligible = entries.filter(canBlock).length;
    q('#queue-remove-action-label').textContent = entries.length === 1 ? 'Blocklist Release' : 'Blocklist Releases';
    for (const option of action.options) {
        option.disabled = option.value !== 'remove' && !eligible;
    }
    q('#queue-remove-action-help').textContent = !eligible ? 'No selected releases can be blocklisted from the queue.'
        : eligible < entries.length ? 'Blocklisting and replacement search apply only to eligible releases.'
        : 'Blocklisting prevents the release from being grabbed again. Choose Blocklist and Search to look for a replacement.';
    action.value = 'remove';
    message.textContent = '';
    removeConfirm.disabled = false;
    removeConfirm.onclick = async () => {
        removeConfirm.disabled = true;
        const choice = action.value;
        action.disabled = true;
        message.textContent = 'Removing…';
        const actions = entries.flatMap(entry => entry.files
            ? entry.files.map(file => ({label: file.name, run: () => request('POST', importReviewFilePath(file), {action: 'discard'})}))
            : [{label: entry.title, run: () => request('DELETE', queuePath(entry), {
                blocklist: choice !== 'remove' && canBlock(entry), search: choice === 'search' && canBlock(entry)
            })}]);
        const {ok} = await runImportReviewActions(actions, message, () => refreshQueue(true),
            'Action confirmed, but the queue could not be refreshed. Close and refresh before taking another action.');
        if (ok) removal.close();
        action.disabled = false;
        // Reopen review against current rows before attempting a partially applied batch again.
        removeConfirm.disabled = !ok;
    };
    removal.showModal();
}

const guardRemoval = event => { if (q('#queue-remove-action').disabled) event.preventDefault(); };
removal.addEventListener('cancel', guardRemoval);
removal.querySelector('form').addEventListener('submit', guardRemoval);

selectAll.onchange = () => {
    for (const [key, {row}] of rows) {
        if (selectAll.checked) selected.add(key);
        else selected.delete(key);
        row.querySelector('.select-entry').checked = selectAll.checked;
    }
    selectionState();
};
removeSelected.onclick = () => openRemove([...selected].map(key => rows.get(key).entry));
importSelected.onclick = () => importReview.open([...selected].filter(key => canReview(rows.get(key).entry)));

pageApiKey.then(key => {
    if (!key) return;
    apiKey = key;
    importReview = createImportReview({
        apiKey,
        getEntries: keys => keys.map(key => rows.get(key)?.entry).filter(entry => entry && canReview(entry)),
        onStaged: group => importReview.open([`bundle:${group}`]),
        refresh: () => refreshQueue(true)
    });
    refreshButton.onclick = () => refreshQueue();
    socket?.on('connect', () => refreshQueue(true));
    socket?.on('queue_added', () => refreshQueue(true));
    socket?.on('queue_ended', () => refreshQueue(true));
    socket?.on('queue_status', data => {
        const key = `job:${data.id}`;
        const current = rows.get(key);
        if (current) {
            renderRow(key, {...current.entry, ...data});
            selectionState();
        }
    });
    refreshQueue().then(updated => {
        const group = new URLSearchParams(window.location.hash.slice(1)).get('review');
        const key = `bundle:${group}`;
        if (updated && rows.get(key)?.entry.uploaded) importReview.open([key]);
    });
});
