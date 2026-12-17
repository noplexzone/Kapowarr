const library_els = {
	pages: {
		loading: document.querySelector('#loading-library'),
		empty: document.querySelector('#empty-library'),
		view: document.querySelector('#library-container'),
	},
	views: {
		list: document.querySelector('#list-library'),
		table: document.querySelector('#table-library'),
	},
	view_options: {
		sort: document.querySelector('#sort-button'),
		view: document.querySelector('#view-button'),
		filter: document.querySelector('#filter-button')
	},
	task_buttons: {
		update_all: document.querySelector('#updateall-button')
	},
	search: {
		clear: document.querySelector('#clear-search'),
		container: document.querySelector('#search-container'),
		input: document.querySelector('#search-input')
	},
	stats: {
		volume_count: document.querySelector('#volume-count'),
		volume_monitored_count: document.querySelector('#volume-monitored-count'),
		volume_unmonitored_count: document.querySelector('#volume-unmonitored-count'),
		issue_count: document.querySelector('#issue-count'),
		issue_download_count: document.querySelector('#issue-download-count'),
		file_count: document.querySelector('#file-count'),
		total_file_size: document.querySelector('#total-file-size')
	},
	mass_edit: {
		bar: document.querySelector('.action-bar'),
		button: document.querySelector('#massedit-button'),
		toggle: document.querySelector('#massedit-toggle'),
		select_all: document.querySelector('#selectall-input'),
		cancel: document.querySelector('#cancel-massedit'),
		progress: document.querySelector("#massedit-progress")
	}
};

const pre_build_els = {
	poster: document.querySelector('.pre-build-els .library-poster'),
	table_entry: document.querySelector('.pre-build-els .table-entry')
};

function showLibraryPage(el) {
	hide(Object.values(library_els.pages), [el]);
};

class LibraryEntry {
	constructor(id, api_key) {
		this.id = id;
		this.api_key = api_key;
		this.list_entry = library_els.views.list.querySelector(`.vol-${id}`);
		this.table_entry = library_els.views.table.querySelector(`.vol-${id}`);
	};

	setMonitored(monitored) {
		sendAPI('PUT', `/volumes/${this.id}`, this.api_key, {}, {
			monitored: monitored
		})
		.then(response => {
			const monitored_button = this.table_entry.querySelector('.table-monitored');
			monitored_button.onclick = e => new LibraryEntry(this.id, this.api_key)
				.setMonitored(!monitored);

			if (monitored) {
				this.list_entry.setAttribute('monitored', '');
				setIcon(monitored_button, icons.monitored, 'Monitored');

			} else {
				this.list_entry.removeAttribute('monitored');
				setIcon(monitored_button, icons.unmonitored, 'Unmonitored');
			};
		});
	};

	getProgress() {
		return this.list_entry.querySelector('.list-prog-num').textContent
			.split("/")
			.map(n => parseInt(n));
	};

	setProgressBar(
		downloaded_count,
		total_count
	) {
		downloaded_count = Math.min(downloaded_count, total_count);

		const progress = total_count ? downloaded_count / total_count * 100 : 0;
		const list_bar = this.list_entry.querySelector('.list-prog-bar'),
			table_bar = this.table_entry.querySelector('.table-prog-bar');

		this.list_entry.querySelector('.list-prog-num').innerText =
		this.table_entry.querySelector('.table-prog-num').innerText =
			`${downloaded_count}/${total_count}`;
		for (const bar of [list_bar, table_bar])
			bar.parentElement.title = `${downloaded_count} of ${total_count} monitored issues downloaded`;

		list_bar.style.width =
		table_bar.style.width =
			`${progress}%`;

		const fill = progress === 100 ? '--library-progress-complete'
			: this.list_entry.hasAttribute('monitored') ? '--library-progress-fill'
			: '--library-progress-unmonitored';
		list_bar.style.backgroundColor = table_bar.style.backgroundColor = `var(${fill})`;

		return;
	};
};

