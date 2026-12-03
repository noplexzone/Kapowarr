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
	list_entry: document.querySelector('.pre-build-els .list-entry'),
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
		return this.list_entry.querySelector('.list-prog-num').innerText
			.split("/")
			.map(n => parseInt(n));
	};

	setProgressBar(
		downloaded_count,
		total_count
	) {
		downloaded_count = Math.min(downloaded_count, total_count);

		const progress = downloaded_count / total_count * 100;
		const list_bar = this.list_entry.querySelector('.list-prog-bar'),
			table_bar = this.table_entry.querySelector('.table-prog-bar');

		this.list_entry.querySelector('.list-prog-num').innerText =
		this.table_entry.querySelector('.table-prog-num').innerText =
			`${downloaded_count}/${total_count}`;

		list_bar.style.width =
		table_bar.style.width =
			`${progress}%`;

		if (progress === 100)
			list_bar.style.backgroundColor =
			table_bar.style.backgroundColor =
				'var(--success-color)';

		else if (this.list_entry.hasAttribute('monitored'))
			list_bar.style.backgroundColor =
			table_bar.style.backgroundColor =
				'var(--accent-color)';

		else
			list_bar.style.backgroundColor =
			table_bar.style.backgroundColor =
				'var(--error-color)';

		return;
	};
};

function populateLibrary(volumes, api_key) {
	library_els.views.list.querySelectorAll('.list-entry').forEach(
		e => e.remove()
	);
	library_els.views.table.innerHTML = '';
	const space_taker = document.querySelector('.space-taker');

	const list_fragment = document.createDocumentFragment(),
		table_fragment = document.createDocumentFragment();

	volumes.forEach(volume => {
		const list_entry = pre_build_els.list_entry.cloneNode(true),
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
		list_fragment.appendChild(list_entry)
		table_fragment.appendChild(table_entry);
	});

	library_els.views.list.insertBefore(list_fragment, space_taker);
	library_els.views.table.appendChild(table_fragment);
};

const updateButton = library_els.task_buttons.update_all;
const selection = library_els.mass_edit;
const options = library_els.view_options;
const direction = document.querySelector('#sort-direction');
const filterForm = document.querySelector('#library-filter-form');
const savedMenu = document.querySelector('#saved-filter');
const removeFilter = document.querySelector('#delete-saved-filter');
const saveFilter = filterForm.querySelector('[value="save"]');
const fields = filterForm.elements;
const actionStatus = document.querySelector('#library-action-status');
let customFilter = {};
let matchingIds = [];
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
	return selection.toggle.checked ? checkboxes().filter(input => input.checked)
		.map(input => Number(input.closest('tr').dataset.id)) : [];
}

function filtered() {
	return Boolean(resultsQuery || options.filter.value || Object.values(customFilter).some(Boolean));
}

function syncToolbar() {
	const count = selectedIds().length;
	selection.select_all.checked = count > 0 && count === matchingIds.length;
	selection.select_all.indeterminate = count > 0 && count < matchingIds.length;
	document.querySelector('#selection-count').textContent = `${count} selected`;
	selection.button.setAttribute('aria-pressed', String(selection.toggle.checked));
	selection.button.disabled = !ready || !matchingIds.length;
	selection.bar.querySelectorAll('[data-action]').forEach(button => button.disabled = !ready || !count);
	const label = selection.toggle.checked ? `Update Selected (${count})` : filtered()
		? `Update Filtered (${matchingIds.length})` : 'Update All';
	updateButton.querySelector('p').textContent = label;
	updateButton.title = `${label} — refresh metadata and scan files`;
	updateButton.setAttribute('aria-label', label);
	updateButton.disabled = !ready || !matchingIds.length || updating ||
		(selection.toggle.checked && !count) ||
		library_els.search.input.value.trim() !== resultsQuery;
}

