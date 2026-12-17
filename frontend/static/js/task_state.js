// One snapshot and one visibility-aware polling loop per resource, per page.
const taskState = (() => {
	let key;
	const drawer = document.getElementById('task-activity');
	const hasMetadataPanel = Boolean(document.getElementById('health-metadata-run'));
	const activeRun = run => ['queued', 'running'].includes(run?.state);

	function resource(endpoint, params, active) {
		const listeners = new Set();
		let snapshot = {value: undefined, unavailable: false};
		let timer, immediate = false, inFlight = false, revision = 0;
		function pause() {
			clearTimeout(timer);
			immediate = false;
		}
		function schedule(delay) {
			pause();
			if (key && !document.hidden) {
				immediate = delay === 100;
				timer = setTimeout(load, delay);
			}
		}
		function refresh(invalidate = false) {
			if (invalidate) ++revision;
			if (!inFlight && !immediate) schedule(100);
		}
		async function load() {
			immediate = false;
			if (document.hidden || inFlight) return;
			inFlight = true;
			const expected = revision;
			const controller = new AbortController();
			const timeout = setTimeout(() => controller.abort(), 10000);
			let next;
			try {
				const {result} = await fetchAPI(endpoint, key, params, true, controller.signal);
				next = {value: result, unavailable: false};
			} catch {
				next = {...snapshot, unavailable: true};
			} finally {
				clearTimeout(timeout);
				inFlight = false;
				if (expected !== revision) {
					schedule(100);
				} else {
					snapshot = next;
					schedule(drawer?.open || active(snapshot.value) ? 2500 : 15000);
					for (const listener of listeners) listener(snapshot);
				}
			}
		}
		return {
			refresh,
			pause,
			subscribe(listener) { listeners.add(listener); listener(snapshot); }
		};
	}

	const tasks = resource('/system/tasks', {}, list => list?.length);
	const metadata = resource('/library-health/metadata-progress', hasMetadataPanel ? {details: 1} : {}, activeRun);
	function refresh(invalidate = false) {
		tasks.refresh(invalidate);
		metadata.refresh(invalidate);
	}
	pageApiKey.then(apiKey => {
		if (!apiKey) return;
		key = apiKey;
		socket?.on('connect', () => refresh(true));
		socket?.on('task_added', task => {
			tasks.refresh(true);
			if (task.action === 'library_maintenance') metadata.refresh(true);
		});
		socket?.on('task_ended', task => {
			tasks.refresh(true);
			if (task.action === 'library_maintenance') metadata.refresh(true);
		});
		socket?.on('task_status', () => tasks.refresh());
		refresh();
	});
	document.addEventListener('visibilitychange', () => {
		if (document.hidden) { tasks.pause(); metadata.pause(); }
		else refresh(true);
	});
	window.addEventListener('metadata-run-submitted', () => refresh(true));
	tasks.subscribe(({value, unavailable}) => {
		if (value !== undefined && !unavailable) reconcileTaskButtons(value);
	});
	return {tasks, metadata, refresh};
})();