function populateLibrary(volumes, api_key) {
	library_els.views.list.querySelectorAll('.library-poster').forEach(
		e => e.remove()
	);
	library_els.views.table.innerHTML = '';
	const space_taker = document.querySelector('.space-taker');

	const list_fragment = document.createDocumentFragment(),
		table_fragment = document.createDocumentFragment();

	volumes.forEach(volume => {
		const poster = pre_build_els.poster.cloneNode(true),
			list_entry = poster.querySelector('.list-entry'),
			table_entry = pre_build_els.table_entry.cloneNode(true);

		// Label
		list_entry.ariaLabel = table_entry.ariaLabel =
			`View the volume ${volume.title} (${volume.year}) Volume ${volume.volume_number}`;

		// ID
		list_entry.classList.add(`vol-${volume.id}`);
		table_entry.classList.add(`vol-${volume.id}`);
		table_entry.dataset.id = volume.id;

		// Link
		list_entry.href =
		table_entry.querySelector('.table-link').href =
			`${url_base}/volumes/${volume.id}`;
		const searchButton = poster.querySelector('.poster-search');
		searchButton.setAttribute('aria-label', `Auto Search for ${volume.title}`);
		searchButton.onclick = async () => {
			searchButton.disabled = true;
			try {
				const response = await sendAPI('POST', '/system/tasks', api_key, {}, {cmd: 'auto_search', volume_id: volume.id});
				if (response) report(`Auto Search queued for ${volume.title}.`);
			} catch {
				report(`Could not queue Auto Search for ${volume.title}.`);
			} finally {
				searchButton.disabled = false;
			}
		};
		const profile = list_entry.querySelector('.list-profile');
		profile.title = profile.textContent = volume.quality_profile_name ?? '';
		profile.hidden = !profile.textContent;

		// Cover
		list_entry.querySelector('.list-img').src =
			`${url_base}/api/volumes/${volume.id}/cover?api_key=${api_key}`;

		// Title
		const list_title = list_entry.querySelector('.list-title');
		list_title.innerText =
		list_title.title =
			`${volume.title} (${volume.year})`;
		table_entry.querySelector('.table-link').innerText =
			volume.title;

		// Year
		table_entry.querySelector('.table-year').innerText =
			volume.year;

		// Volume Number
		list_entry.querySelector('.list-volume').innerText =
		table_entry.querySelector('.table-volume').innerText =
			`Volume ${volume.volume_number}`;

		// Monitored
		const library_entry = new LibraryEntry(volume.id, api_key);
		library_entry.list_entry = list_entry;
		library_entry.table_entry = table_entry;

		const monitored_button = table_entry.querySelector('.table-monitored');
		monitored_button.onclick = e => library_entry
			.setMonitored(!volume.monitored);
		if (volume.monitored) {
			list_entry.setAttribute('monitored', '');
			setIcon(monitored_button, icons.monitored, 'Monitored');
		} else
			setIcon(monitored_button, icons.unmonitored, 'Unmonitored');

		// Progress Bar
		library_entry.setProgressBar(
			volume.issues_downloaded_monitored,
			volume.issue_count_monitored
		);

		// Add to view
		list_fragment.appendChild(poster);
		table_fragment.appendChild(table_entry);
	});

	library_els.views.list.insertBefore(list_fragment, space_taker);
	library_els.views.table.appendChild(table_fragment);
};

const updateButton = library_els.task_buttons.update_all;
const selection = library_els.mass_edit;
const deleteSelectedSeries = document.querySelector('#delete-selected-series');
const options = library_els.view_options;
const direction = document.querySelector('#sort-direction');
const filterForm = document.querySelector('#library-filter-form');
const savedMenu = document.querySelector('#saved-filter');
const actionStatus = document.querySelector('#library-action-status');
const filterMenu = document.querySelector('#library-filter-menu');
const filterEditor = document.querySelector('#library-filter-options');
const menus = [...document.querySelectorAll('.library-menu')];
let customFilter = [];
let restoringFilter = false;
let totalMatches = 0, pageNumber = 1, pageSize = 1, pageIds = [];
const picked = new Set();
const pager = document.querySelector('#library-pagination');
const pageStatus = document.querySelector('#library-page-status');
const prev = document.querySelector('#library-prev');
const next = document.querySelector('#library-next');
const allMatches = document.querySelector('#library-all-matches');
const clearPicked = document.querySelector('#library-clear-selection');
let selecting = false;
let requestId = 0;
let ready = false;
let updating = false;
let resultsQuery = '';

function report(message) {
	actionStatus.textContent = message;
	actionStatus.classList.toggle('hidden', !message);
}

function checkboxes() {
	return [...library_els.views.table.querySelectorAll('input[type="checkbox"]')];
}

function selectedIds() {
	return selection.toggle.checked ? [...picked] : [];
}

function filtered() {
	return Boolean(resultsQuery || options.filter.value || customFilter.length);
}

