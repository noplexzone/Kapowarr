const addDialog = document.querySelector('#add-window');
const addForm = document.querySelector('#add-form');
const addStatus = document.querySelector('#add-volume-status');
const addRoot = document.querySelector('#rootfolder-input');
const addFolder = document.querySelector('#volumefolder-input');
const addButton = document.querySelector('#add-volume');
const addCancel = document.querySelector('#cancel-add-volume');
const addMonitor = document.querySelector('#add-monitor-input');
const addSearch = document.querySelector('#auto-search-input');
const addMonitorModes = {
	all: [true, 'all', true, 'Monitor all known issues and issues added later.'],
	missing: [true, 'missing', true, 'Monitor missing issues and issues added later.'],
	future: [true, 'none', true, 'Monitor newly listed issues, not issues already listed for this series.'],
	existing: [true, 'all', false, 'Monitor issues already listed for this series, but not issues added later.'],
	none: [false, 'none', false, 'Add the series without monitoring it or its issues.']
};
let addSelection;
let addSaving = false;

function syncAddMonitor() {
	document.querySelector('#add-monitor-help').textContent = addMonitorModes[addMonitor.value][3];
	addSearch.disabled = ['future', 'none'].includes(addMonitor.value);
}

function renderAddComicMetadata(volume, fallbackCover) {
	const coverUrl = volume.cover_link || fallbackCover;
	const cover = document.querySelector('#add-comic-cover');
	if (typeof coverUrl === 'string' && coverUrl.startsWith('https://')) {
		if (cover.querySelector('img')?.src !== coverUrl) {
			const image = document.createElement('img');
			image.alt = '';
			image.referrerPolicy = 'no-referrer';
			image.addEventListener('error', () => {
				if (cover.contains(image)) cover.textContent = 'No cover';
			}, {once: true});
			image.src = coverUrl;
			cover.replaceChildren(image);
		}
	} else {
		cover.textContent = 'No cover';
	}
	const count = volume.issue_count;
	document.querySelector('#add-comic-meta').textContent = [volume.year, volume.publisher,
		Number.isInteger(count) ? `${count} ${count === 1 ? 'issue' : 'issues'}` : 'Issue count unavailable'
	].filter(Boolean).join(' · ');
	// Read provider markup in an inert template and render only plain text.
	const template = document.createElement('template');
	template.innerHTML = volume.description || '';
	template.content.querySelectorAll('script, style').forEach(node => node.remove());
	template.content.querySelectorAll('p, div, li, br').forEach(node => node.append(' '));
	const description = template.content.textContent.replace(/\s+/g, ' ').trim();
	const details = document.querySelector('#add-comic-description');
	details.open = false;
	details.hidden = description.length <= 300;
	details.querySelector('p').textContent = details.hidden ? '' : description;
	document.querySelector('#add-comic-summary').textContent = details.hidden
		? description || 'No description available.' : `${description.slice(0, 300).replace(/\s+\S*$/, '')}…`;
}

