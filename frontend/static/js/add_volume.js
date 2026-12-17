const SearchEls = {
	pre_build: {
		search_entry: document.querySelector('.pre-build-els .search-entry')
	},
	search_bar: {
		bar: document.querySelector('.search-bar'),
		cancel: document.querySelector('#search-cancel-button'),
		input: document.querySelector('#search-input')
	},
	search_results: document.querySelector('#search-results'),
	filtered_empty: document.querySelector('#search-filter-empty'),
	msgs: {
		blocked: document.querySelector('#search-blocked'),
		failed: document.querySelector('#search-failed'),
		rate_limited: document.querySelector('#search-rate-limited'),
		empty: document.querySelector('#search-empty'),
		explain: document.querySelector('#search-explain'),
		loading: document.querySelector('#search-loading')
	},
	filters: {
		tpb: document.querySelector('#filter-tpb'),
		translations: document.querySelector('#filter-translations'),
		publisher: document.querySelector('#filter-publisher'),
		volume_number: document.querySelector('#filter-volume-number'),
		year: document.querySelector('#filter-year'),
		issue_count: document.querySelector('#filter-issue-count')
	}
};

//
// Searching
//
function addAlreadyAdded(entry, id) {
	entry.onclick = e => window.location.href = `${url_base}/volumes/${id}`;

	const title = entry.querySelector('h2');
	const aa_icon = document.createElement('img');
	aa_icon.src = `${url_base}/static/img/check_circle.svg`;
	aa_icon.alt = 'Volume is already added';
	title.appendChild(aa_icon);
};

function buildResults(results, api_key) {
	SearchEls.search_results
        .querySelectorAll('button:not(.filter-bar)')
        .forEach(e => e.remove());
	results.forEach(result => {
		const entry = SearchEls.pre_build.search_entry.cloneNode(true);
		entry.dataset.title =
		entry.ariaLabel =
			result.year !== null
            ? `${result.title} (${result.year})`
            : result.title;
		entry.dataset.cover = result.cover_link;
		entry.dataset.comicvine_id = result.comicvine_id;
		entry.dataset._translated = result.translated;
		entry.dataset._title = result.title;
		entry.dataset._year = result.year;
		entry.dataset._volume_number = result.volume_number;
		entry.dataset._publisher = result.publisher || '';
		entry.dataset._issue_count = result.issue_count;
		entry.dataset.tpb = result.is_tpb === true;

		// Only allow adding volume if it isn't already added
		if (result.already_added === null)
			entry.onclick = () => openAddVolume(result, api_key, id => addAlreadyAdded(entry, id), entry);

		entry.querySelector('img').src = result.cover_link;

		const title = entry.querySelector('h2');
		title.innerText = result.title;

		if (result.year !== null) {
			const year = document.createElement("span");
			year.innerText = ` (${result.year})`;
			title.appendChild(year);
		};

		if (result.already_added !== null)
			addAlreadyAdded(entry, result.already_added);

		const tags = entry.querySelector('.entry-tags');

		if (result.volume_number !== null) {
			const volume_number = document.createElement('p');
			volume_number.innerText = `Volume ${result.volume_number}`;
			tags.appendChild(volume_number);
		};

		const publisher = document.createElement('p');
		publisher.innerText = result.publisher || 'Publisher Unknown';
		tags.appendChild(publisher);

		const issue_count = document.createElement('p');
		issue_count.innerText = `${result.issue_count} issues`;
		tags.appendChild(issue_count);

		const info_link = document.createElement('a');
		info_link.href = result.site_url;
		info_link.innerText = 'Link';
		info_link.onclick = e => e.stopImmediatePropagation();
		tags.appendChild(info_link);

		if (result.aliases.length) {
			const aliases = entry.querySelector('.entry-aliases');
			result.aliases.forEach(alias_text => {
				const alias = document.createElement('p');
				alias.innerText = alias_text;
				aliases.appendChild(alias);
			});
		};

		entry.querySelectorAll('.entry-description, .entry-spare-description')
            .forEach(
                d => d.innerHTML = result.description
            );

		SearchEls.search_results.appendChild(entry);
	});

	// Fill filters
	const years = new Set(results.map(r => r.year).sort());
	SearchEls.filters.year.innerHTML = '';
	const all_years_option = document.createElement('option');
	all_years_option.value = '';
	all_years_option.innerText = 'All Years';
	all_years_option.selected = true;
	SearchEls.filters.year.appendChild(all_years_option);

	years.forEach(y => {
		const entry = document.createElement('option');
		if (y === null) {
			entry.value = y;
			entry.innerText = '(No Year)';
		} else {
			entry.value = entry.innerText = y;
		};
		SearchEls.filters.year.appendChild(entry);
	});

	const issue_counts = new Set(results
        .map(r => r.issue_count)
        .sort((a, b) => a - b)
    );
	SearchEls.filters.issue_count.innerHTML = '';
	const all_issue_counts_option = document.createElement('option');
	all_issue_counts_option.value = '';
	all_issue_counts_option.innerText = 'All Issue Counts';
	all_issue_counts_option.selected = true;
	SearchEls.filters.issue_count.appendChild(all_issue_counts_option);
	const one_higher_issue_counts_option = document.createElement('option');
	one_higher_issue_counts_option.value = '>1 issues';
	one_higher_issue_counts_option.innerText = '>1 issues';
	SearchEls.filters.issue_count.appendChild(one_higher_issue_counts_option);

	issue_counts.forEach(ic => {
		const entry = document.createElement('option');
		entry.value = entry.innerText = `${ic} issues`;
		SearchEls.filters.issue_count.appendChild(entry);
	});

	const volume_numbers = new Set(results
        .map(r => r.volume_number)
        .sort((a, b) => a - b)
    );
	SearchEls.filters.volume_number.innerHTML = '';
	const all_volume_numbers_option = document.createElement('option');
	all_volume_numbers_option.value = '';
	all_volume_numbers_option.innerText = 'All Volume Numbers';
	all_volume_numbers_option.selected = true;
	SearchEls.filters.volume_number.appendChild(all_volume_numbers_option);

	volume_numbers.forEach(vn => {
		const entry = document.createElement('option');
		entry.value = entry.innerText = `Volume ${vn}`;
		SearchEls.filters.volume_number.appendChild(entry);
	});

	const publishers = new Set(results.map(r => r.publisher).sort());
	SearchEls.filters.publisher.innerHTML = '';
	const all_publishers_option = document.createElement('option');
	all_publishers_option.value = '';
	all_publishers_option.innerText = 'All Publishers';
	all_publishers_option.selected = true;
	SearchEls.filters.publisher.appendChild(all_publishers_option);

	publishers.forEach(pub => {
		const entry = document.createElement('option');
		entry.value = entry.innerText = pub;
		SearchEls.filters.publisher.appendChild(entry);
	});

    processURLFilters();
	applyFilters();
};