function syncToolbar() {
	filterMenu.toggleAttribute('data-active', Boolean(options.filter.value || customFilter.length));
	const count = selectedIds().length;
	const onPage = pageIds.filter(id => picked.has(id)).length;
	const active = ready && !selecting && library_els.search.input.value.trim() === resultsQuery;
	selection.select_all.checked = onPage > 0 && onPage === pageIds.length;
	selection.select_all.indeterminate = onPage > 0 && onPage < pageIds.length;
	selection.select_all.disabled = !active;
	allMatches.hidden = totalMatches <= pageSize;
	allMatches.disabled = !active || count >= totalMatches;
	allMatches.textContent = `Select all ${totalMatches} matches`;
	clearPicked.disabled = !active || !count;
	checkboxes().forEach(input => {
		input.checked = picked.has(Number(input.closest('tr').dataset.id));
		input.disabled = !active;
	});
	const last = Math.max(1, Math.ceil(totalMatches / pageSize));
	pager.hidden = last <= 1;
	prev.disabled = !active || pageNumber <= 1;
	next.disabled = !active || pageNumber >= last;
	pageStatus.textContent = `Page ${pageNumber} of ${last} · ${totalMatches} series`;
	document.querySelector('#selection-count').textContent = `${count} selected (${onPage} on this page)`;
	selection.button.setAttribute('aria-pressed', String(selection.toggle.checked));
	selection.button.disabled = !active || !totalMatches;
	selection.bar.querySelectorAll('[data-action]').forEach(button => button.disabled = !active || !count);
	deleteSelectedSeries.disabled = !active || !count;
	const label = selection.toggle.checked ? `Update Selected (${count})` : filtered()
		? `Update Filtered (${totalMatches})` : 'Update All';
	updateButton.querySelector('p').textContent = label;
	updateButton.title = `${label} — refresh metadata and scan files`;
	updateButton.setAttribute('aria-label', label);
	updateButton.disabled = !active || !totalMatches || updating || (selection.toggle.checked && !count);
}

function queryLibrary(apiKey, query, page, idsOnly = false) {
	return sendAPI('POST', '/library/volumes/query', apiKey, {
		sort: options.sort.value, filter: options.filter.value, direction: direction.value
	}, {query, page, rules: customFilter, ids_only: idsOnly}).then(response => response?.json());
}

async function fetchLibrary(api_key, target = 1, paging = false) {
	if (restoringFilter) return;
	const id = ++requestId;
	ready = selecting = false;
	if (!paging) picked.clear();
	syncToolbar();
	library_els.mass_edit.progress.innerText = '';
	if (!paging) showLibraryPage(library_els.pages.loading);
	const query = library_els.search.input.value.trim();
	const emptyMessage = document.querySelector('#library-empty-message');
	try {
		const json = await queryLibrary(api_key, query, target);
		if (id !== requestId || !json) return;
		const {items, page, page_size, total} = json.result;
		resultsQuery = query;
		pageNumber = page;
		pageSize = page_size;
		totalMatches = total;
		pageIds = items.map(volume => volume.id);
		if (!items.length) {
			picked.clear();
			emptyMessage.textContent = filtered() ? 'No matching series' : 'Library is empty';
			selection.toggle.checked = false;
			showLibraryPage(library_els.pages.empty);
		} else {
			populateLibrary(items, api_key);
			showLibraryPage(library_els.pages.view);
		}
		ready = true;
		if (paging) report('');
	} catch {
		if (id !== requestId) return;
		if (paging) {
			ready = true;
			report('Could not load that page. Try again.');
		} else {
			emptyMessage.textContent = 'Could not load the library';
			showLibraryPage(library_els.pages.empty);
		}
	}
	syncToolbar();
	if (paging && ready && pageIds.length && !pager.hidden) pageStatus.focus();
}

function searchLibrary() {
	usingApiKey().then(api_key => fetchLibrary(api_key));
};

function clearSearch(api_key) {
	library_els.search.input.value = '';
	fetchLibrary(api_key);
};

function fetchStats(api_key) {
	fetchAPI('/volumes/stats', api_key)
	.then(json => {
		library_els.stats.volume_count.innerText = json.result.volumes;
		library_els.stats.volume_monitored_count.innerText = json.result.monitored;
		library_els.stats.volume_unmonitored_count.innerText = json.result.unmonitored;
		library_els.stats.issue_count.innerText = json.result.issues;
		library_els.stats.issue_download_count.innerText = json.result.downloaded_issues;
		library_els.stats.file_count.innerText = json.result.files;
		library_els.stats.total_file_size.innerText =
			json.result.total_file_size > 0
			? convertSize(json.result.total_file_size, 2)
			: '0 MB';
	});
};

