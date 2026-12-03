const missingRows = document.querySelector('#missing-issues');
const missingStatus = document.querySelector('#missing-status');
const missingRefresh = document.querySelector('#refresh-missing');
const missingPrevious = document.querySelector('#previous-page');
const missingNext = document.querySelector('#next-page');
const missingPageNumber = document.querySelector('#page-number');

function renderMissing(issues) {
	missingRows.replaceChildren(...issues.map(issue => {
		const row = document.createElement('tr');
		const series = document.createElement('a');
		series.href = `${url_base}/volumes/${issue.volume_id}`;
		series.textContent = `${issue.volume_title}${issue.volume_year ? ` (${issue.volume_year})` : ''} · Vol. ${issue.volume_number || 1}`;
		row.insertCell().append(series);
		row.insertCell().textContent = `#${issue.issue_number}${issue.title ? ` — ${issue.title}` : ''}`;
		row.insertCell().textContent = issue.date;
		const search = document.createElement('a');
		search.href = `${series.href}/manual-search/${issue.id}`;
		search.textContent = 'Manual search';
		search.setAttribute('aria-label', `Manual search for ${issue.volume_title} #${issue.issue_number}`);
		row.insertCell().append(search);
		return row;
	}));
}

missingRefresh.disabled = missingPrevious.disabled = missingNext.disabled = true;
usingApiKey().then(apiKey => {
	if (!apiKey) return;
	let page = 0;
	let hasMore = false;
	async function loadMissing(offset) {
		missingRefresh.disabled = missingPrevious.disabled = missingNext.disabled = true;
		missingStatus.textContent = 'Loading missing issues…';
		try {
			let data = await fetchAPI('/wanted/missing', apiKey, {offset});
			if (!data) return;
			if (offset > 0 && !data.result.issues.length) {
				offset = 0;
				data = await fetchAPI('/wanted/missing', apiKey, {offset});
				if (!data) return;
			}
			renderMissing(data.result.issues);
			page = offset;
			hasMore = data.result.has_more;
			missingPageNumber.textContent = `Page ${page + 1}`;
			missingStatus.textContent = data.result.issues.length ? '' : 'No released, monitored issues are missing.';
		} catch {
			missingStatus.textContent = 'Could not load missing issues. Try Refresh.';
		} finally {
			missingRefresh.disabled = false;
			missingPrevious.disabled = page === 0;
			missingNext.disabled = !hasMore;
		}
	}
	missingRefresh.onclick = () => loadMissing(page);
	missingPrevious.onclick = () => loadMissing(page - 1);
	missingNext.onclick = () => loadMissing(page + 1);
	loadMissing(0);
});