let activeSearch;
const rootCheckSignal = AbortSignal.timeout(5000);
const rootCheck = usingApiKey(true, rootCheckSignal)
	.then(apiKey => apiKey && fetchAPI('/rootfolder', apiKey, {}, true, rootCheckSignal))
	.then(json => json?.result.length === 0)
	.catch(() => false);  // The add dialog checks again before allowing a write.

function showSearchState(state) {
	hide([...Object.values(SearchEls.msgs), SearchEls.search_results],
		[state === 'results' ? SearchEls.search_results : SearchEls.msgs[state]]);
}

async function search(saveHistory = true) {
	const query = SearchEls.search_bar.input.value.trim();
	if (saveHistory) setURLParams(query);
	activeSearch?.abort();
	activeSearch = undefined;
	if (!query) {
		showSearchState('explain');
		if (await rootCheck && !activeSearch) showSearchState('blocked');
		return;
	}

	const request = activeSearch = new AbortController();
	const timeout = setTimeout(() => request.abort(), 20000);
	showSearchState('loading');
	try {
		const noRootFolders = await rootCheck;
		if (activeSearch !== request) return;
		if (noRootFolders) {
			showSearchState('blocked');
			return;
		}
		const apiKey = await usingApiKey(true, request.signal);
		if (activeSearch !== request) return;
		if (!apiKey) throw new Error('API key unavailable');
		const json = await searchCatalog(query, apiKey, request.signal);
		if (activeSearch !== request) return;
		buildResults(json.result, apiKey);
		showSearchState(json.result.length ? 'results' : 'empty');
	} catch (error) {
		if (activeSearch !== request) return;
		if (error.status === 509 || error.status === 429) {
			showSearchState('rate_limited');
			return;
		}
		document.querySelector('#search-error-message').textContent = request.signal.aborted
			? 'The search timed out. Try again.'
			: error.status === 400
				? 'Check the Comic Vine API key in Settings → General, then try again.'
				: 'Could not search Comic Vine. Check your connection or try again shortly.';
		showSearchState('failed');
	} finally {
		clearTimeout(timeout);
		if (activeSearch === request) activeSearch = undefined;
	}
}