//
// Mass Edit
//
function runAction(api_key, action, args={}) {
	const volume_ids = selectedIds();
	if (!ready || !volume_ids.length) return;
	ready = false;
	syncToolbar();
	showLibraryPage(library_els.pages.loading);

	sendAPI('POST', '/masseditor', api_key, {}, {
		'volume_ids': volume_ids,
		'action': action,
		'args': args
	})
	.catch(() => report('Could not complete the bulk action.'))
	.finally(() => fetchLibrary(api_key));
};

// code run on load

const lib_options = getLocalStorage('lib_sorting', 'lib_view', 'lib_filter');
const posterForm = document.querySelector('#library-poster-options');
const posterDefaults = {size: 'medium', progress: true, monitored: true, profile: false, search: false};
const posterOptions = {...posterDefaults, ...getLocalStorage('lib_poster_options').lib_poster_options};
for (const [name, fallback] of Object.entries(posterDefaults)) {
	const input = posterForm.elements.namedItem(name);
	if (input.type === 'checkbox') input.checked = typeof posterOptions[name] === 'boolean' ? posterOptions[name] : fallback;
	else input.value = ['small', 'medium', 'large'].includes(posterOptions[name]) ? posterOptions[name] : fallback;
}
function applyPosterOptions() {
	const {list} = library_els.views;
	return Object.fromEntries(Object.keys(posterDefaults).map(name => {
		const input = posterForm.elements.namedItem(name);
		const value = input.type === 'checkbox' ? input.checked : input.value;
		if (input.type === 'checkbox') list.classList.toggle(`show-${name}`, value);
		else list.dataset.posterSize = value;
		return [name, value];
	}));
}
applyPosterOptions();
posterForm.addEventListener('submit', event => event.preventDefault());
posterForm.addEventListener('change', () => setLocalStorage({lib_poster_options: applyPosterOptions()}));
library_els.view_options.sort.value = lib_options.lib_sorting;
library_els.view_options.view.value = lib_options.lib_view;
library_els.view_options.filter.value = lib_options.lib_filter;
const defaultDirection = () => options.sort.value.startsWith('recently_') ? 'desc' : 'asc';
direction.value = getLocalStorage('lib_direction').lib_direction || defaultDirection();
const savedFilterKey = String(getLocalStorage('lib_custom_filter').lib_custom_filter || '');
const filterBuilder = document.querySelector('#library-filter-builder');
const filterList = document.querySelector('#library-filter-list');
const ruleList = document.querySelector('#library-filter-rules');
const addFilter = document.querySelector('#add-library-filter');
const managerStatus = document.querySelector('#library-filter-manager-status');
const builderStatus = document.querySelector('#library-filter-builder-status');
const {fields: ruleFields, operators: ruleOperators, limit: ruleLimit} = JSON.parse(filterForm.dataset.schema);
let savedFilters = [];
let filtersLoaded = false;
let filterBusy = false;
let roots = [];
let editKey = '';
const storedFilters = getLocalStorage('lib_saved_filters').lib_saved_filters;
// Keep browser-only presets usable until explicitly saved to the shared library.
const browserFilters = new Map((Array.isArray(storedFilters) ? storedFilters : []).flatMap((preset, i) =>
	preset && typeof preset.name === 'string' && preset.criteria ? [[`browser:${i}`, preset]] : []));
const presetFor = key => savedFilters.find(filter => String(filter.id) === key) || browserFilters.get(key);

function presetRules(preset) {
	if (!preset) return [];
	if (preset.rules) return preset.rules;
	const {publisher, year, root, missing} = preset.criteria;
	const builtin = preset.builtin;
	return [
		builtin === 'wanted' && {field: 'wanted', operator: 'eq', value: true},
		['monitored', 'unmonitored'].includes(builtin) && {field: 'monitored', operator: 'eq', value: builtin === 'monitored'},
		publisher && {field: 'publisher', operator: 'eq', value: publisher},
		year && {field: 'year', operator: 'eq', value: Number(year)},
		root && {field: 'root_folder', operator: 'eq', value: Number(root)},
		missing && {field: 'missing_issues', operator: 'gt', value: 0}
	].filter(Boolean);
}

