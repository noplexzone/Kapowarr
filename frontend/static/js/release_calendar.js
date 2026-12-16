const calendar = document.querySelector('#calendar-days');
const calendarView = document.querySelector('#calendar-view');
const calendarMonitored = document.querySelector('#calendar-monitored');
const calendarPeriod = document.querySelector('#calendar-period');
const calendarSource = document.querySelector('#calendar-date-source');
const calendarStatus = document.querySelector('#calendar-status');
const calendarFilters = [...document.querySelectorAll('.calendar-summary button')];
const calendarDate = (y, m, d) => new Date(Date.UTC(y, m, d));
const calendarShift = (d, days) => calendarDate(d.getUTCFullYear(), d.getUTCMonth(), d.getUTCDate() + days);
const calendarKey = d => d.toISOString().slice(0, 10);
const calendarWeek = d => calendarShift(d, -((d.getUTCDay() + 6) % 7));
const dayFormat = new Intl.DateTimeFormat(undefined, {weekday: 'short', month: 'short', day: 'numeric', timeZone: 'UTC'});
const monthFormat = new Intl.DateTimeFormat(undefined, {month: 'long', year: 'numeric', timeZone: 'UTC'});
const rangeFormat = new Intl.DateTimeFormat(undefined, {month: 'short', day: 'numeric', year: 'numeric', timeZone: 'UTC'});

function calendarToday() {
	const now = new Date();
	return calendarDate(now.getFullYear(), now.getMonth(), now.getDate());
}

function calendarRelease(issue, today) {
	const item = document.createElement('li');
	const status = issue.downloaded ? 'downloaded' : !issue.monitored ? 'unmonitored'
		: issue.date > today ? 'upcoming' : 'missing';
	item.className = 'calendar-release';
	item.dataset.status = status;
	const link = document.createElement('a');
	link.href = `${url_base}/volumes/${issue.volume_id}`;
	link.textContent = `${issue.volume_title} #${issue.issue_number}`;
	const details = document.createElement('small');
	details.textContent = [issue.title, status[0].toUpperCase() + status.slice(1)].filter(Boolean).join(' · ');
	item.append(link, details);
	if (status === 'missing') {
		const search = document.createElement('a');
		search.href = `${link.href}/manual-search/${issue.id}`;
		search.textContent = 'Search';
		search.setAttribute('aria-label', `Manual search for ${link.textContent}`);
		item.append(search);
	}
	return item;
}

usingApiKey().then(apiKey => {
	if (!apiKey) return;
	let cursor = calendarToday();
	let generation = 0;
	let selectedStatus = 'all';
	function applyStatusFilter() {
		const counts = {all: 0, upcoming: 0, missing: 0, downloaded: 0, unmonitored: 0};
		for (const day of calendar.children) {
			let visible = 0;
			for (const item of day.querySelectorAll('.calendar-release')) {
				counts.all++;
				counts[item.dataset.status]++;
				item.hidden = selectedStatus !== 'all' && item.dataset.status !== selectedStatus;
				if (!item.hidden) visible++;
			}
			day.classList.toggle('calendar-empty', !visible);
			day.hidden = calendarView.value === 'agenda' && !visible;
			const list = day.querySelector('ul');
			if (list && calendarView.value !== 'agenda') list.tabIndex = visible ? 0 : -1;
		}
		for (const button of calendarFilters) {
			const status = button.dataset.filter;
			button.disabled = false;
			button.setAttribute('aria-pressed', String(status === selectedStatus));
			button.querySelector('span').textContent = counts[status].toLocaleString();
		}
		calendarStatus.textContent = !counts.all ? 'No dated releases in this view.'
			: !counts[selectedStatus] ? 'No releases match this status in the displayed dates.' : '';
	}
	for (const button of calendarFilters) {
		button.onclick = () => { selectedStatus = button.dataset.filter; applyStatusFilter(); };
	}
	async function loadCalendar() {
		const requestId = ++generation;
		const mode = calendarView.value;
		const month = calendarDate(cursor.getUTCFullYear(), cursor.getUTCMonth(), 1);
		const nextMonth = calendarDate(cursor.getUTCFullYear(), cursor.getUTCMonth() + 1, 1);
		const start = mode === 'agenda' ? month : calendarWeek(mode === 'week' ? cursor : month);
		const end = mode === 'agenda' ? nextMonth : mode === 'week' ? calendarShift(start, 7)
			: calendarShift(calendarWeek(calendarShift(nextMonth, -1)), 7);
		calendarPeriod.textContent = mode === 'week'
			? rangeFormat.formatRange(start, calendarShift(end, -1))
			: monthFormat.format(month);
		calendar.classList.toggle('calendar-grid', mode !== 'agenda');
		calendar.replaceChildren();
		for (const button of calendarFilters) {
			button.disabled = true;
			button.querySelector('span').textContent = '';
		}
		calendarStatus.textContent = 'Loading calendar…';
		calendar.setAttribute('aria-busy', 'true');
		try {
			const response = await fetchAPI('/calendar', apiKey, {
				start: calendarKey(start), end: calendarKey(end), monitored: calendarMonitored.checked
			});
			if (!response || requestId !== generation) return;
			const {issues, date_type: dateType} = response.result;
			calendarSource.textContent = `Library ${dateType === 'store_date' ? 'store dates' : 'cover dates'} · Undated issues hidden`;
			const groups = new Map();
			for (const issue of issues) {
				if (!groups.has(issue.date)) groups.set(issue.date, []);
				groups.get(issue.date).push(issue);
			}
			const today = calendarKey(calendarToday());
			const days = document.createDocumentFragment();
			for (let day = start; day < end; day = calendarShift(day, 1)) {
				const key = calendarKey(day);
				const entries = groups.get(key) ?? [];
				if (mode === 'agenda' && !entries.length) continue;
				const section = document.createElement('section');
				section.className = 'calendar-day';
				if (key === today) section.setAttribute('aria-current', 'date');
				if (!entries.length) section.classList.add('calendar-empty');
				if (mode === 'month' && day.getUTCMonth() !== month.getUTCMonth()) section.classList.add('calendar-outside');
				const heading = document.createElement('h3');
				const date = document.createElement('time');
				date.dateTime = key;
				date.textContent = dayFormat.format(day);
				heading.append(date);
				section.append(heading);
				if (entries.length) {
					const list = document.createElement('ul');
					list.append(...entries.map(issue => calendarRelease(issue, today)));
					section.append(list);
				}
				days.append(section);
			}
			calendar.replaceChildren(days);
			if (mode !== 'agenda') {
				for (const list of calendar.querySelectorAll('.calendar-day ul')) {

					list.setAttribute('aria-label', `Releases on ${list.previousElementSibling.textContent}`);
				}
			}
			applyStatusFilter();
		} catch {
			if (requestId === generation) calendarStatus.textContent = 'Could not load releases. Reload to try again.';
		} finally {
			if (requestId === generation) calendar.setAttribute('aria-busy', 'false');
		}
	}
	const move = increment => {
		cursor = calendarView.value === 'week' ? calendarShift(cursor, increment * 7)
			: calendarDate(cursor.getUTCFullYear(), cursor.getUTCMonth() + increment, 1);
		loadCalendar();
	};
	document.querySelector('#calendar-prev').onclick = () => move(-1);
	document.querySelector('#calendar-next').onclick = () => move(1);
	document.querySelector('#calendar-today').onclick = () => { cursor = calendarToday(); loadCalendar(); };
	calendarView.onchange = calendarMonitored.onchange = loadCalendar;
	loadCalendar();
});