async function openAddVolume(volume, apiKey, onAdded, trigger) {
	if (addDialog.open) return;
	const selection = addSelection = {volume, apiKey, onAdded, trigger};
	addForm.reset();
	const prefs = getLocalStorage('add_comic', 'monitor_new_volume', 'monitor_new_issues', 'monitoring_scheme');
	const legacyMode = !prefs.monitor_new_volume ? 'none'
		: prefs.monitoring_scheme === 'none' ? (prefs.monitor_new_issues ? 'future' : 'none')
		: !prefs.monitor_new_issues ? 'existing' : prefs.monitoring_scheme === 'missing' ? 'missing' : 'all';
	addMonitor.value = Object.hasOwn(addMonitorModes, prefs.add_comic?.monitor) ? prefs.add_comic.monitor : legacyMode;
	addSearch.checked = prefs.add_comic?.search === true;
	syncAddMonitor();

	document.querySelector('#add-title').textContent = `Add ${volume.title}`;
	const fallbackCover = volume.issues?.[0]?.cover;
	renderAddComicMetadata(volume, fallbackCover);
	addFolder.placeholder = 'Use automatically generated folder';
	addRoot.replaceChildren();
	addButton.disabled = true;
	addStatus.textContent = 'Loading root folders…';
	addDialog.showModal();
	const rootResponse = await fetchAPI('/rootfolder', apiKey).catch(() => null);
	if (addSelection !== selection || !addDialog.open) return;
	const roots = rootResponse?.result ?? [];
	addRoot.replaceChildren(...roots.map(root => new Option(root.folder, root.id)));
	const savedRoot = String(prefs.add_comic?.root);
	addRoot.value = [...addRoot.options].some(option => option.value === savedRoot)
		? savedRoot : addRoot.options[0]?.value ?? '';
	addStatus.textContent = roots.length ? '' : 'No root folders available. Check Settings → Media Management.';
	addButton.disabled = !roots.length;
	try {
		// Discover cards don't carry all the naming fields. Look up only the selected series.
		const metadata = volume.volume_number != null ? volume : (await fetchAPI('/volumes/search', apiKey, {
			query: `cv:${volume.comicvine_id}`
		}))?.result.find(result => result.comicvine_id === volume.comicvine_id);
		if (!metadata || addSelection !== selection || !addDialog.open) return;
		if (metadata !== volume) renderAddComicMetadata(metadata, fallbackCover);
		if (!roots.length) return;
		const response = await sendAPI('POST', '/volumes/search', apiKey, {}, {
			comicvine_id: metadata.comicvine_id, title: metadata.title, year: metadata.year ?? null,
			volume_number: metadata.volume_number, publisher: metadata.publisher ?? null
		});
		const json = await response.json();
		if (json?.result?.folder && addSelection === selection && addDialog.open) addFolder.placeholder = json.result.folder;
	} catch { /* Folder naming is applied by the server even without a preview. */ }
}

addDialog.addEventListener('cancel', event => { if (addSaving) event.preventDefault(); });
addDialog.addEventListener('close', () => addSelection?.trigger?.focus({preventScroll: true}));
addCancel.onclick = () => addDialog.close();
addMonitor.onchange = syncAddMonitor;
addForm.onsubmit = async event => {
	event.preventDefault();
	if (!addSelection || addSaving || addButton.disabled) return;
	const {volume, apiKey, onAdded} = addSelection;
	const preferences = {root: Number(addRoot.value), monitor: addMonitor.value, search: addSearch.checked};
	const [monitor, monitoring_scheme, monitor_new_issues] = addMonitorModes[preferences.monitor];
	const data = {
		comicvine_id: volume.comicvine_id, root_folder_id: preferences.root,
		monitor, monitor_new_issues, monitoring_scheme,
		volume_folder: addFolder.value.trim(),
		special_version: document.querySelector('#specialoverride-input').value || null,
		auto_search: !addSearch.disabled && preferences.search
	};
	addSaving = addButton.disabled = addCancel.disabled = true;
	addStatus.textContent = 'Adding volume…';
	let addedId;
	try {
		const response = await sendAPI('POST', '/volumes', apiKey, {}, data);
		if (!response) return;
		addedId = (await response.json()).result.id;
		if (addedId != null) {
			try { setLocalStorage({add_comic: preferences}); } catch { /* The add succeeded even if storage is unavailable. */ }
		}
	} catch (error) {
		const failure = error.status === 400 ? await error.json().catch(() => null) : null;
		if (failure?.error === 'VolumeAlreadyAdded' && failure.result?.comicvine_id === volume.comicvine_id) {
			addedId = failure.result.volume_id;
		} else if (failure?.error === 'InvalidKeyValue' && failure.result?.key === 'volume_folder') {
			addStatus.textContent = 'That folder is not available. Choose a unique folder inside the selected root.';
		} else {
			addStatus.textContent = error.status === 509 ? 'Comic Vine rate limit reached. Try again later.'
				: 'Could not add this volume. Check your settings and try again.';
		}
	} finally {
		addSaving = addButton.disabled = addCancel.disabled = false;
	}
	if (addedId != null) {
		addDialog.close();
		onAdded(addedId);
	}
};