function closeLibraryMenu(menu) {
	menu.open = false;
	menu.querySelector('summary').focus();
}

// Keep the existing select values and change handlers as the source of truth.
function renderLibraryMenu(menu) {
	menu.querySelectorAll('[data-choices]').forEach(group => {
		const select = document.getElementById(group.dataset.choices);
		const choices = [...select.options].filter(option => select !== savedMenu || option.value);
		group.replaceChildren(...choices.map(option => {
			const button = document.createElement('button');
			button.type = 'button';
			button.textContent = option.textContent + (option.parentElement.tagName === 'OPTGROUP' ? ' (this browser)' : '');
			button.setAttribute('aria-label', button.textContent);
			button.disabled = select.disabled || option.disabled;
			button.setAttribute('aria-pressed', String(option.selected && (select !== options.filter || !savedMenu.value)));
			button.onclick = () => {
				if (select.disabled) return;
				select.value = option.value;
				closeLibraryMenu(menu);
				select.dispatchEvent(new Event('change', {bubbles: true}));
			};
			return button;
		}));
	});
}

menus.forEach(menu => menu.addEventListener('toggle', () => {
	if (menu.open) renderLibraryMenu(menu);
}));
document.addEventListener('click', event => {
	menus.forEach(menu => {
		if (menu.open && !menu.contains(event.target)) menu.open = false;
	});
});
document.addEventListener('keydown', event => {
	if (event.key !== 'Escape' || event.defaultPrevented) return;
	const openMenu = menus.find(menu => menu.open);
	if (openMenu) {
		event.preventDefault();
		closeLibraryMenu(openMenu);
	}
});
function filterButton(label, text, action) {
	const button = document.createElement('button');
	button.type = 'button';
	button.textContent = text;
	button.title = label;
	button.setAttribute('aria-label', label);
	button.onclick = action;
	return button;
}

function setRootOptions(select, selected) {
	select.replaceChildren(new Option('Select root folder', ''));
	roots.forEach(({id, folder}) => select.add(new Option(folder, id)));
	if (selected && ![...select.options].some(option => option.value === String(selected))) {
		const unavailable = new Option(`Root folder #${Math.abs(selected)} (unavailable)`, selected);
		unavailable.disabled = true;
		select.add(unavailable);
	}
	select.value = selected || '';
}

function syncRuleActions() {
	const rows = [...ruleList.children];
	rows.forEach((row, i) => {
		const label = ruleFields[row.querySelector('[name=field]').value].label;
		row.removeRule.disabled = filterBusy || rows.length === 1;
		row.addRule.disabled = filterBusy || rows.length >= ruleLimit;
		row.removeRule.setAttribute('aria-label', `Remove ${label} condition (${i + 1} of ${rows.length})`);
	});
}

function addRule(rule = {field: 'monitored', operator: 'eq', value: true}, focus = false) {
	const row = document.createElement('div');
	row.className = 'library-filter-rule';
	const field = document.createElement('select');
	field.name = 'field';
	field.setAttribute('aria-label', 'Field');
	Object.entries(ruleFields).sort(([, a], [, b]) => a.label.localeCompare(b.label)).forEach(([key, {label}]) =>
		field.add(new Option(label, key)));
	field.value = rule.field;
	const operator = document.createElement('select');
	operator.name = 'operator';
	operator.setAttribute('aria-label', 'Operator');
	const slot = document.createElement('div');
	const actions = document.createElement('div');
	actions.className = 'library-filter-rule-actions';
	row.removeRule = filterButton('Remove filter condition', '−', () => {
		const neighbor = row.nextElementSibling || row.previousElementSibling;
		row.remove();
		syncRuleActions();
		neighbor.querySelector('[name=field]').focus();
	});
	row.addRule = filterButton('Add filter condition', '+', () => addRule(undefined, true));
	actions.append(row.removeRule, row.addRule);
	row.append(field, operator, slot, actions);

	function setField(op, value) {
		const spec = ruleFields[field.value];
		const choices = ruleOperators[spec.kind] || ruleOperators.choice;
		operator.replaceChildren(...Object.entries(choices).map(([key, label]) => new Option(label, key)));
		operator.value = Object.hasOwn(choices, op) ? op : Object.keys(choices)[0];
		const input = document.createElement(['boolean', 'root'].includes(spec.kind) ? 'select' : 'input');
		if (spec.kind === 'boolean') {
			input.add(new Option('Yes', 'true'));
			input.add(new Option('No', 'false'));
			input.value = String(value ?? true);
		} else if (spec.kind === 'root') {
			input.dataset.filterRoot = '';
			setRootOptions(input, value);
		} else {
			input.type = spec.kind === 'integer' ? 'number' : 'text';
			if (input.type === 'number') {
				input.min = spec.min ?? 0;
				input.max = spec.max ?? Number.MAX_SAFE_INTEGER;
			} else input.maxLength = 255;
			input.value = value ?? '';
		}
		input.name = 'value';
		input.required = true;
		input.setAttribute('aria-label', `${spec.label} value`);
		slot.replaceChildren(input);
		syncRuleActions();
	}
	field.onchange = () => setField();
	ruleList.append(row);
	setField(rule.operator, rule.value);
	if (focus) field.focus();
}

