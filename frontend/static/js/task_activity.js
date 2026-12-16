(() => {
	const byId = id => document.getElementById(id);
	const trigger = byId('task-activity-open');
	if (!trigger) return;
	const dialog = byId('task-activity'), list = byId('task-activity-list');
	const activeButton = byId('task-activity-active'), historyButton = byId('task-activity-history');
	const count = byId('task-activity-count'), status = byId('task-activity-status');
	const inline = byId('volume-auto-search-status');
	const currentVolume = Number(document.querySelector('main[data-volume-id]')?.dataset.volumeId);
	let key, pending, timer, revision = 0, historyRevision = 0, summaryTimer, summary = '';
	let tasks = [], tasksKnown = false, metadata = null, metadataKnown = false, history = null, historyView = false;
	let tasksUnavailable = false, metadataUnavailable = false, historyUnavailable = false;
	const recent = 12;
	const metadataActive = () => ['queued', 'running'].includes(metadata?.state);
	const isMetadata = task => task.action === 'library_maintenance' && task.display_title === 'Metadata tagging';
	const isLocalSearch = task => inline && task.volume_id === currentVolume && ['auto_search', 'auto_search_issue'].includes(task.action);
	const stamp = seconds => new Date(seconds * 1000).toLocaleString();
	function entry(title, detail, state, metadataRow = false) {
		const row = document.createElement('li');
		const heading = document.createElement(metadataRow ? 'a' : 'strong');
		if (metadataRow) heading.href = `${url_base}/library-health#metadata`;
		heading.textContent = title;
		const line = document.createElement('p');
		line.textContent = detail;
		const label = document.createElement('small');
		label.textContent = state;
		row.append(heading, line, label);
		return row;
	}
	function metadataEntry() {
		const n = v => (v ?? 0).toLocaleString();
		const label = {queued: 'Queued', running: 'Running', interrupted: 'Interrupted', cancelled: 'Cancelled'}[metadata.state]
			|| (metadata.held || metadata.failed || metadata.skipped ? 'Completed with exceptions' : 'Completed');
		const details = metadataActive() ? `${n(metadata.processed)} of ${n(metadata.total)} selected archives processed`
			: `${stamp(metadata.changed)} · ${n(metadata.updated)} updated · ${n(metadata.held)} held · ${n(metadata.failed)} failed`;
		const row = entry('Metadata tagging', details, label, true);
		if (metadataActive() && metadata.total > 0) {
			const progress = document.createElement('progress');
			progress.max = metadata.total;
			progress.value = metadata.processed;
			progress.setAttribute('aria-label', 'Archives processed');
			row.append(progress);
		}
		return row;
	}
	function render() {
		const visible = tasks.filter(t => !isMetadata(t) || !metadata);
		const total = visible.length + Number(metadataActive());
		count.hidden = total === 0;
		count.textContent = total;
		count.setAttribute('aria-label', `${total} active or queued`);
		if (inline) {
			const local = tasks.filter(isLocalSearch);
			const task = local.find(t => t.running) || local[0];
			const text = task?.message || (task ? (task.running ? 'Auto Search is starting…' : 'Auto Search is queued.') : summary);
			if (inline.textContent !== text) inline.textContent = text;
			inline.hidden = !text;
		}
		if (!dialog.open) return;
		const rows = [];
		let message;
		if (historyView) {
			const records = (history || []).filter(t => !metadata || t.display_title !== 'Metadata tagging' || Math.abs(t.run_at - metadata.changed) > 5)
				.map(t => ({time: t.run_at, row: () => entry(t.display_title, stamp(t.run_at), 'Recorded run')}));
			if (metadata && !metadataActive()) records.push({time: metadata.changed, row: metadataEntry});
			rows.push(...records.sort((a, b) => b.time - a.time).slice(0, recent).map(t => t.row()));
			message = historyUnavailable ? 'Could not refresh task history.' : !history ? 'Loading history…' : !rows.length ? 'No recent task history.' : '';
		} else {
			rows.push(...visible.map(t => entry(t.display_title, t.message || (t.volume_id ? `Volume #${t.volume_id}` : ''), t.running ? 'Running' : 'Queued')));
			if (metadataActive()) rows.push(metadataEntry());
			message = tasksUnavailable || metadataUnavailable ? 'Could not refresh all active tasks. Showing last known data.'
				: !rows.length && (!tasksKnown || !metadataKnown) ? 'Loading active tasks…' : !rows.length ? 'No running or queued tasks.' : '';
		}
		if (status.textContent !== message) status.textContent = message;
		// Keep keyboard focus on a stable row while progress polls update the drawer.
		if (!list.contains(document.activeElement) && rows.map(r => r.outerHTML).join('') !== list.innerHTML) list.replaceChildren(...rows);
	}
	function refreshHistory() {
		const expected = ++historyRevision;
		fetchAPI('/system/tasks/history', key).then(({result}) => {
			if (expected !== historyRevision) return;
			history = result;
			historyUnavailable = false;
		}).catch(() => { if (expected === historyRevision) historyUnavailable = true; }).finally(render);
	}
	async function refresh() {
		if (!key || document.hidden) return;
		if (pending) return;
		const expected = revision;
		clearTimeout(timer);
		pending = true;
		try {
			const [queue, run] = await Promise.allSettled([
				fetchAPI('/system/tasks', key), fetchAPI('/library-health/metadata-progress', key)
			]);
			if (expected !== revision) return;
			tasksUnavailable = queue.status !== 'fulfilled';
			metadataUnavailable = run.status !== 'fulfilled';
			if (!tasksUnavailable) { tasks = queue.value.result; tasksKnown = true; }
			if (!metadataUnavailable) { metadata = run.value.result; metadataKnown = true; }
			render();
		} finally {
			pending = false;
			const fast = dialog.open || tasks.length || metadataActive();
			timer = setTimeout(refresh, expected !== revision ? 0 : fast ? 2500 : 15000);
		}
	}
	function invalidate() { ++revision; refresh(); }
	function select(showHistory) {
		historyView = showHistory;
		activeButton.setAttribute('aria-pressed', !showHistory);
		historyButton.setAttribute('aria-pressed', showHistory);
		render();
		if (showHistory) refreshHistory();
		refresh();
	}
	trigger.onclick = () => { dialog.showModal(); select(false); };
	const isBackdrop = event => {
		if (event.target !== dialog) return false;
		const {left, right, top, bottom} = dialog.getBoundingClientRect();
		return event.clientX < left || event.clientX >= right || event.clientY < top || event.clientY >= bottom;
	};
	let backdropPressed = false;
	dialog.addEventListener('pointerdown', event => { backdropPressed = isBackdrop(event); });
	dialog.addEventListener('pointercancel', () => { backdropPressed = false; });
	dialog.addEventListener('click', event => {
		if (backdropPressed && isBackdrop(event)) dialog.close();
		backdropPressed = false;
	});
	dialog.addEventListener('close', () => { backdropPressed = false; trigger.focus(); });
	activeButton.onclick = () => select(false);
	historyButton.onclick = () => select(true);
	list.addEventListener('focusout', () => requestAnimationFrame(render));
	document.addEventListener('visibilitychange', refresh);
	window.addEventListener('metadata-run-submitted', invalidate);
	pageApiKey.then(apiKey => {
		if (!apiKey) return;
		key = apiKey;
		trigger.hidden = false;
		socket?.on('connect', invalidate);
		socket?.on('task_added', task => {
			if (isLocalSearch(task)) { clearTimeout(summaryTimer); summary = ''; }
			invalidate();
		});
		socket?.on('task_status', refresh);
		socket?.on('task_ended', task => {
			if (isLocalSearch(task)) {
				tasks = tasks.filter(t => !(t.action === task.action && t.volume_id === task.volume_id && t.issue_id === task.issue_id));
				clearTimeout(summaryTimer);
				summary = task.search_summary || '';
				summaryTimer = setTimeout(() => { summary = ''; render(); }, 12000);
				render();
			}
			if (dialog.open && historyView) refreshHistory();
			invalidate();
		});
		refresh();
	});
})();
