(() => {
	const byId = name => document.getElementById(`health-${name}`);
	const sections = {
		convert: {verb: 'Convert', review: 'Review conversion', empty: 'No files need a supported format conversion.'},
		rename: {verb: 'Rename', review: 'Review renames', empty: 'No filenames need changes.'},
		unlinked: {empty: 'No unlinked files or folders found.'},
		duplicates: {empty: 'No issues with multiple linked files found.'}
	};
	const pageSize = 12;
	const scanMessage = 'Scanning the library… Large libraries may take a few minutes.';
	const scans = new Map();
	const narrow = matchMedia('(max-width: 960px)');
	const selected = new Set();
	const expanded = new Set();
	const filter = byId('filter');
	const format = byId('format');
	const dialog = byId('confirm');
	const triggers = new Map();
	let mode = 'convert', apiKey, rows = [], page = 0, generation = 0;
	let loading = true, failed = false, applying = false, activeRow = null, draft;
	const standalone = () => mode === 'scan-credits' || mode === 'comic-info';


	function element(tag, className, text) {
		const el = document.createElement(tag);
		if (className) el.className = className;
		if (text !== undefined) el.textContent = text;
		return el;
	}

	const basename = path => path.split(/[\\/]/).filter(Boolean).at(-1) || path;
	const extension = path => basename(path).match(/\.([^.]+)$/)?.[1].toUpperCase() || '—';
	const quantity = (count, singular, plural = `${singular}s`) => `${count} ${count === 1 ? singular : plural}`;
	const groupKey = row => row.volume_id ? `volume-${row.volume_id}` : row.root_file ? 'loose' : 'folders';
	const groupTitle = row => row.files && row.year ? `${row.title} (${row.year})`
		: row.title || (row.root_file ? 'Loose files' : 'Unimported folders');
	const rowTitle = row => row.files ? `Issue #${row.issue_number}` : basename(row.before);
	const fileSize = new Intl.NumberFormat(undefined, {style: 'unit', unit: 'megabyte', maximumFractionDigits: 2});
	const rowKey = row => row.token ?? row.before;
	const hasFilter = () => Boolean(filter.value.trim() || (mode === 'convert' && format.value));
	const catalogCovers = new WeakMap();

	function groupResults() {
		const groups = new Map();
		const term = filter.value.trim().toLowerCase();
		for (const row of rows) {
			if (mode === 'convert' && format.value && extension(row.before) !== format.value) continue;
			if (![groupTitle(row), rowTitle(row), row.before, row.after, ...(row.files?.map(file => file.path) ?? [])].some(value => value?.toLowerCase().includes(term))) continue;
			const key = groupKey(row);
			if (!groups.has(key)) groups.set(key, {key, title: groupTitle(row), rows: []});
			groups.get(key).rows.push(row);
		}
		return [...groups.values()];
	}

	function checkbox(label, items, focus) {
		const input = element('input');
		input.type = 'checkbox';
		input.setAttribute('aria-label', label);
		const checked = items.filter(row => selected.has(rowKey(row))).length;
		input.checked = checked === items.length;
		input.indeterminate = checked > 0 && !input.checked;
		input.disabled = applying;
		input.onchange = () => {
			for (const row of items) input.checked ? selected.add(rowKey(row)) : selected.delete(rowKey(row));
			render();
			focus()?.focus();
		};
		return input;
	}

	function paths(row) {
		const list = element('dl', 'health-paths');
		const fields = row.files ? row.files.map(file => [
			`${extension(file.path)} · ${file.size < 10000 ? `${file.size} B` : fileSize.format(file.size / 1000000)}`
			+ (file.issue_count > 1 ? ` · Linked to ${quantity(file.issue_count, 'issue')}` : ''), file.path
		]) : [[row.count ? 'Folder path' : 'Current path', row.before]];
		if (row.after) fields.push([mode === 'convert' ? 'After conversion' : 'Proposed name and path', row.after]);
		for (const [label, path] of fields) {
			const field = element('div', 'health-path');
			field.append(element('dt', '', label), element('dd', '', path));
			list.append(field);
		}
		return list;
	}

	function coverImage(frame, url, alt) {
		if (!url) {
			frame.textContent = 'Cover unavailable';
			return;
		}
		const image = element('img');
		image.loading = 'lazy';
		image.decoding = 'async';
		image.referrerPolicy = 'no-referrer';
		image.alt = alt;

		const pending = element('span', '', 'Loading cover…');
		// Reserve space before loading; lazy images must not be display:none.
		image.classList.add('health-cover-loading');

		image.onload = () => { image.classList.remove('health-cover-loading'); pending.remove(); };
		image.onerror = () => { image.remove(); pending.textContent = 'Cover unavailable'; };
		frame.replaceChildren(pending, image);
		image.src = url;
	}

	function openDuplicate(row, notice = '') {
		if (applying || mode !== 'duplicates') return;
		const modal = byId('duplicate-dialog');
		const body = byId('duplicate-body');
		const footer = byId('duplicate-actions');
		const status = byId('duplicate-status');
		const heading = byId('duplicate-heading');
		const endpoint = `/library-health/duplicates/${row.issue_id}`;
		const current = generation;
		const order = groupResults().flatMap(group => group.rows.map(entry => entry.issue_id));
		const next = order.slice(order.indexOf(row.issue_id) + 1);
		const origin = triggers.get(row);
		heading.textContent = `${groupTitle(row)} · ${rowTitle(row)}`;
		byId('duplicate-close').disabled = false;
		modal.onclose = () => { if (!applying && !modal.open) (origin?.isConnected ? origin : filter).focus({preventScroll: true}); };
		modal.oncancel = event => { if (applying) event.preventDefault(); };
		status.textContent = notice || 'Choose the copy you want to keep.';

		const gallery = element('div', 'health-cover-grid');
		const cards = new Map();
		const card = (title, parent) => {
			const item = element('div', 'health-cover-card');
			const frame = element('div', 'health-cover-frame', 'Loading cover…');
			item.append(frame, element('strong', '', title));
			parent.append(item);
			return {item, frame};
		};
		let keepId, plan, version = 0;
		const button = (text, action, extra = '') => {
			const control = element('button', `health-button ${extra}`, text);
			control.type = 'button';
			control.onclick = action;
			return control;
		};
		const compare = button('Review removals', () => confirm(plan), 'health-primary');
		compare.disabled = true;
		const fieldset = element('fieldset', 'health-duplicate-copies');
		fieldset.append(element('legend', '', 'Compare covers and choose one keeper'), gallery);
		for (const file of row.files) {
			const name = basename(file.path);
			const {item, frame} = card(name, gallery);
			item.title = file.path;
			item.classList.add('health-keeper-card');
			const url = file.cover ? `${url_base}/api${endpoint}/files/${file.id}/cover?${new URLSearchParams({api_key: apiKey, token: row.token})}` : null;
			coverImage(frame, url, `Cover from ${name}`);
			const radio = element('input');
			radio.type = 'radio';
			radio.name = 'keeper';
			radio.setAttribute('aria-label', `Keep ${name}`);
			radio.onchange = () => check(file.id);
			item.onclick = event => { if (!event.target.closest('label')) radio.click(); };
			const label = element('label', 'health-preferred-choice');
			label.append(radio, 'Keep this copy');
			const badge = element('span', 'health-copy-state');
			item.append(element('span', 'health-hint',
				`${extension(file.path)} · ${file.size < 10000 ? `${file.size} B` : fileSize.format(file.size / 1000000)} · ${quantity(file.issue_count, 'linked issue')}`), label, badge);
			cards.set(file.id, {item, badge});
		}
		const reference = element('details', 'health-duplicate-reference');
		reference.append(element('summary', '', 'Comic Vine reference cover'));
		const catalog = card('Comic Vine reference', reference).frame;
		reference.addEventListener('toggle', () => {
			if (!reference.open || catalog.querySelector('img')) return;
			if (!catalogCovers.has(row)) catalogCovers.set(row, fetchAPI(`/issues/${row.issue_id}/cover`, apiKey)
				.then(data => data?.result?.url).catch(() => null));
			catalogCovers.get(row).then(url => coverImage(catalog, url, `Catalog cover for ${rowTitle(row)}`));
		});
		const comparison = element('div');
		comparison.append(fieldset, reference);
		function showComparison() {
			body.replaceChildren(comparison);
			footer.replaceChildren(compare);
			body.scrollTop = 0;
		}
		async function check(id) {
			const ticket = ++version;
			keepId = id;
			plan = null;
			compare.disabled = true;
			compare.textContent = 'Review removals';
			status.textContent = 'Checking which copies can be removed…';
			for (const [fileId, {item, badge}] of cards) {
				item.toggleAttribute('data-keeper', fileId === id);
				badge.textContent = fileId === id ? 'Keep' : '';
			}
			try {
				const {result} = await fetchAPI(`${endpoint}/removals`, apiKey, {keep_id: id, token: row.token});
				if (!comparison.isConnected || !modal.open || current !== generation || ticket !== version) return;
				plan = result;
				for (const file of result.removals) cards.get(file.id).badge.textContent = 'Remove';
				for (const file of result.protected) cards.get(file.id).badge.textContent = `Protected: ${file.reason}`;
				const count = result.removals.length;
				compare.disabled = !count;
				if (count) compare.textContent = `Review removal of ${quantity(count, 'copy', 'copies')}`;
				status.textContent = `${count ? `${quantity(count, 'copy', 'copies')} marked for removal.` : 'No copies can be removed with this keeper.'}`
					+ (result.protected.length ? ` ${quantity(result.protected.length, 'protected file')} will stay.` : '');
			} catch (error) {
				const message = await removalError(error, 'Could not check the files. Refresh the scan and try again.');
				if (comparison.isConnected && modal.open && current === generation && ticket === version) status.textContent = message;
			}
		}
		function confirm(reviewed) {
			if (!reviewed?.removals.length) return;
			const count = quantity(reviewed.removals.length, 'copy', 'copies');
			status.textContent = `Permanently remove ${count}? Only the files marked Remove will be deleted.`;
			const list = element('ul', 'health-duplicate-plan');
			list.append(element('li', '', `Keep: ${reviewed.keep}`),
				...reviewed.removals.map(file => element('li', '', `Remove: ${file.path}`)),
				...reviewed.protected.map(file => element('li', '', `Protected: ${file.path} — ${file.reason}`)));
			body.replaceChildren(list);
			body.scrollTop = 0;
			const back = button('Back', () => {
				showComparison();
				status.textContent = `${count} marked for removal.`;
				compare.focus();
			});
			const submit = (advance) => applyRemoval({endpoint, keepId, token: reviewed.token, current, next: advance ? next : []});
			footer.replaceChildren(back, button(`Remove ${count}`, () => submit(false), 'health-danger'));
			if (next.length) footer.append(button('Confirm and next', () => submit(true), 'health-danger'));
			back.focus();
		}
		showComparison();
		if (!modal.open) modal.showModal();
		byId('duplicate-close').focus();
	}

	function preview(row) {
		const pane = element('aside', 'health-preview health-panel');
		pane.id = 'health-preview';
		pane.setAttribute('aria-labelledby', 'health-preview-heading');
		if (!row) {
			const heading = element('h2', '', 'Change preview');
			heading.id = 'health-preview-heading';
			pane.append(element('p', 'health-kicker', 'Review pane'), heading,
				element('p', 'health-hint', mode === 'duplicates' ? 'Choose an issue to compare its linked files. Nothing is changed.'
						: 'Open a series and choose a file or folder to see its details here.'));
			return pane;
		}
		const top = element('div', 'health-preview-heading');
		const label = element('div');
		const heading = element('h2', '', rowTitle(row));
		heading.id = 'health-preview-heading';
		heading.tabIndex = -1;
		label.append(element('p', 'health-kicker', row.files ? 'Duplicate review' : row.count ? 'Folder preview' : 'File preview'), heading);
		const close = element('button', 'health-button', 'Close');
		close.type = 'button';
		close.setAttribute('aria-label', 'Close preview');
		close.onclick = () => {
			activeRow = null;
			render();
			triggers.get(row)?.focus();
		};
		top.append(label, close);
		pane.append(top, element('p', 'health-preview-series', groupTitle(row)), paths(row));
		if (row.after) {
			pane.append(element('p', 'health-hint', mode === 'rename'
				? 'Existing issue links are preserved. The volume folder stays in place.'
				: 'Existing issue links are preserved. Issue packs are not extracted here.'));
		} else if (row.root_file) {
			pane.append(element('p', 'health-hint', 'Upload this file from a volume page, or place it in a series folder and use Volumes → Import.'));
		} else {
			const action = element('a', 'health-button health-preview-action', row.volume_id
				? 'Link to issues' : `Review in Import (${quantity(row.count, 'file')})`);
			const folder = row.before.replace(/[\[*?]/g, char => `[${char}]`);
			action.href = row.volume_id ? `${url_base}/volumes/${row.volume_id}#link-file=${encodeURIComponent(row.before)}`
				: `${url_base}/library-import#folder=${encodeURIComponent(folder)}`;
			pane.append(action);
		}
		return pane;
	}

	function renderGroup(group, index) {
		const block = element('section', 'health-group');
		const head = element('div', 'health-group-heading');
		const id = `health-group-${index}`;
		const open = expanded.has(group.key);
		const toggle = element('button', 'health-group-toggle');
		toggle.type = 'button';
		toggle.id = `${id}-toggle`;
		toggle.setAttribute('aria-expanded', open);
		toggle.setAttribute('aria-controls', id);
		const files = element('ul', 'health-files');
		files.id = id;
		files.hidden = !open;
		files.setAttribute('aria-labelledby', toggle.id);
		toggle.onclick = () => {
			if (open) {
				expanded.delete(group.key);
				if (activeRow && groupKey(activeRow) === group.key) activeRow = null;
			} else expanded.add(group.key);
			render();
			document.getElementById(toggle.id)?.focus();
		};
		const count = quantity(group.rows.length, mode === 'duplicates' ? 'issue' : group.key === 'folders' ? 'folder' : 'file');
		toggle.append(element('span', 'health-group-title', group.title), element('span', 'health-chip', count),
			element('span', 'health-chevron'));
		if (mode !== 'duplicates') {
			const input = checkbox(`Select all matching ${mode === 'unlinked' ? 'items' : 'files'} in ${group.title}`, group.rows,
				() => document.getElementById(`${id}-select`));
			input.id = `${id}-select`;
			head.append(input);
		}
		head.append(toggle);
		if (open) for (const row of group.rows) files.append(renderRow(row));
		block.append(head, files);
		return block;
	}

	function renderRow(row) {
		const item = element('li', 'health-file');
		const line = element('div', 'health-file-line');
		line.toggleAttribute('data-active', row === activeRow);
		const open = element('button', 'health-file-button');
		open.type = 'button';
		open.setAttribute('aria-expanded', row === activeRow);
		if (row === activeRow) open.setAttribute('aria-controls', 'health-preview');
		triggers.set(row, open);
		open.onclick = () => {
			if (row.files) return openDuplicate(row);
			activeRow = row === activeRow ? null : row;
			render();
			if (activeRow && narrow.matches) byId('preview-heading').focus();
			else triggers.get(row)?.focus();
		};
		open.append(element('span', 'health-file-name', rowTitle(row)));
		if (row.files) {
			open.removeAttribute('aria-expanded');
			open.setAttribute('aria-haspopup', 'dialog');
			open.append(element('span', 'health-chip', quantity(row.files.length, 'file')), element('span', 'health-chip', 'Compare'));
		}
		if (mode === 'convert') {
			const meta = element('span', 'health-file-meta');
			meta.append(element('span', 'health-format-chip', extension(row.before)), '→',
				element('span', 'health-format-chip health-format-to', extension(row.after)));
			open.append(meta);
		} else if (row.count) open.append(element('span', 'health-chip', quantity(row.count, 'file')));
		open.append(element('span', 'health-chevron'));
		if (mode !== 'duplicates') line.append(checkbox(`Select ${row.before}`, [row], () => triggers.get(row)?.previousElementSibling));
		line.append(open);
		item.append(line);
		if (narrow.matches && row === activeRow) item.append(preview(row));
		return item;
	}

	function render() {
		if (standalone()) return;
		byId('workspace').classList.toggle('health-duplicate-workspace', mode === 'duplicates');
		const groups = groupResults();
		const last = Math.max(0, Math.ceil(groups.length / pageSize) - 1);
		page = Math.min(page, last);
		const start = page * pageSize;
		const visible = groups.slice(start, start + pageSize);
		if (activeRow && !visible.some(group => expanded.has(group.key) && group.rows.includes(activeRow))) activeRow = null;
		triggers.clear();
		const list = byId('results');
		list.replaceChildren(...visible.map(renderGroup));
		if (!visible.length) {
			const message = loading ? scanMessage : failed ? 'The scan did not finish. Refresh to try again.'
				: rows.length ? 'No results match these filters.' : sections[mode].empty;
			const empty = element('p', 'health-empty', message);
			if (loading) empty.setAttribute('role', 'status');
			list.append(empty);
		}
		byId('pane').replaceChildren(...(narrow.matches || mode === 'duplicates' ? [] : [preview(activeRow)]));
		const pageCount = groups.length > pageSize ? `${start + 1}–${start + visible.length} of ` : '';
		byId('page').textContent = groups.length ? `${pageCount}${quantity(groups.length, 'group')}` : '';
		byId('pagination').hidden = !last;
		byId('prev').disabled = page === 0;
		byId('next').disabled = page === last;
		byId('refresh').disabled = loading || applying;
		const all = byId('select-all');
		all.hidden = mode === 'duplicates';
		all.textContent = hasFilter() ? 'Select all matches' : 'Select all';
		all.disabled = mode === 'duplicates' || loading || applying || !groups.some(group => group.rows.some(row => !selected.has(rowKey(row))));
		byId('selection').hidden = !selected.size;
		byId('selected').textContent = `${quantity(selected.size, mode === 'unlinked' ? 'item' : 'file')} selected`;
		byId('clear').disabled = applying;
		byId('apply').disabled = loading || applying || !selected.size;
		byId('apply').textContent = applying ? 'Batch in progress…' : `${sections[mode].review || 'Review selected'} (${selected.size})`;
	}

	function renderFilters() {
		byId('duplicates-note').hidden = mode !== 'duplicates';
		const label = mode === 'duplicates' ? 'Search series, issue, filename, or path' : 'Search series, filename, or path';
		filter.placeholder = label;
		filter.setAttribute('aria-label', label);
		const value = format.value;
		const options = [...new Set(rows.map(row => extension(row.before)))].sort();
		format.replaceChildren(new Option('Format: All', ''), ...options.map(value => new Option(value, value)));
		format.hidden = mode !== 'convert' || options.length < 2;
		if (!format.hidden && options.includes(value)) format.value = value;
	}

	function load(refresh = false) {
		++generation;
		const hash = location.hash.slice(1);
		const section = ['metadata', 'comic-info'].includes(hash) ? 'comic-info' : hash;
		const credits = section === 'scan-credits';
		mode = credits || section === 'comic-info' || Object.hasOwn(sections, section) ? section : 'convert';
		if (dialog.open) dialog.close('cancel');
		if (byId('comic-confirm').open) byId('comic-confirm').close('cancel');
		if (byId('duplicate-dialog').open) byId('duplicate-dialog').close();
		if (byId('credit-dialog').open) byId('credit-dialog').close();
		byId('credits').hidden = !credits;
		byId('comic-info').hidden = mode !== 'comic-info';
		byId('credits').closest('main').classList.toggle('health-show-credits', standalone());
		for (const name of ['toolbar', 'workspace', 'refresh']) byId(name).hidden = standalone();
		if (standalone()) for (const name of ['duplicates-note', 'selection', 'outcome']) byId(name).hidden = true;
		const tabs = [...document.querySelectorAll('.health-tabs a')];
		for (const a of tabs) {
			if (a.hash === `#${mode === 'comic-info' ? 'metadata' : mode}`) a.setAttribute('aria-current', 'page');
			else a.removeAttribute('aria-current');
		}
		selected.clear();
		expanded.clear();
		activeRow = null;
		page = 0;
		if (standalone()) return;
		if (!scans.has(mode) || refresh) startScan(mode);
		showScan();
	}

	async function startScan(section) {
		const scan = {pending: true, retired: new Set()};
		scans.set(section, scan);
		try {
			const {result} = await fetchAPI(`/library-health/${section}`, apiKey);
			result.rows = result.rows.filter(row => !scan.retired.has(row.before));
			scan.result = result;
		} catch {
			scan.failed = true;
		} finally {
			scan.pending = false;
			delete scan.retired;
			if (mode === section && scans.get(section) === scan) showScan();
		}
	}

	function showScan(openFirst = true) {
		if (standalone()) return;
		const scan = scans.get(mode);
		loading = scan.pending;
		failed = !!scan.failed;
		rows = scan.result?.rows ?? [];
		renderFilters();
		if (openFirst) {
			const first = groupResults()[0];
			if (first) expanded.add(first.key);
		}
		for (const tab of document.querySelectorAll('.health-tabs a')) {
			const badge = tab.querySelector('span');
			const results = scans.get(tab.hash.slice(1))?.result;
			badge.className = 'health-chip';
			badge.hidden = !results;
			if (results) badge.textContent = results.rows.length;
		}
		const result = scan.result;
		const preference = mode !== 'convert' || !result ? '' : result.formats.length
			? ` · Preferred: ${result.formats.join(' → ')}` : ' · No preferred formats configured';
		const warnings = result?.warnings.length ? ` · Could not scan: ${result.warnings.join(', ')}` : '';
		byId('status').textContent = result ? `${quantity(rows.length, mode === 'duplicates' ? 'issue with multiple files' : 'result', mode === 'duplicates' ? 'issues with multiple files' : 'results')}${preference}${warnings}` : '';
		render();
	}

	function changeFilter() {
		page = 0;
		const first = groupResults()[0];
		if (first) expanded.add(first.key);
		render();
	}

	function review() {
		if (mode === 'duplicates' || loading || applying || !selected.size) return;
		const items = rows.filter(row => selected.has(rowKey(row)));
		const readOnly = mode === 'unlinked';
		draft = readOnly ? null : {generation, mode, items: items.map(({volume_id, before, token}) => ({volume_id, before, token}))};
		const label = readOnly ? `${quantity(items.length, 'unlinked item')} selected` : `${sections[mode].verb} ${quantity(items.length, 'file')}`;
		byId('confirm-kicker').textContent = readOnly ? 'Unlinked' : 'Confirm changes';
		byId('confirm-heading').textContent = readOnly ? label : `${label}?`;
		byId('confirm-note').textContent = readOnly ? 'No files will be changed. Use the review pane to link or import individual results.'
			: 'Only the files listed here will be queued. Existing issue links will be preserved.';
		byId('cancel').textContent = readOnly ? 'Close' : 'Cancel';
		byId('queue').hidden = readOnly;
		byId('queue').classList.remove('health-danger');
		byId('queue').textContent = label;
		const list = byId('confirm-list');
		list.replaceChildren(...items.map(row => {
			const entry = element('li');
			const comparison = paths(row);
			comparison.classList.remove('health-paths');
			entry.append(comparison);
			return entry;
		}));
		dialog.returnValue = 'cancel';
		dialog.showModal();
		list.scrollTop = 0;
	}


	function showOutcome(operation, {state, total, processed, results}) {
		const converted = operation === 'convert';
		const tags = operation === 'comic-info';
		const outcome = id => byId(`${tags ? 'comic-' : ''}outcome-${id}`);
		const label = tags ? 'Metadata tagging' : converted ? 'Conversion' : 'Rename';
		const past = tags ? 'tagged' : converted ? 'converted' : 'renamed';
		const status = outcome('status');
		let text;
		if (state === 'queued') text = `${label} queued for ${quantity(total, 'file')}.`;
		else if (state === 'running') text = `${label} in progress: ${processed} of ${quantity(total, 'file')} processed.`;
		else {
			const count = status => results.filter(item => item.status === status).length;
			const unfinished = total - results.length;
			text = `${label} ${state}: ${count('updated')} ${past}, ${count('skipped')} skipped, ${count('failed')} failed`
				+ (tags && count('held') ? `, ${count('held')} held` : '')
				+ (unfinished ? `, ${unfinished} not processed.` : '.');
			const details = outcome('details');
			details.open = results.some(item => item.status !== 'updated' || item.message);
			const visible = tags && results.length > 100 ? results.filter(item => item.status !== 'updated' || item.message).slice(0, 100) : results;
			if (tags && visible.length && results.length > 100) text += ' Showing up to 100 exceptions below.';
			details.hidden = !visible.length;
			outcome('files').replaceChildren(...visible.map(item => {
				const result = {updated: tags ? 'Tagged' : converted ? 'Converted' : 'Renamed', skipped: 'Skipped', failed: 'Failed', held: 'Held'}[item.status];
				const line = element('li', '', `${result}: ${basename(item.before)}`
					+ (item.status === 'updated' && item.after ? ` → ${basename(item.after)}` : '')
					+ (item.message ? ` — ${item.message}` : ''));
				line.title = item.before;
				return line;
			}));
		}
		if (status.textContent !== text) status.textContent = text;
	}

	async function watchJob(jobId, operation) {
		let errors = 0;
		for (;;) {
			try {
				const {result} = await fetchAPI(`/library-health/jobs/${jobId}`, apiKey);
				showOutcome(operation, result);
				errors = 0;
				if (result.state !== 'queued' && result.state !== 'running') return result;
			} catch (error) {
				if (error?.status === 404 || ++errors >= 3) throw error;
				byId(operation === 'comic-info' ? 'comic-outcome-status' : 'outcome-status').textContent = 'Could not check batch progress. Retrying…';
			}
			await new Promise(resolve => setTimeout(resolve, 1000));
		}
	}

	async function removalError(error, fallback) {
		if (!(error instanceof Response)) return fallback;
		const data = await error.json().catch(() => null);
		return data?.result?.message || fallback;
	}

	async function applyRemoval({endpoint, keepId, token, current, next}) {
		if (applying || current !== generation) return;
		applying = true;
		const modal = byId('duplicate-dialog');
		const status = byId('outcome-status');
		byId('duplicate-close').disabled = true;
		for (const control of byId('duplicate-actions').querySelectorAll('button')) control.disabled = true;
		byId('duplicate-status').textContent = 'Removing the reviewed copies…';
		byId('outcome').hidden = false;
		byId('outcome-details').hidden = true;
		let complete = false;
		try {
			const response = await sendAPI('POST', `${endpoint}/removals`, apiKey, {}, {keep_id: keepId, token});
			const {result} = await response.json();
			status.textContent = result.message;
			complete = result.removed;
		} catch (error) {
			status.textContent = await removalError(error, 'Could not confirm removal. Check the refreshed scan before retrying.');
		} finally {
			applying = false;
			byId('duplicate-close').disabled = false;
			const stillHere = modal.open && current === generation && mode === 'duplicates';
			scans.clear();
			if (stillHere) {
				await startScan('duplicates');
				if (modal.open && current === generation && mode === 'duplicates') {
					const matching = new Map(groupResults().flatMap(group => group.rows.map(row => [row.issue_id, row])));
					const target = complete && next.map(id => matching.get(id)).find(Boolean);
					if (target) openDuplicate(target, status.textContent + ' Choose the next keeper.');
					else { modal.close(); byId('outcome').focus({preventScroll: true}); }
				}
			} else load();
		}
	}

	async function queue() {
		const request = draft;
		draft = null;
		if (dialog.returnValue !== 'apply' || request?.generation !== generation || applying) return;
		applying = true;
		byId('outcome').hidden = false;
		byId('outcome-details').hidden = true;
		byId('outcome-files').replaceChildren();
		const status = byId('outcome-status');
		status.textContent = `Queuing changes for ${quantity(request.items.length, 'file')}…`;
		render();
		byId('outcome').focus();
		let jobId;
		try {
			const response = await sendAPI('POST', `/library-health/${request.mode}`, apiKey, {}, request.items);
			jobId = (await response.json()).result.job_id;
			if (request.generation === generation) selected.clear();
			render();
			const {results} = await watchJob(jobId, request.mode);
			const updated = new Set(results.filter(item => item.status === 'updated').map(item => item.before));
			for (const [section, scan] of scans) {
				if (section === 'duplicates') {
					if (updated.size) scans.delete(section);
					continue;
				}
				if (section === 'unlinked') continue;
				if (scan.pending) for (const before of updated) scan.retired.add(before);
				if (scan.result) scan.result.rows = scan.result.rows.filter(row => !updated.has(row.before));
			}
			if (mode === 'duplicates' && !scans.has(mode)) load();
			else showScan(false);
		} catch (error) {
			status.textContent = error?.status === 413 ? 'This selection is too large to send in one request. Filter the list and try a smaller selection.'
				: jobId ? 'Could not confirm the batch outcome. It may still be running. Check System → Tasks before retrying.'
				: 'Could not confirm that the batch was queued. Check System → Tasks before retrying.';
		} finally {
			applying = false;
			render();
		}
	}

	function wireCredits() {
		const endpoint = '/library-health/scan-credits';
		const search = byId('credit-search'), scanForm = byId('credit-scan');
		const volume = scanForm.elements.volume, reference = scanForm.elements.reference;
		const list = byId('credit-results'), next = byId('credit-next'), status = byId('credit-status');
		const modal = byId('credit-dialog'), images = byId('credit-images');
		const download = byId('credit-download'), feedback = byId('credit-feedback');
		let revision = 0, review = 0, cursor = null, count = 0, matches = 0;

		function reset() {
			++revision;
			list.replaceChildren();
			next.hidden = true;
			status.textContent = '';
			cursor = null;
			count = matches = 0;
		}
		const message = async (error, fallback) => {
			try { return (await error.json()).result?.message || fallback; }
			catch { return fallback; }
		};
		search.elements.query.oninput = () => { reset(); scanForm.hidden = true; };
		search.onsubmit = async event => {
			event.preventDefault();
			reset();
			scanForm.hidden = true;
			const request = revision;
			status.textContent = 'Finding series…';
			try {
				const {result} = await fetchAPI(`${endpoint}/series`, apiKey,
					{query: encodeURIComponent(search.elements.query.value.trim())});
				if (request !== revision) return;
				volume.replaceChildren(new Option('Choose a series', ''), ...result.map(item =>
					new Option(`${item.title}${item.year ? ` (${item.year})` : ''}`, item.id)));
				if (result.length === 1) volume.value = result[0].id;
				scanForm.hidden = !result.length;
				status.textContent = !result.length ? 'No matching series with linked CBZs.'
					: result.length === 30 ? 'Showing up to 30 series. Refine the title if needed.' : '';
			} catch {
				if (request === revision) status.textContent = 'Could not find series. Try again.';
			}
		};
		volume.onchange = reference.oninput = reset;

		async function scan(after) {
			const request = ++revision;
			const route = `${endpoint}/${volume.value}`, digest = reference.value.toLowerCase();
			next.hidden = true;
			status.textContent = 'Scanning CBZs…';
			try {
				const {result} = await fetchAPI(route, apiKey, {after, reference: digest});
				if (request !== revision) return;
				for (const row of result.rows) {
					const item = element('li', 'health-credit-result');
					const summary = element('div');
					summary.append(element('strong', '', row.name), element('p', 'health-hint', row.held
						? `Held: ${row.held}` : row.token ? `${quantity(row.remove.length, 'matching page')}` : 'No exact match'));
					item.append(summary);
					if (row.token) {
						matches++;
						const button = element('button', 'health-button', 'Review pages');
						button.setAttribute('aria-label', `Review pages in ${row.name}`);
						button.onclick = () => openReview(`${route}/${row.id}`, digest, row);
						item.append(button);
					}
					list.append(item);
				}
				cursor = result.next;
				count += result.rows.length;
				next.hidden = cursor === null;
				status.textContent = `${quantity(count, 'CBZ')} checked · ${quantity(matches, 'archive')} with reviewable matches`;
			} catch (error) {
				const reason = await message(error, 'Could not scan these CBZs. Try again.');
				if (request !== revision) return;
				status.textContent = reason;
				next.hidden = cursor === null;
			}
		}
		scanForm.onsubmit = event => { event.preventDefault(); reset(); scan(0); };
		next.onclick = () => scan(cursor);

		async function openReview(route, digest, row) {
			const current = ++review;
			const active = () => modal.open && review === current;
			const params = {token: row.token, reference: digest};
			byId('credit-title').textContent = row.name;
			images.replaceChildren();
			feedback.textContent = 'Loading page previews…';
			download.disabled = true;
			modal.showModal();
			let complete = true;
			for (const [page, name] of [...row.remove, row.first_retained].entries()) {
				const caption = `${page < row.remove.length ? 'Proposed removal' : 'First retained page'}: ${name}`;
				const frame = element('figure');
				const image = element('img');
				image.alt = caption;
				image.referrerPolicy = 'no-referrer';
				frame.append(image, element('figcaption', '', caption));
				images.append(frame);
				image.src = `${url_base}/api${route}?${new URLSearchParams({...params, page, api_key: apiKey})}`;
				try { await image.decode(); }
				catch {
					image.replaceWith(element('p', 'health-hint', 'Preview unavailable'));
					complete = false;
				}
				if (!active()) return;
			}
			feedback.textContent = complete ? '' : 'One or more pages could not be previewed. Reopen the review or scan again.';
			download.disabled = !complete;
			download.onclick = async () => {
				if (!complete || !active()) return;
				download.disabled = true;
				feedback.textContent = 'Verifying and preparing the cleaned copy…';
				try {
					const response = await sendAPI('POST', route, apiKey, {}, {...params, confirmed: true});
					const data = await response.blob();
					if (!active()) return;
					const link = element('a');
					link.download = row.name.slice(0, -4) + ' (cleaned).cbz';
					link.href = URL.createObjectURL(data);
					link.click();
					setTimeout(() => URL.revokeObjectURL(link.href), 30000);
					feedback.textContent = 'Cleaned copy sent to your browser. The original is unchanged.';
				} catch (error) {
					const reason = await message(error, 'Could not download the cleaned copy. Scan and review again.');
					if (active()) feedback.textContent = reason;
				} finally {
					if (active()) download.disabled = false;
				}
			};
		}
	}

	function wireComicBulk() {
		const endpoint = '/library-health/comic-info';
		const audit = byId('comic-audit'), status = byId('comic-audit-status'), list = byId('comic-audit-results');
		const filter = byId('comic-filter'), all = byId('comic-all'), clear = byId('comic-clear');
		const apply = byId('comic-apply'), confirm = byId('comic-confirm');
		const prev = byId('comic-prev-page'), next = byId('comic-next-page');
		const groups = {eligible: [], held: [], current: []};
		const selected = new Set(), pageSize = 40;
		let page = 0, busy = false, complete = false;
		function renderRows() {
			const rows = groups[filter.value], pages = Math.ceil(rows.length / pageSize);
			page = Math.max(0, Math.min(page, pages - 1));
			list.replaceChildren(...rows.slice(page * pageSize, (page + 1) * pageSize).map(row => {
				const item = element('li', 'health-credit-result');
				const title = `${row.series ? `${row.series} · ` : ''}${row.name}`;
				if (row.token) {
					const label = element('label'), box = element('input');
					box.type = 'checkbox';
					box.checked = selected.has(row.id);
					box.disabled = busy || !complete;
					box.onchange = () => { if (box.checked) selected.add(row.id); else selected.delete(row.id); controls(); };
					label.append(box, document.createTextNode(` ${title}`));
					item.append(label);
				} else item.append(element('strong', '', title));
				if (row.reason) item.append(element('p', '', row.reason));
				if (row.changes) {
					const details = element('details');
					details.append(element('summary', '', row.status === 'missing' ? 'Missing metadata · proposed fields' : 'Proposed changes'));
					for (const [key, value] of Object.entries(row.changes))
						details.append(element('p', '', `${key}: ${value.before ?? '—'} → ${value.after}`));
					item.append(details);
				}
				return item;
			}));
			byId('comic-page').textContent = pages ? `Page ${page + 1} of ${pages}` : '';
			prev.disabled = page === 0;
			next.disabled = page + 1 >= pages;
			controls();
		}
		function controls() {
			audit.disabled = busy;
			all.disabled = busy || !complete || !groups.eligible.length;
			clear.disabled = busy || !selected.size;
			apply.disabled = busy || !complete || !selected.size;
			apply.textContent = selected.size ? `Review selected (${selected.size.toLocaleString()})` : 'Review selected';
		}
		audit.onclick = async () => {
			if (busy) return;
			busy = true; complete = false; page = 0;
			for (const rows of Object.values(groups)) rows.length = 0;
			selected.clear(); renderRows();
			status.textContent = 'Scanning registered comics…';
			let after = '0', through, scanned = 0;
			try {
				do {
					const {result} = await fetchAPI(endpoint, apiKey, through === undefined ? {after} : {after, through});
					for (const row of result.files) groups[row.token ? 'eligible' : row.status].push(row);
					scanned += result.files.length;
					({after, through} = result);
					status.textContent = `${scanned.toLocaleString()} checked · ${groups.eligible.length.toLocaleString()} ready to tag · ${groups.held.length.toLocaleString()} held · ${groups.current.length.toLocaleString()} current`;
				} while (after !== null);
				complete = true;
				status.textContent += ' · scan complete. No files changed.';
			} catch {
				status.textContent = 'Scan stopped before completion. No files changed. Start a new scan to apply changes.';
			} finally { busy = false; renderRows(); }
		};
		filter.onchange = () => { page = 0; renderRows(); };
		prev.onclick = () => { page--; renderRows(); };
		next.onclick = () => { page++; renderRows(); };
		clear.onclick = () => { selected.clear(); renderRows(); };
		all.onclick = () => { for (const row of groups.eligible) selected.add(row.id); renderRows(); };
		apply.onclick = () => {
			if (busy || !complete || !selected.size) return;
			confirm.returnValue = '';
			byId('comic-confirm-count').textContent = `You selected ${selected.size.toLocaleString()} reviewed files.`;
			confirm.showModal();
		};
		confirm.addEventListener('close', async () => {
			if (confirm.returnValue !== 'apply' || busy || !complete || !selected.size) return;
			busy = true; renderRows();
			byId('comic-outcome').hidden = false;
			byId('comic-outcome-details').hidden = true;
			byId('comic-outcome-status').textContent = 'Submitting metadata run…';
			try {
				const files = groups.eligible.filter(row => selected.has(row.id)).map(({id, token}) => ({id, token}));
				await sendAPI('POST', endpoint, apiKey, {}, {confirmed: true, files, track_run: true});
				byId('comic-outcome').hidden = true;
				window.dispatchEvent(new Event('metadata-run-submitted'));
				status.textContent = 'Follow this run above. Scan again for a fresh review after it ends.';
			} catch (error) {
				byId('comic-outcome').hidden = true;
				status.textContent = error?.status === 409 ? 'A metadata run is already active.'
					: 'Could not confirm submission. Check the run status before retrying.';
			} finally { busy = false; complete = false; selected.clear(); renderRows(); }
		});
	}

	function wireComicInfo() {
		const search = byId('comic-search'), form = byId('comic-scan'), volume = form.elements.volume;
		const status = byId('comic-status'), list = byId('comic-results'), next = byId('comic-next');
		const labels = {missing: 'Missing metadata', different: 'Proposed changes', current: 'Current', held: 'Needs review'};
		let revision = 0, cursor = null;
		function reset() {
			++revision;
			cursor = null;
			next.hidden = true;
			list.replaceChildren();
			status.textContent = '';
		}
		search.elements.query.oninput = () => { reset(); form.hidden = true; };
		search.onsubmit = async event => {
			event.preventDefault();
			reset();
			form.hidden = true;
			const request = revision;
			status.textContent = 'Finding series…';
			try {
				const {result} = await fetchAPI('/library-health/scan-credits/series', apiKey,
					{query: encodeURIComponent(search.elements.query.value.trim())});
				if (request !== revision) return;
				volume.replaceChildren(new Option('Choose a series', ''), ...result.map(item =>
					new Option(`${item.title}${item.year ? ` (${item.year})` : ''}`, item.id)));
				if (result.length === 1) volume.value = result[0].id;
				form.hidden = !result.length;
				status.textContent = !result.length ? 'No matching series with linked CBZs.'
					: result.length === 30 ? 'Showing up to 30 series. Refine the title if needed.' : '';
			} catch {
				if (request === revision) status.textContent = 'Could not find series. Try again.';
			}
		};
		async function scan(after) {
			const request = ++revision;
			next.hidden = true;
			status.textContent = 'Reading metadata…';
			try {
				const {result} = await fetchAPI(`/library-health/comic-info/${volume.value}`, apiKey, {after});
				if (request !== revision) return;
				for (const row of result.files) {
					const item = element('li', 'health-credit-result');
					const issue = row.issue_cv_id ? ` · #${row.issue_number} · CV ${row.issue_cv_id}` : '';
					item.append(element('strong', '', `${row.name}${issue} · ${labels[row.status]}`));
					if (row.reason) item.append(element('p', '', row.reason));
					if (Object.keys(row.changes ?? {}).length) {
						const details = element('details');
						details.append(element('summary', '', 'Field preview'));
						for (const [field, {before, after: value}] of Object.entries(row.changes))
							details.append(element('p', '', `${field}: ${before ?? '—'} → ${value}`));
						item.append(details);
					}
					list.append(item);
				}
				cursor = result.after;
				next.hidden = cursor === null;
				status.textContent = `Comic Vine series ${result.series_cv_id} · ${list.children.length} files previewed · no files changed.`;
			} catch {
				if (request !== revision) return;
				status.textContent = 'Could not preview metadata. Try again.';
				next.hidden = cursor === null;
			}
		}
		volume.onchange = reset;
		form.onsubmit = event => { event.preventDefault(); reset(); scan(0); };
		next.onclick = () => { if (cursor !== null) scan(cursor); };
	}

	usingApiKey().then(key => {
		apiKey = key;
		wireCredits();
		wireComicBulk();
		wireComicInfo();
		window.addEventListener('hashchange', () => load());
		narrow.addEventListener('change', render);
		byId('refresh').onclick = () => load(true);
		byId('select-all').onclick = () => {
			for (const group of groupResults()) for (const row of group.rows) selected.add(rowKey(row));
			render();
			byId('apply').focus();
		};
		filter.oninput = changeFilter;
		format.onchange = changeFilter;
		byId('prev').onclick = () => { page--; render(); };
		byId('next').onclick = () => { page++; render(); };
		byId('clear').onclick = () => { selected.clear(); render(); filter.focus(); };
		byId('apply').onclick = review;
		dialog.addEventListener('close', queue);
		byId('duplicate-close').onclick = () => byId('duplicate-dialog').close();
		load();
	});
})();