function showSavedFilters(key = savedMenu.value) {
	const entries = [...savedFilters.map(filter => [String(filter.id), filter]), ...browserFilters]
		.sort(([, a], [, b]) => a.name.localeCompare(b.name));
	savedMenu.replaceChildren(new Option('', ''));
	filterList.replaceChildren();
	for (const [id, {name}] of entries) {
		const label = browserFilters.has(id) ? `${name} (this browser)` : name;
		savedMenu.add(new Option(label, id));
		const row = document.createElement('li');
		const text = document.createElement('span');
		text.textContent = label;
		row.append(text, filterButton(`Edit ${label}`, 'Edit', () => openBuilder(id)),
			filterButton(`Remove ${label}`, 'Remove', () => deletePreset(id)));
		filterList.append(row);
	}
	savedMenu.value = presetFor(key) ? key : '';
	addFilter.disabled = !filtersLoaded || filterBusy;
	filterList.querySelectorAll('button').forEach(button => button.disabled = !filtersLoaded || filterBusy);
	if (filterMenu.open) renderLibraryMenu(filterMenu);
}

function openBuilder(key = '') {
	editKey = key;
	const preset = presetFor(key);
	filterForm.elements.name.value = preset?.name || '';
	builderStatus.textContent = '';
	ruleList.replaceChildren();
	const rules = presetRules(preset);
	if (rules.length) rules.forEach(rule => addRule(rule));
	else addRule();
	filterBuilder.showModal();
	filterForm.elements.name.focus();
}

function cancelBuilder(event) {
	if (filterBusy) event?.preventDefault();
	else filterBuilder.close();
}
filterBuilder.addEventListener('cancel', cancelBuilder);
document.querySelector('#cancel-library-filter').onclick = cancelBuilder;
addFilter.onclick = () => openBuilder();
document.querySelector('#edit-library-filters').onclick = () => {
	closeLibraryMenu(filterMenu);
	filterEditor.showModal();
};

function setBuilderBusy(busy) {
	filterBusy = busy;
	filterForm.querySelectorAll('input, select, button').forEach(control => control.disabled = busy);
	syncRuleActions();
}

function removeBrowserPreset(key) {
	browserFilters.delete(key);
	setLocalStorage({lib_saved_filters: storedFilters.map((_, i) => browserFilters.get(`browser:${i}`) || null)});
}

let deletePreset;
showSavedFilters();
syncToolbar();

