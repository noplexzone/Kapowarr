const missingRows = document.querySelector('#missing-issues');
const missingStatus = document.querySelector('#missing-status');
const missingRefresh = document.querySelector('#refresh-missing');
const missingPrevious = document.querySelector('#previous-page');
const missingNext = document.querySelector('#next-page');
const missingPageNumber = document.querySelector('#page-number');
const missingRecent = document.querySelector('#recently-released');
const missingFilters = document.querySelector('#missing-filters');
const missingSearch = document.querySelector('#missing-search');
const resetMissing = document.querySelector('#reset-missing-search');
const releaseDate = new Intl.DateTimeFormat(undefined, {dateStyle: 'medium', timeZone: 'UTC'});

function renderMissing(issues) {
	missingRows.replaceChildren(...issues.map(issue => {
		const row = document.createElement('tr');
		const series = document.createElement('a');
		series.href = `${url_base}/volumes/${issue.volume_id}`;
		series.textContent = `${issue.volume_title}${issue.volume_year ? ` (${issue.volume_year})` : ''}${issue.volume_number ? ` · Vol. ${issue.volume_number}` : ''}`;
		const issueLabel = document.createElement('span');
		issueLabel.textContent = `#${issue.issue_number}${issue.title ? ` — ${issue.title}` : ''}`;
		row.insertCell().append(series, issueLabel);
		const date = document.createElement('time');
		date.dateTime = issue.date;
		const day = new Date(`${issue.date}T00:00:00Z`);
		date.textContent = Number.isNaN(day.getTime()) ? issue.date : releaseDate.format(day);
		const search = document.createElement('a');
		search.href = `${series.href}/manual-search/${issue.id}`;
		search.textContent = 'Manual search';
		search.setAttribute('aria-label', `Manual search for ${issue.volume_title} #${issue.issue_number}`);
		row.insertCell().append(date, search);
		return row;
	}));
}

missingRecent.disabled = missingRefresh.disabled = missingPrevious.disabled = missingNext.disabled = true;
usingApiKey().then(apiKey => {
	if (!apiKey) return;
	let page = 0;
	let hasMore = false;
	let search = '';
	let recent = false;
	let busy = false;
	async function loadMissing(offset, nextSearch = search, nextRecent = recent) {
		if (busy) return;
		busy = true;
		missingRecent.disabled = missingRefresh.disabled = missingPrevious.disabled = missingNext.disabled = true;
		for (const control of missingFilters.elements) control.disabled = true;
		missingStatus.textContent = 'Loading missing issues…';
		try {
			const params = {recent: nextRecent, search: encodeURIComponent(nextSearch)};
			let data = await fetchAPI('/wanted/missing', apiKey, {...params, offset});
			if (!data) return;
			if (offset > 0 && !data.result.issues.length) {
				offset = 0;
				data = await fetchAPI('/wanted/missing', apiKey, {...params, offset});
				if (!data) return;
			}
			renderMissing(data.result.issues);
			page = offset;
			hasMore = data.result.has_more;
			search = nextSearch;
			recent = nextRecent;
			missingSearch.value = search;
			missingRecent.setAttribute('aria-pressed', String(recent));
			missingPageNumber.textContent = `Page ${page + 1}`;
			const total = data.result.total;
			missingStatus.textContent = total
				? `${total.toLocaleString()} ${total === 1 ? 'missing issue' : 'missing issues'}${search ? ` matching “${search}”` : ''}${recent ? ' in the last 30 days' : ''}.`
				: search ? `No missing issues match “${search}”${recent ? ' in the last 30 days' : ''}.`
				: recent ? 'No monitored issues released in the last 30 days are missing.'
				: 'No released, monitored issues are missing.';
		} catch {
			missingStatus.textContent = 'Could not load missing issues. Previous results are unchanged.';
		} finally {
			busy = false;
			for (const control of missingFilters.elements) control.disabled = false;
			missingRecent.disabled = missingRefresh.disabled = false;
			missingPrevious.disabled = page === 0;
			missingNext.disabled = !hasMore;
		}
	}
	missingRefresh.onclick = () => loadMissing(page);
	missingRecent.onclick = () => loadMissing(0, search, !recent);
	missingFilters.onsubmit = event => {
		event.preventDefault();
		loadMissing(0, missingSearch.value.trim());
	};
	resetMissing.onclick = () => loadMissing(0, '');
	missingPrevious.onclick = () => loadMissing(page - 1);
	missingNext.onclick = () => loadMissing(page + 1);
	loadMissing(0);
});
