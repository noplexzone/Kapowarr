(() => {
	const field = name => document.getElementById(`health-metadata-${name}`);
	const panel = field('run');
	if (!panel) return;
	const fmt = n => n.toLocaleString();
	const labels = {queued: 'Queued', running: 'Running', interrupted: 'Needs attention', cancelled: 'Cancelled'};
	function show(run) {
		const issues = run && (run.skipped || run.failed || run.held);
		const state = run && (labels[run.state] || (issues ? 'Completed with exceptions' : 'Complete'));
		const percent = run ? (run.total ? 100 * run.processed / run.total : 0).toFixed(1) : '';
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
	taskState.metadata.subscribe(({value, unavailable}) => {
		if (unavailable) {
			if (!panel.hidden) {
				field('note').hidden = false;
				field('note').textContent = 'Could not update progress. Displaying the last known result.';
			}
			return;
		}
		if (value !== undefined) show(value);
	});
})();
