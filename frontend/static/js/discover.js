const discoverGrid = document.querySelector('#discover-results');
const discoverView = document.querySelector('#discover-view');
const discoverPublisher = document.querySelector('#discover-publisher');
const discoverHideLibrary = document.querySelector('#discover-hide-library');
const discoverStatus = document.querySelector('#discover-feed-status');
const discoverCount = document.querySelector('#discover-count');
const discoverRetry = document.querySelector('#discover-retry');
const discoverMore = document.querySelector('#discover-more');
const discoverOlder = document.querySelector('#discover-older');
const discoverRemainder = document.querySelector('#discover-remainder');
const discoverArchiveStatus = document.querySelector('#discover-archive-status');
const discoverDate = new Intl.DateTimeFormat(undefined, {dateStyle: 'medium', timeZone: 'UTC'});
const displayDate = day => discoverDate.format(new Date(`${day}T00:00:00Z`));
let discoverCards = [];
let batches = 1;
let openDiscoverVolume;
const discoverCovers = new Map();

function discoverCover(seriesId, url, priority) {
	if (typeof url !== 'string' || !url.startsWith('https://')) return null;
	const key = `${seriesId}:${url}`;
	let entry = discoverCovers.get(key);
	if (!entry) {
		const image = new Image();
		image.alt = '';
		image.decoding = 'async';
		image.referrerPolicy = 'no-referrer';
		image.className = 'discover-poster';
		image.hidden = true;
		let timer;
		const update = label => {
			clearTimeout(timer);
			entry.label = label;
			if (image.parentElement) image.previousElementSibling.textContent = label;
			image.hidden = Boolean(label);
		};
		entry = {image, label: 'Loading cover…', start() {
			if (image.hasAttribute('src')) return;
			image.fetchPriority = entry.priority ? 'high' : 'low';
			image.addEventListener('load', () => update(''), {once: true});
			image.addEventListener('error', () => update('Cover unavailable'), {once: true});
			timer = setTimeout(() => update('Cover unavailable'), 6000);
			image.src = url;
		}};
		discoverCovers.set(key, entry);
	}
	entry.priority = priority;
	if (priority) entry.start();
	return entry;
}

const coverObserver = new IntersectionObserver(entries => {
	for (const {target, isIntersecting} of entries) if (isIntersecting) {
		coverObserver.unobserve(target);
		target.coverEntry.start();
	}
}, {rootMargin: '160px'});

function discoverCard(series, compact = false, priority = false) {
	const card = document.createElement('article');
	card.className = 'list-entry discover-card';
	card.dataset.seriesId = series.comicvine_id;
	const cover = document.createElement('div');
	cover.className = 'list-img discover-cover';
	if (!compact) {
		const placeholder = document.createElement('span');
		const entry = discoverCover(series.comicvine_id, series.issues[0].cover, priority);
		placeholder.textContent = entry?.label ?? 'No cover';
		cover.append(placeholder);
		if (entry) {
			cover.append(entry.image);
			cover.coverEntry = entry;
			coverObserver.observe(cover);
		}
	}
	const title = document.createElement('h2');
	title.className = 'list-title';
	title.title = title.textContent = series.title;
	const details = document.createElement('p');
	details.title = details.textContent = [series.publisher || 'Unknown publisher', series.year].filter(Boolean).join(' · ');
	const issues = document.createElement('details');
	const summary = document.createElement('summary');
	summary.textContent = series.issues.length === 1 ? '1 recent issue' : `${series.issues.length} recent issues`;
	const list = document.createElement('ul');
	for (const issue of series.issues) {
		const item = document.createElement('li');
		const label = [issue.number ? `#${issue.number}` : 'Issue', issue.title].filter(Boolean).join(' ');
		const date = document.createElement('time');
		date.dateTime = issue.date;
		date.textContent = displayDate(issue.date);
		item.append(`${label} · `, date);
		list.append(item);
	}
	issues.append(summary, list);
	const action = document.createElement(series.library_id ? 'a' : 'button');
	action.className = 'discover-action';
	if (series.library_id) action.href = `${url_base}/volumes/${series.library_id}`;
	else {
		action.type = 'button';
		action.onclick = () => openDiscoverVolume(series, action);
	}
	action.textContent = series.library_id ? 'In Library →' : 'Add Series';
	action.setAttribute('aria-label', series.library_id ? `View ${series.title} in library` : `Add series: ${series.title}`);
	if (!compact) card.append(cover);
	card.append(title, details, issues, action);
	return card;
}