function applyFilters() {
	const translation = SearchEls.filters.translations.value,
		tpb = SearchEls.filters.tpb.value,
		year = SearchEls.filters.year.value,
		issue_count = (
			SearchEls.filters.issue_count.value || ' issues'
		).split(' issues')[0],
		volume_number = (
			SearchEls.filters.volume_number.value || 'Volume '
			).split('Volume ')[1],
		publisher = SearchEls.filters.publisher.value;

	let filter = '';

	if (translation === 'only-english')
		filter += '[data-_translated="false"]';
	if (tpb === 'hide')
		filter += ':not([data-tpb="true"])';
	if (year !== '')
		filter += `[data-_year="${year}"]`;
	if (issue_count === '>1')
		filter += `:not([data-_issue_count="0"]):not([data-_issue_count="1"])`
	else if (issue_count !== '')
		filter += `[data-_issue_count="${issue_count}"]`;
	if (volume_number !== '')
		filter += `[data-_volume_number="${volume_number}"]`;
	if (publisher !== '')
		filter += `[data-_publisher="${CSS.escape(publisher)}"]`;

	const entries = SearchEls.search_results.querySelectorAll('.search-entry');
	const visible = SearchEls.search_results.querySelectorAll(`.search-entry${filter}`);
	hide(entries, visible);
	SearchEls.filtered_empty.classList.toggle('hidden', !entries.length || !!visible.length);
};

//
// URL params
//
const filterParams = {t: 'translations', y: 'year', i: 'issue_count',
	v: 'volume_number', p: 'publisher', tpb: 'tpb'};

function setURLParams(query, replace = false) {
	const params = new URLSearchParams();
	if (query) {
		params.set('q', query);
		for (const [param, filter] of Object.entries(filterParams)) {
			const value = SearchEls.filters[filter].value;
			if (value) params.set(param, value);
		}
	}
	const path = window.location.pathname + (params.size ? `?${params}` : '');
	if (path !== window.location.pathname + window.location.search) {
		if (replace) history.replaceState(null, '', path);
		else history.pushState(null, '', path);
	}
}

function processURLFilters() {
	const params = new URLSearchParams(window.location.search);
	const prefs = getLocalStorage('translated_filter', 'add_volume_tpb_filter');
	for (const [param, filter] of Object.entries(filterParams)) {
		const select = SearchEls.filters[filter];
		const fallback = filter === 'translations' ? prefs.translated_filter
			: filter === 'tpb' ? prefs.add_volume_tpb_filter : '';
		const value = params.get(param) ?? fallback;
		select.value = [...select.options].some(option => option.value === value)
			? value : select.options[0]?.value ?? '';
	}
}

function processURLParams() {
	SearchEls.search_bar.input.value = new URLSearchParams(window.location.search).get('q') ?? '';
	processURLFilters();
	search(false);
}

SearchEls.search_bar.cancel.onclick = () => {
	SearchEls.search_bar.input.value = '';
	search();
	processURLFilters();
	SearchEls.search_bar.input.focus();
};
SearchEls.search_bar.bar.onsubmit = event => {
	event.preventDefault();
	search();
};
document.querySelector('#search-retry-button').onclick = () => {
	SearchEls.search_bar.input.focus();
	processURLParams();
};

for (const select of Object.values(SearchEls.filters)) {
	select.onchange = () => {
		setLocalStorage({translated_filter: SearchEls.filters.translations.value,
			add_volume_tpb_filter: SearchEls.filters.tpb.value});
		applyFilters();
		setURLParams(new URLSearchParams(window.location.search).get('q'), true);
	};
}

window.addEventListener('popstate', processURLParams);
processURLParams();