pageApiKey
.then(api_key => {
	if (!api_key) return;
	const selectPreset = (key, builtin = '') => {
		restoringFilter = false;
		const preset = presetFor(key);
		savedMenu.value = preset ? key : '';
		options.filter.value = preset ? '' : builtin;
		customFilter = presetRules(preset);
		setLocalStorage({lib_custom_filter: savedMenu.value, lib_filter: options.filter.value});
		fetchLibrary(api_key);
	};
	const filterLoad = fetchAPI('/library/filters', api_key).then(json => {
		if (!json) return;
		savedFilters = json.result;
		filtersLoaded = true;
		showSavedFilters();
	}).catch(() => {
		managerStatus.textContent = 'Could not load saved filters. Reload the library to retry.';
		report(managerStatus.textContent);
	});
	if (savedFilterKey) {
		// Do not expose an unfiltered bulk refresh while restoring an active preset.
		restoringFilter = true;
		savedMenu.disabled = options.filter.disabled = true;
		filterLoad.then(() => {
			savedMenu.disabled = options.filter.disabled = false;
			if (filterMenu.open) renderLibraryMenu(filterMenu);
			if (filtersLoaded || browserFilters.has(savedFilterKey)) {
				restoringFilter = false;
				selectPreset(savedFilterKey);
			} else {
				document.querySelector('#library-empty-message').textContent = 'Could not restore the saved filter';
				showLibraryPage(library_els.pages.empty);
			}
		});
	} else fetchLibrary(api_key);
	fetchStats(api_key);

	library_els.search.clear.onclick =
		e => clearSearch(api_key);

	prev.onclick = () => fetchLibrary(api_key, pageNumber - 1, true);
	next.onclick = () => fetchLibrary(api_key, pageNumber + 1, true);
	clearPicked.onclick = () => { picked.clear(); syncToolbar(); };
	async function resolveMatches(view) {
		const json = await queryLibrary(api_key, resultsQuery, pageNumber, true);
		if (!json || view !== requestId || library_els.search.input.value.trim() !== resultsQuery) return [];
		return json.result.ids;
	}
	allMatches.onclick = async () => {
		const view = requestId;
		selecting = true;
		syncToolbar();
		try {
			const ids = await resolveMatches(view);
			if (!ids.length || !window.confirm(`Select all ${ids.length} matching series across all pages?`)) return;
			picked.clear();
			ids.forEach(id => picked.add(id));
		} catch {
			if (view === requestId) report('Could not select all matching series.');
		} finally {
			if (view === requestId) { selecting = false; syncToolbar(); }
		}
	};
	updateButton.onclick = async () => {
		if (updateButton.disabled) return;
		const view = requestId;
		const isSelected = selection.toggle.checked;
		const scoped = isSelected || filtered();
		let ids = selectedIds();
		updating = true;
		report('');
		syncToolbar();
		try {
			if (!isSelected && scoped) {
				ids = await resolveMatches(view);
				if (selection.toggle.checked || !ids.length || !window.confirm(`Refresh all ${ids.length} matching series across all pages?`)) return;
			}
			const response = await sendAPI('POST', '/system/tasks', api_key, {}, scoped
				? { cmd: 'update_volumes', volume_ids: ids }
				: { cmd: 'update_all', allow_skipping: false });
			if (response) report(scoped ? `Refresh queued for ${ids.length} series.` : 'Library refresh queued.');
		} catch (error) {
			report('Could not queue the refresh.');
		} finally {
			updating = false;
			syncToolbar();
		}
	};

	library_els.view_options.sort.onchange = e => {
		direction.value = defaultDirection();
		setLocalStorage({lib_sorting: options.sort.value, lib_direction: direction.value});
		fetchLibrary(api_key);
	};
	direction.onchange = () => {
		setLocalStorage({lib_direction: direction.value});
		fetchLibrary(api_key);
	};
	library_els.view_options.view.onchange =
		e => setLocalStorage({'lib_view': library_els.view_options.view.value});
	options.filter.onchange = () => selectPreset('', options.filter.value);
	savedMenu.onchange = () => selectPreset(savedMenu.value);
	const massRoot = document.querySelector('select[name="root_folder_id"]');
	fetchAPI('/rootfolder', api_key).then(json => {
		if (!json) return;
		roots = json.result;
		roots.forEach(({id, folder}) => massRoot.add(new Option(folder, id)));
		ruleList.querySelectorAll('[data-filter-root]').forEach(input => setRootOptions(input, input.value));
	}).catch(() => report('Could not load root folders.'));
	deletePreset = async key => {
		const preset = presetFor(key);
		if (filterBusy || !preset || !window.confirm(`Remove the custom filter “${preset.name}”?`)) return;
		filterBusy = true;
		const active = savedMenu.value === key;
		managerStatus.textContent = '';
		showSavedFilters();
		try {
			if (browserFilters.has(key)) removeBrowserPreset(key);
			else {
				const response = await sendAPI('DELETE', `/library/filters/${preset.id}`, api_key);
				if (!response) return;
				savedFilters = savedFilters.filter(filter => filter.id !== preset.id);
			}
			if (active) selectPreset('');
			managerStatus.textContent = 'Filter removed.';
		} catch {
			managerStatus.textContent = 'Could not remove the filter. Reload the library and try again.';
		} finally {
			filterBusy = false;
			showSavedFilters();
			addFilter.focus();
		}
	};
	filterForm.onsubmit = async event => {
		event.preventDefault();
		if (filterBusy || !filtersLoaded) return;
		const name = filterForm.elements.name.value.trim();
		if (!name) {
			builderStatus.textContent = 'Enter a label for this filter.';
			filterForm.elements.name.focus();
			return;
		}
		const rules = [];
		for (const row of ruleList.children) {
			const field = row.querySelector('[name=field]').value;
			const operator = row.querySelector('[name=operator]').value;
			const input = row.querySelector('[name=value]');
			const kind = ruleFields[field].kind;
			const raw = input.value.trim();
			if (!raw || (kind === 'root' && input.selectedOptions[0]?.disabled)) {
				builderStatus.textContent = `Choose a valid value for ${ruleFields[field].label}.`;
				input.focus();
				return;
			}
			const value = kind === 'text' ? raw : kind === 'boolean' ? raw === 'true' : Number(raw);
			rules.push({field, operator, value});
		}
		setBuilderBusy(true);
		builderStatus.textContent = '';
		try {
			const id = presetFor(editKey)?.id;
			const response = await sendAPI(id ? 'PUT' : 'POST', `/library/filters${id ? `/${id}` : ''}`,
				api_key, {}, {name, rules});
			if (!response) return;
			const {result} = await response.json();
			if (browserFilters.has(editKey)) removeBrowserPreset(editKey);
			savedFilters = savedFilters.filter(filter => filter.id !== result.id);
			savedFilters.push(result);
			showSavedFilters(String(result.id));
			selectPreset(String(result.id));
			filterBuilder.close();
			filterEditor.close();
			report('Filter saved to the library.');
		} catch (error) {
			const body = await error.json?.().catch(() => null);
			builderStatus.textContent = body?.result?.value === 'A filter with this name already exists' ? body.result.value
				: 'Could not save the filter. Check the conditions and try again.';
		} finally {
			setBuilderBusy(false);
			showSavedFilters();
		}
	};

	selection.button.onclick = selection.cancel.onclick = () => {
		selection.toggle.checked = !selection.toggle.checked;
		if (!selection.toggle.checked) picked.clear();
		syncToolbar();
	};
	library_els.mass_edit.bar.querySelectorAll('.action-divider > button[data-action]').forEach(
		b => b.onclick = e => runAction(api_key, e.target.dataset.action)
	);
	const confirmDelete = () => {
		const count = selectedIds().length;
		const delete_folder = document.querySelector('#delete-folder-input').value === 'true';
		if (!ready || !count) return;
		const scope = delete_folder ? 'Also permanently delete their folders and files from disk.' : 'Keep their folders and files on disk.';
		if (window.confirm(`Remove ${count} selected series from Kapowarr? ${scope}`))
			runAction(api_key, 'delete', {delete_folder});
	};
	deleteSelectedSeries.onclick = confirmDelete;
	library_els.mass_edit.bar.querySelector('button[data-action="delete"]').onclick = confirmDelete;
	library_els.mass_edit.bar.querySelector('button[data-action="root_folder"]').onclick =
		e => runAction(
			api_key,
			e.target.dataset.action,
			{
				'root_folder_id': parseInt(document.querySelector(
					'select[name="root_folder_id"]'
				).value)
			}
		);
	library_els.mass_edit.bar.querySelector('button[data-action="monitoring_scheme"]').onclick =
		e => runAction(
			api_key,
			e.target.dataset.action,
			{
				'monitoring_scheme': document.querySelector(
					'select[name="monitoring_scheme"]'
				).value
			}
		);

	socket?.on(
		'downloaded_status',
		data => {
			const inst = new LibraryEntry(data.volume_id, api_key);
			if (inst.list_entry === null)
				return;
			const new_progress = inst.getProgress();
			new_progress[0] += data.downloaded_issues.length
							- data.not_downloaded_issues.length;
			inst.setProgressBar(new_progress[0], new_progress[1])
		}
	);
	socket?.on(
		'mass_editor_status',
		data => library_els.mass_edit.progress.innerText = `${data.current_item}/${data.total_items}`
	);
});
library_els.search.container.onsubmit = event => {
	event.preventDefault();
	searchLibrary();
};
library_els.search.input.oninput = syncToolbar;
library_els.views.table.addEventListener('change', event => {
	if (!event.target.matches('input[type="checkbox"]')) return;
	const id = Number(event.target.closest('tr').dataset.id);
	if (event.target.checked) picked.add(id);
	else picked.delete(id);
	syncToolbar();
});
selection.select_all.onchange = () => {
	const checked = selection.select_all.checked;
	pageIds.forEach(id => checked ? picked.add(id) : picked.delete(id));
	syncToolbar();
};