function renderDiscover(reset = false) {
	if (reset) batches = 1;
	const publisher = discoverPublisher.value;
	const newSeries = discoverView.value === 'new';
	const matches = discoverCards
		.filter(series => (!publisher || series.publisher === publisher) && (!discoverHideLibrary.checked || !series.library_id))
		.map(series => newSeries ? {...series, issues: series.issues.filter(issue => issue.first_issue)} : series)
		.filter(series => series.issues.length)
		.sort((a, b) => b.issues[0].date.localeCompare(a.issues[0].date) || a.title.localeCompare(b.title));
	const columns = Number(getComputedStyle(discoverGrid).getPropertyValue('--discover-columns')) || 2;
	const limit = batches * columns * 2;
	const count = Math.min(matches.length, limit);
	const full = count < columns ? count : count - count % columns;
	const focusId = document.activeElement?.closest('.discover-card')?.dataset.seriesId;
	const expanded = new Set([...document.querySelectorAll('.discover-card details[open]')]
		.map(details => details.closest('.discover-card').dataset.seriesId));
	for (const cover of document.querySelectorAll('.discover-cover')) coverObserver.unobserve(cover);
	const cards = matches.slice(0, count).map((series, i) => discoverCard(series, i >= full, i < columns));
	for (const card of cards) {
		if (expanded.has(card.dataset.seriesId)) card.querySelector('details').open = true;
	}
	discoverGrid.replaceChildren(...cards.slice(0, full));
	discoverRemainder.replaceChildren(...cards.slice(full));
	discoverRemainder.hidden = full === count;
	discoverMore.hidden = count >= matches.length;
	discoverCount.textContent = matches.length ? `Showing ${count} of ${matches.length} series.`
		: 'No series match this view.';

	if (focusId) cards.find(card => card.dataset.seriesId === focusId)?.querySelector('.discover-action').focus({preventScroll: true});
}