async function fetchLibrary(api_key) {
	const id = ++requestId;
	ready = false;
	matchingIds = [];
	checkboxes().forEach(input => input.checked = false);
	syncToolbar();
	library_els.mass_edit.progress.innerText = '';
	showLibraryPage(library_els.pages.loading);

	const params = {
		sort: library_els.view_options.sort.value,
		filter: options.filter.value,
		direction: direction.value
	};
	const query = library_els.search.input.value.trim();
	if (query !== '')
		params.query = encodeURIComponent(query);

	const emptyMessage = document.querySelector('#library-empty-message');
	try {
		const json = await fetchAPI('/volumes', api_key, params);
		if (id !== requestId || !json) return;
		const { publisher, year, root, missing } = customFilter;
		const volumes = json.result.filter(volume =>
			(!publisher || (volume.publisher || '').trim().toLowerCase() === publisher.toLowerCase()) &&
			(!year || Number(volume.year) === Number(year)) &&
			(!root || Number(volume.root_folder) === Number(root)) &&
			(!missing || volume.issues_downloaded_monitored < volume.issue_count_monitored)
		);
		resultsQuery = query;
		matchingIds = volumes.map(volume => volume.id);
		if (!matchingIds.length) {
			emptyMessage.textContent = filtered() ? 'No matching series' : 'Library is empty';
			selection.toggle.checked = false;
			showLibraryPage(library_els.pages.empty);
		} else {
			populateLibrary(volumes, api_key);
			showLibraryPage(library_els.pages.view);
		}
		ready = true;
	} catch (error) {
		if (id !== requestId) return;
		emptyMessage.textContent = 'Could not load the library';
		showLibraryPage(library_els.pages.empty);
	}
	syncToolbar();
};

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
library_els.view_options.sort.value = lib_options.lib_sorting;
library_els.view_options.view.value = lib_options.lib_view;
library_els.view_options.filter.value = lib_options.lib_filter;
const defaultDirection = () => options.sort.value.startsWith('recently_') ? 'desc' : 'asc';
direction.value = getLocalStorage('lib_direction').lib_direction || defaultDirection();
let savedFilters = [];
let filtersLoaded = false;
let filterBusy = false;
const storedFilters = getLocalStorage('lib_saved_filters').lib_saved_filters;
const browserFilters = Array.isArray(storedFilters) ? storedFilters.filter(preset =>
	preset && typeof preset.name === 'string' && preset.criteria) : [];
const selectedFilter = () => savedFilters.find(filter => String(filter.id) === savedMenu.value);
const localIndex = () => savedMenu.value.startsWith('browser:') ? Number(savedMenu.value.slice(8)) : -1;

function syncFilterButtons() {
	savedMenu.disabled = options.filter.disabled = filterBusy;
	filterForm.querySelectorAll('input, select, button').forEach(control => control.disabled = filterBusy);
	saveFilter.disabled = filterBusy || !filtersLoaded;
	saveFilter.textContent = selectedFilter() ? 'Update filter' : localIndex() >= 0 ? 'Save to library' : 'Save filter';
	removeFilter.disabled = filterBusy || !savedMenu.value;
}

function showSavedFilters(index = '') {
	savedMenu.replaceChildren(new Option('No saved filter', ''));
	savedFilters.sort((a, b) => a.name.localeCompare(b.name));
	savedFilters.forEach(filter => savedMenu.add(new Option(filter.name, filter.id)));
	if (browserFilters.length) {
		const group = document.createElement('optgroup');
		group.label = 'This browser only';
		browserFilters.forEach((filter, i) => group.append(new Option(filter.name, `browser:${i}`)));
		savedMenu.append(group);
	}
	savedMenu.value = index;
	syncFilterButtons();
}

function showFilterRoot(root) {
	fields.root.querySelector('[data-unavailable]')?.remove();
	if (root && !Array.from(fields.root.options).some(option => option.value === String(root))) {
		const unavailable = new Option(`Root folder #${Math.abs(root)} (unavailable)`, root);
		unavailable.dataset.unavailable = '';
		fields.root.add(unavailable);
	}
	fields.root.value = root || '';
}

showSavedFilters();
syncToolbar();

