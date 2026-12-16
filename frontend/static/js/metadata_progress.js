(() => {
	const link = document.querySelector('#metadata-progress-link');
	if (!link) return;
	const field = name => document.getElementById(`health-metadata-${name}`);
	const panel = field('run');
	const fmt = n => n.toLocaleString();
	const labels = {queued: 'Queued', running: 'Running', interrupted: 'Needs attention', cancelled: 'Cancelled'};
	let timer, inFlight = false, refreshPending = false, key;
	function show(run) {
		const active = run && ['queued', 'running'].includes(run.state);
		const issues = run && (run.skipped || run.failed || run.held);
		const state = run && (labels[run.state] || (issues ? 'Completed with exceptions' : 'Complete'));
		const percent = run ? (100 * run.processed / run.total).toFixed(1) : '';
		link.hidden = !run || !(active || run.state === 'interrupted' || issues);
		if (!link.hidden) link.textContent = `Metadata tagging · ${percent}%` + (active ? '' : ` · ${state}`);
		if (!panel) return;
		panel.hidden = !run;
		if (!run) return;
		if (field('state').textContent !== state) field('state').textContent = state;
		field('count').textContent = `${fmt(run.processed)} / ${fmt(run.total)} selected archives processed · ${percent}%`;
		field('bar').max = run.total;
		field('bar').value = run.processed;
		for (const id of ['updated', 'skipped', 'held', 'failed', 'remaining']) {
			field(id).textContent = fmt(id === 'remaining' ? run.total - run.processed : (run[id] ?? 0));
		}
		field('updated-at').textContent = `Last update: ${new Date(run.changed * 1000).toLocaleString()}`;
		const note = field('note');
		note.textContent = run.reason || '';
		note.hidden = !run.reason;
		field('errors').hidden = !run.exceptions?.length;
		field('reasons').replaceChildren(...(run.reasons || []).map(item => {
			const line = document.createElement('li');
			line.textContent = `${fmt(item.count)} · ${item.reason}`;
			return line;
		}));
		field('error-list').replaceChildren(...(run.exceptions || []).map(item => {
			const line = document.createElement('li');
			line.textContent = `${item.file}: ${item.reason}`;
			return line;
		}));
	}
	async function refresh() {
		if (!key) return;
		if (inFlight) { refreshPending = true; return; }
		clearTimeout(timer);
		inFlight = true;
		let delay = 15000;
		try {
			const response = await fetchAPI('/library-health/metadata-progress', key, panel ? {details: 1} : {});
			const run = response?.result;
			show(run);
			if (run && ['queued', 'running'].includes(run.state)) delay = 2500;
		} catch {
			if (panel && !panel.hidden) {
				field('note').hidden = false;
				field('note').textContent = 'Could not update progress. Displaying the last known result.';
			}
		} finally {
			inFlight = false;
			const followUp = refreshPending;
			refreshPending = false;
			timer = setTimeout(refresh, followUp ? 0 : delay);
		}
	}
	window.addEventListener('metadata-run-submitted', refresh);
	document.addEventListener('visibilitychange', () => { if (!document.hidden) refresh(); });
	pageApiKey.then(value => { key = value; refresh(); });
})();