usingApiKey().then(apiKey => {
	if (!apiKey) return;
	let recent, queuedFeed, rebuildOnClose, poll, olderRequest = false, columns;
	const archives = [];
	const added = new Map();
	const dialog = document.querySelector('#add-window');
	openDiscoverVolume = (series, trigger) => openAddVolume(series, apiKey, id => {
		added.set(series.comicvine_id, id);
		const previous = trigger.closest('.discover-card');
		for (const card of discoverCards) {
			if (card.comicvine_id === series.comicvine_id) card.library_id = id;
		}
		if (discoverHideLibrary.checked) {
			const next = previous.nextElementSibling ?? previous.previousElementSibling;
			renderDiscover();
			const nextId = next?.dataset.seriesId;
			const target = nextId && document.querySelector(`[data-series-id="${nextId}"] .discover-action`);
			(target || discoverHideLibrary).focus({preventScroll: true});
		} else {
			const updated = discoverCard({...series, library_id: id}, previous.parentElement === discoverRemainder);
			updated.querySelector('details').open = previous.querySelector('details').open;
			const oldCover = previous.querySelector('.discover-cover');
			if (oldCover) coverObserver.unobserve(oldCover);
			previous.replaceWith(updated);
			updated.querySelector('.discover-action').focus({preventScroll: true});
		}
	}, trigger);

	function rebuild() {
		if (dialog.open) { rebuildOnClose = true; return; }
		rebuildOnClose = false;
		const feeds = [recent, ...archives];
		const combined = new Map();
		for (const feed of feeds) for (const card of feed.series) {
			const existing = combined.get(card.comicvine_id);
			if (existing) {
				const ids = new Set(existing.issues.map(issue => issue.comicvine_id));
				existing.issues.push(...card.issues.filter(issue => !ids.has(issue.comicvine_id)));
				existing.publisher ||= card.publisher;
			} else combined.set(card.comicvine_id, {...card, issues: [...card.issues],
				library_id: added.get(card.comicvine_id) ?? card.library_id});
		}
		discoverCards = [...combined.values()];
		for (const card of discoverCards) card.issues.sort((a, b) => b.date.localeCompare(a.date));
		const publishers = [...new Set(discoverCards.map(card => card.publisher).filter(Boolean))]
			.sort((a, b) => a.localeCompare(b));
		const current = discoverPublisher.value;
		discoverPublisher.replaceChildren(new Option('All publishers', ''), ...publishers.map(name => new Option(name, name)));
		if (current && !publishers.includes(current)) discoverPublisher.add(new Option(current, current));
		discoverPublisher.value = current;
		const last = feeds.at(-1);
		discoverOlder.hidden = !last.older_before;
		discoverStatus.textContent = `${displayDate(last.start)} – ${displayDate(recent.end)}.`
			+ (recent.refreshing ? ' Refreshing recent releases…' : recent.stale
				? ' Showing cached releases.' + retryMessage(recent.retry_at) : '')
			+ (feeds.some(feed => feed.partial) ? ' Some results are not shown.' : '');
		discoverRetry.hidden = !recent.stale || recent.refreshing;
		renderDiscover();
	}
	const retryMessage = at => at ? ` Try again after ${new Date(at).toLocaleTimeString([], {hour: 'numeric', minute: '2-digit'})}.` : '';
	async function retryTime(error) {
		try { return (await error.json()).result?.retry_at; } catch { return null; }
	}
	function showFeed(feed) {
		if (dialog.open) { queuedFeed = feed; return; }
		if (archives.length && recent.start !== feed.start) return;
		recent = feed;
		rebuild();
	}

	async function loadDiscover(remaining = 12) {
		clearTimeout(poll);
		if (!recent) discoverGrid.setAttribute('aria-busy', 'true');
		discoverRetry.hidden = true;
		if (!recent) discoverStatus.textContent = 'Loading releases…';
		try {
			const response = await fetchAPI('/discover', apiKey);
			if (!response) return;
			const feed = response.result;
			showFeed(feed);
			if (feed.refreshing && remaining > 0) poll = setTimeout(() => loadDiscover(remaining - 1), 2500);
		} catch (error) {
			discoverRetry.hidden = false;
			discoverStatus.textContent = (recent ? 'Refresh unavailable. Showing cached releases.'
				: 'The Comic Vine release feed is unavailable.') + retryMessage(await retryTime(error));
		} finally {
			discoverGrid.setAttribute('aria-busy', 'false');
		}
	}
	dialog.addEventListener('close', () => {
		if (queuedFeed) {
			const feed = queuedFeed;
			queuedFeed = undefined;
			showFeed(feed);
		}
		if (rebuildOnClose) rebuild();
	});
	for (const control of [discoverView, discoverPublisher, discoverHideLibrary]) {
		control.addEventListener('change', () => { if (recent) renderDiscover(true); });
	}
	new ResizeObserver(() => {
		const next = getComputedStyle(discoverGrid).getPropertyValue('--discover-columns');
		if (recent && columns !== next) {
			if (dialog.open) rebuildOnClose = true;
			else renderDiscover();
		}
		columns = next;
	}).observe(document.documentElement);
	discoverMore.onclick = () => {
		const shown = discoverGrid.childElementCount + discoverRemainder.childElementCount;
		batches++;
		renderDiscover();
		[...discoverGrid.children, ...discoverRemainder.children][shown]?.querySelector('.discover-action').focus();
	};
	discoverOlder.onclick = async () => {
		const before = (archives.at(-1) || recent)?.older_before;
		if (!before || olderRequest) return;
		olderRequest = discoverOlder.disabled = true;
		discoverArchiveStatus.textContent = 'Loading older releases…';
		try {
			const response = await fetchAPI('/discover', apiKey, {before});
			if (!response) return;
			archives.push(response.result);
			if (discoverMore.hidden && discoverGrid.childElementCount >= batches * Number(columns) * 2) batches++;
			rebuild();
			discoverArchiveStatus.textContent = discoverOlder.hidden ? 'Reached the end of Discover history.'
				: 'Older releases loaded. Your filters are still applied.';
		} catch (error) {
			discoverArchiveStatus.textContent = 'Older releases are temporarily unavailable.' + retryMessage(await retryTime(error));
		} finally {
			olderRequest = discoverOlder.disabled = false;
		}
	};
	discoverRetry.onclick = () => loadDiscover();
	loadDiscover();
});
