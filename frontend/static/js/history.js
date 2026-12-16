const historyTable = document.querySelector('#history');
const historyEntry = document.querySelector('.pre-build-els .history-entry');
const historyFilters = document.querySelector('#history-filters');
const historyStatus = document.querySelector('#history-status');
const previousPage = document.querySelector('#previous-page');
const nextPage = document.querySelector('#next-page');
const pageNumber = document.querySelector('#page-number');
const refreshHistory = document.querySelector('#refresh-button');
const clearHistory = document.querySelector('#clear-button');
const resetFilters = document.querySelector('#reset-history-filters');
const historyDate = new Intl.DateTimeFormat(undefined, {dateStyle: 'medium', timeStyle: 'short', timeZone: 'UTC'});

let offset = 0;
let applied = {};
let hasMore = false;
let busy = false;

function syncHistoryControls() {
	for (const input of historyFilters.elements) input.disabled = busy;
	refreshHistory.disabled = busy;
	previousPage.disabled = busy || offset === 0;
	nextPage.disabled = busy || !hasMore;
	clearHistory.disabled = busy || Object.keys(applied).length > 0 || !historyTable.rows.length;
}

function renderHistory(rows) {
	const entries = rows.map(row => {
		const entry = historyEntry.cloneNode(true);
		const title = entry.querySelector('.history-item');
		const volume = row.volume_title ? `${url_base}/volumes/${row.volume_id}` : null;
		title.textContent = row.volume_title
			? row.issue_number == null ? row.volume_title : `${row.volume_title} #${row.issue_number}`
			: row.web_title || row.file_title || 'Unknown item';
		if (volume) title.href = volume;

		const details = entry.querySelector('dl');
		function detail(label, value) {
			if (!value) return;
			const term = document.createElement('dt');
			const description = document.createElement('dd');
			term.textContent = label;
			description.append(value);
			details.append(term, description);
		}
		const releaseName = [row.web_title, row.web_sub_title].filter(Boolean).join(' — ');
		let release = releaseName;
		if (typeof row.web_link === 'string' && /^https?:\/\//i.test(row.web_link)) {
			release = document.createElement('a');
			release.href = row.web_link;
			release.target = '_blank';
			release.rel = 'noopener noreferrer';
			release.textContent = releaseName || 'Open release';
		}
		detail('Release', release);
		detail('File', row.file_title);
		detail('Source', row.source);
		detail('Failure reason', row.failure_message);
		entry.querySelector('details').hidden = !details.childElementCount;

		entry.cells[1].textContent = row.success == null ? 'Unknown' : row.success ? 'Success' : 'Failed';
		if (row.success != null && !row.success && volume && row.issue_number != null) {
			const retry = document.createElement('a');
			retry.href = `${volume}/manual-search/${row.issue_id}`;
			retry.textContent = 'Manual search';
			entry.cells[1].append(document.createElement('br'), retry);
		}
		const date = new Date(row.downloaded_at * 1000);
		const time = entry.querySelector('time');
		if (Number.isFinite(date.getTime())) {
			time.dateTime = date.toISOString();
			time.textContent = historyDate.format(date);
		} else time.textContent = 'Unknown';
		return entry;
	});
	historyTable.replaceChildren(...entries);
}

async function loadHistory(apiKey, page = offset, filters = applied) {
	if (busy) return;
	if (filters.start && filters.end && filters.start > filters.end) {
		historyStatus.textContent = 'The through date must be on or after the from date.';
		return;
	}
	busy = true;
	syncHistoryControls();
	historyStatus.textContent = 'Loading history…';
	try {
		const params = Object.fromEntries(Object.entries(filters).map(([key, value]) => [key, encodeURIComponent(value)]));
		let data = await fetchAPI('/activity/history', apiKey, {...params, offset: page});
		if (!data) return;
		if (page > 0 && !data.result.length) {
			page = 0;
			data = await fetchAPI('/activity/history', apiKey, {...params, offset: page});
			if (!data) return;
		}
		renderHistory(data.result);
		offset = page;
		applied = filters;
		hasMore = data.has_more;
		pageNumber.textContent = `Page ${offset + 1}`;
		historyStatus.textContent = data.result.length ? ''
			: Object.keys(applied).length ? 'No entries match these filters.' : 'No download history.';
	} catch {
		historyStatus.textContent = 'Could not load download history. The previous results are unchanged.';
	} finally {
		for (const input of historyFilters.elements) if (input.name) input.value = applied[input.name] ?? '';
		busy = false;
		syncHistoryControls();
	}
}

async function deleteHistory(apiKey) {
	if (clearHistory.disabled || !window.confirm('Clear all Kapowarr download history? This does not change the download client.')) return;
	busy = true;
	syncHistoryControls();
	try {
		const response = await sendAPI('DELETE', '/activity/history', apiKey);
		if (!response) return;
	} catch {
		historyStatus.textContent = 'Could not clear download history. Try again.';
		return;
	} finally {
		busy = false;
		syncHistoryControls();
	}
	renderHistory([]);
	offset = 0;
	hasMore = false;
	pageNumber.textContent = 'Page 1';
	await loadHistory(apiKey);
}

syncHistoryControls();
usingApiKey().then(apiKey => {
	if (!apiKey) return;
	refreshHistory.onclick = () => loadHistory(apiKey);
	clearHistory.onclick = () => deleteHistory(apiKey);
	previousPage.onclick = () => loadHistory(apiKey, offset - 1);
	nextPage.onclick = () => loadHistory(apiKey, offset + 1);
	historyFilters.onsubmit = event => {
		event.preventDefault();
		const fields = [...new FormData(historyFilters)].map(([key, value]) => [key, value.trim()]);
		loadHistory(apiKey, 0, Object.fromEntries(fields.filter(([, value]) => value)));
	};
	resetFilters.onclick = () => loadHistory(apiKey, 0, {});
	loadHistory(apiKey);
});
