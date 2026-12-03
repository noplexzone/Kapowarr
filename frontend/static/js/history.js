const historyTable = document.querySelector('#history');
const historyEntry = document.querySelector('.pre-build-els .history-entry');
const historyOutcome = document.querySelector('#history-outcome');
const historyStatus = document.querySelector('#history-status');
const previousPage = document.querySelector('#previous-page');
const nextPage = document.querySelector('#next-page');
const pageNumber = document.querySelector('#page-number');
const refreshHistory = document.querySelector('#refresh-button');
const clearHistory = document.querySelector('#clear-button');

let offset = 0;
let outcome = '';
let hasMore = false;
let busy = false;

function syncHistoryControls() {
	historyOutcome.disabled = refreshHistory.disabled = busy;
	previousPage.disabled = busy || offset === 0;
	nextPage.disabled = busy || !hasMore;
	clearHistory.disabled = busy || Boolean(outcome) || !historyTable.rows.length;
}

function renderHistory(rows) {
	const entries = rows.map(row => {
		const entry = historyEntry.cloneNode(true);
		const title = entry.cells[0].querySelector('a');
		if (row.web_link) title.href = row.web_link;
		title.textContent = row.web_title;
		title.title = [row.web_title, row.web_sub_title].filter(Boolean).join('\n\n');

		const file = entry.cells[1].querySelector('a');
		file.textContent = row.file_title;
		if (row.file_title && row.volume_id !== null) file.href = `${url_base}/volumes/${row.volume_id}`;
		entry.cells[2].textContent = row.source;
		const date = new Date(row.downloaded_at * 1000);
		entry.cells[3].textContent = date.toLocaleString('en-CA').slice(0, 10) + ' ' + date.toTimeString().slice(0, 5);
		entry.cells[4].textContent = row.success === null ? 'Unknown' : row.success ? 'Success'
			: row.failure_message ? `Failed — ${row.failure_message}` : 'Failed';
		return entry;
	});
	historyTable.replaceChildren(...entries);
}

async function loadHistory(apiKey, page = offset, filter = outcome) {
	if (busy) return;
	busy = true;
	syncHistoryControls();
	historyStatus.textContent = 'Loading history…';
	try {
		const params = filter ? {offset: page, outcome: filter} : {offset: page};
		let data = await fetchAPI('/activity/history', apiKey, params);
		if (!data) return;
		// Another session may have cleared history while this page was open.
		if (page > 0 && !data.result.length) {
			page = 0;
			data = await fetchAPI('/activity/history', apiKey, {...params, offset: page});
			if (!data) return;
		}
		renderHistory(data.result);
		offset = page;
		outcome = filter;
		hasMore = data.has_more;
		pageNumber.textContent = `Page ${offset + 1}`;
		historyStatus.textContent = data.result.length ? ''
			: outcome ? 'No entries match this outcome.' : 'No download history.';
	} catch {
		historyStatus.textContent = 'Could not load download history. Try Refresh.';
	} finally {
		historyOutcome.value = outcome;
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
	refreshHistory.onclick = () => loadHistory(apiKey);
	clearHistory.onclick = () => deleteHistory(apiKey);
	previousPage.onclick = () => loadHistory(apiKey, offset - 1);
	nextPage.onclick = () => loadHistory(apiKey, offset + 1);
	historyOutcome.onchange = () => loadHistory(apiKey, 0, historyOutcome.value);
	loadHistory(apiKey);
});
