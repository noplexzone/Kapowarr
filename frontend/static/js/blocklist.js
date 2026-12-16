const BlockEls = {
	table: document.querySelector('#blocklist'),
	page_turner: {
		container: document.querySelector('.page-turner'),
		previous: document.querySelector('#previous-page'),
		next: document.querySelector('#next-page'),
		number: document.querySelector('#page-number')
	},
	buttons: {
		refresh: document.querySelector('#refresh-button'),
		clear: document.querySelector('#clear-button')
	},
	entry: document.querySelector('.pre-build-els .list-entry')
};

const reasonMap = {
	link_broken: "Link broken",
	no_working_links: "No supported or working links",
	added_by_user: "Added by user",
	corrupt_archive: "Corrupt comic archive",
	download_failed: "Download failed in SABnzbd"
}

var offset = 0;
let search = '', listRequest = 0;
const blocklistStatus = document.querySelector('#blocklist-status');

function fillList(api_key, endReached = false) {
	const request = ++listRequest;
	const page = offset;
	blocklistStatus.textContent = 'Loading blocklist…';
	return fetchAPI('/blocklist', api_key, {offset: page, search: encodeURIComponent(search)})
	.then(json => {
		if (!json || request !== listRequest) return;
		if (!json.result.length && page > 0) {
			offset--;
			return fillList(api_key, true);
		}
		BlockEls.page_turner.number.textContent = `Page ${page + 1}`;
		BlockEls.page_turner.previous.disabled = page === 0;
		BlockEls.page_turner.next.disabled = endReached || json.result.length < 50;
		blocklistStatus.textContent = json.result.length ? `${json.result.length} entries on this page.`
			: search ? 'No blocklisted items match your search.' : 'The blocklist is empty.';
		BlockEls.table.innerHTML = '';
		json.result.forEach(obj => {
			const entry = BlockEls.entry.cloneNode(true);

			const link = entry.querySelector('a');
            if (obj.download_service === 'Usenet' && obj.download_link?.startsWith('newznab:')) {
                link.innerText = `${obj.web_title || 'Usenet release'} — Usenet`;
                link.removeAttribute('href');
            } else if (obj.download_link === null) {
                // GC page blocked
                link.innerText = obj.web_title || obj.web_link;
                link.href = obj.web_link;

            } else {
                // Download link blocked
                if (obj.web_title !== null) {
                    link.innerText = `${obj.web_title} - ${obj.web_sub_title}`;
                    if (obj.download_service !== null)
                        link.innerText += ` - ${obj.download_service}`;
                } else
                    link.innerText = obj.download_link;

                link.href = obj.download_link;
            };

            entry.querySelector('.reason-column').innerText = reasonMap[obj.reason];

			var d = new Date(obj.added_at * 1000);
			var formatted_date =
				d.toLocaleString('en-CA').slice(0,10)
				+ ' '
				+ d.toTimeString().slice(0,5);
			entry.querySelector('.date-column').innerText = formatted_date;

			const unblock = entry.querySelector('button');
			unblock.setAttribute('aria-label', `Unblock ${link.innerText}`);
			unblock.onclick = () => deleteEntry(obj.id, api_key);

			BlockEls.table.appendChild(entry);
		});
	}).catch(() => {
		if (request === listRequest) blocklistStatus.textContent = 'Could not load the blocklist. Try Refresh.';
	});
};

function deleteEntry(id, api_key) {
	sendAPI('DELETE', `/blocklist/${id}`, api_key)
	.then(response => { if (response) return fillList(api_key); })
	.catch(() => { blocklistStatus.textContent = 'Could not unblock that entry. Try again.'; });
};

function clearList(api_key) {
	if (!confirm('Clear every blocklisted entry, including items outside this search?')) return;
	sendAPI('DELETE', '/blocklist', api_key).then(response => {
		if (!response) return;
		offset = 0;
		return fillList(api_key);
	}).catch(() => { blocklistStatus.textContent = 'Could not clear the blocklist. Try again.'; });
};

function reduceOffset(api_key) {
	if (offset === 0) return;
	offset--;
	BlockEls.page_turner.number.innerText = `Page ${offset + 1}`;
	fillList(api_key);
};

function increaseOffset(api_key) {
	if (BlockEls.table.innerHTML === '') return;
	offset++;
	BlockEls.page_turner.number.innerText = `Page ${offset + 1}`;
	fillList(api_key);
};

// code run on load
usingApiKey()
.then(api_key => {
	fillList(api_key);
	document.querySelector('#blocklist-search').onsubmit = event => {
		event.preventDefault();
		search = document.querySelector('#blocklist-query').value.trim();
		offset = 0;
		fillList(api_key);
	};
	BlockEls.buttons.clear.onclick = e => clearList(api_key);
	BlockEls.buttons.refresh.onclick = e => fillList(api_key);
	BlockEls.page_turner.previous.onclick = e => reduceOffset(api_key);
	BlockEls.page_turner.next.onclick = e => increaseOffset(api_key);
});