pageApiKey
.then(api_key => {
	if (!api_key) return;
	fetchLibrary(api_key);
	fetchStats(api_key);
	fetchAPI('/library/filters', api_key).then(json => {
		if (!json) return;
		savedFilters = json.result;
		filtersLoaded = true;
		showSavedFilters(savedMenu.value);
	}).catch(() => report('Could not load saved filters. Reload the library to retry.'));

	library_els.search.clear.onclick =
		e => clearSearch(api_key);

	updateButton.onclick = async () => {
		if (updateButton.disabled) return;
		const selected = selectedIds();
		const ids = selection.toggle.checked ? selected : matchingIds.slice();
		if (!ids.length) return;
		const scoped = selected.length > 0 || filtered();
		updating = true;
		report('');
		syncToolbar();
		try {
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
	library_els.view_options.filter.onchange = () => {
		// Built-in changes can be saved as part of the selected preset.
		if (!savedMenu.value) setLocalStorage({lib_filter: options.filter.value});
		fetchLibrary(api_key);
	};
	const massRoot = document.querySelector('select[name="root_folder_id"]');
	fetchAPI('/rootfolder', api_key).then(json => {
		if (!json) return;
		const selectedRoot = fields.root.value;
		json.result.forEach(({id, folder}) => {
			fields.root.add(new Option(folder, id));
			massRoot.add(new Option(folder, id));
		});
		showFilterRoot(selectedRoot);
	}).catch(() => report('Could not load root folders.'));
	savedMenu.onchange = () => {
		const saved = selectedFilter() || browserFilters[localIndex()];
		customFilter = saved?.criteria || {};
		options.filter.value = saved?.builtin || '';
		fields.publisher.value = customFilter.publisher || '';
		fields.year.value = customFilter.year || '';
		showFilterRoot(customFilter.root);
		fields.missing.checked = Boolean(customFilter.missing);
		fields.name.value = saved?.name || '';
		syncFilterButtons();
		report('');
		fetchLibrary(api_key);
	};
	removeFilter.onclick = async () => {
		const saved = selectedFilter();
		const local = localIndex();
		if (filterBusy || (!saved && local < 0)) return;
		filterBusy = true;
		syncFilterButtons();
		try {
			if (saved) {
				const response = await sendAPI('DELETE', `/library/filters/${saved.id}`, api_key);
				if (!response) return;
				savedFilters = savedFilters.filter(filter => filter.id !== saved.id);
			} else {
				browserFilters.splice(local, 1);
				setLocalStorage({lib_saved_filters: browserFilters});
			}
			showSavedFilters();
			savedMenu.onchange();
			report('Filter deleted.');
		} catch {
			report('Could not delete the filter. Reload the library and try again.');
		} finally {
			filterBusy = false;
			syncFilterButtons();
		}
	};
	filterForm.onsubmit = async event => {
		event.preventDefault();
		if (filterBusy) return;
		const criteria = {
			publisher: fields.publisher.value.trim(), year: fields.year.valueAsNumber || null,
			root: Number(fields.root.value) || null, missing: fields.missing.checked
		};
		if (event.submitter?.value === 'save') {
			if (!filtersLoaded) return;
			const name = fields.name.value.trim();
			if (!name) {
				report('Enter a name to save the filter.');
				fields.name.focus();
				return;
			}
			const builtin = options.filter.value;
			if (fields.root.selectedOptions[0]?.hasAttribute('data-unavailable')) {
				report('Choose an available root folder or select Any before saving.');
				return;
			}
			if (!builtin && !Object.values(criteria).some(Boolean)) {
				report('Choose at least one condition to save a filter.');
				return;
			}
			const saved = selectedFilter();
			filterBusy = true;
			syncFilterButtons();
			try {
				const response = await sendAPI(saved ? 'PUT' : 'POST',
					`/library/filters${saved ? `/${saved.id}` : ''}`, api_key, {}, {name, builtin, criteria});
				if (!response) return;
				const {result} = await response.json();
				savedFilters = savedFilters.filter(filter => filter.id !== result.id);
				savedFilters.push(result);
				showSavedFilters(String(result.id));
				savedMenu.onchange();
				report('Filter saved to the library.');
			} catch (error) {
				const body = await error.json?.().catch(() => null);
				report(body?.result?.value === 'A filter with this name already exists' ? body.result.value
					: 'Could not save the filter. Reload the library and try again.');
			} finally {
				filterBusy = false;
				syncFilterButtons();
			}
			return;
		}
		showSavedFilters();
		customFilter = criteria;
		report('');
		fetchLibrary(api_key);
	};

	selection.button.onclick = selection.cancel.onclick = () => {
		selection.toggle.checked = !selection.toggle.checked;
		if (!selection.toggle.checked) checkboxes().forEach(input => input.checked = false);
		syncToolbar();
	};
	library_els.mass_edit.bar.querySelectorAll('.action-divider > button[data-action]').forEach(
		b => b.onclick = e => runAction(api_key, e.target.dataset.action)
	);
	library_els.mass_edit.bar.querySelector('button[data-action="delete"]').onclick =
		e => runAction(
			api_key,
			e.target.dataset.action,
			{
				'delete_folder': document.querySelector(
					'select[name="delete_folder"]'
				).value === "true"
			}
		);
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
library_els.views.table.addEventListener('change', syncToolbar);
selection.select_all.onchange = () => {
	checkboxes().forEach(input => input.checked = selection.select_all.checked);
	syncToolbar();
};
