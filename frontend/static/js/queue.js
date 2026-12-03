const QEls = {
	queue: document.querySelector('#queue'),
	queue_entry: document.querySelector('.pre-build-els .queue-entry'),
    tool_bar: {
        remove_all: document.querySelector('#removeall-button')
    }
};

//
// Filling data
//
function addQueueEntry(api_key, obj) {
	if (QEls.queue.querySelector(`tr[data-id="${obj.id}"]`)) return;
	const entry = QEls.queue_entry.cloneNode(true);
	entry.dataset.id = obj.id;
	entry.dataset.type = obj.type;
	QEls.queue.appendChild(entry);

	const title = entry.querySelector('td:nth-child(2) a');
	title.innerText = obj.title;
	title.href = `${url_base}/volumes/${obj.volume_id}`;

	const source = entry.querySelector('td:nth-child(3) a')
    source.innerText =
		obj.source_name.charAt(0).toUpperCase() + obj.source_name.slice(1);
    if (obj.web_link) source.href = obj.web_link;
    else source.removeAttribute('href');
    source.title = `Page Title:\n${obj.web_title}`;
    if (obj.web_sub_title !== null)
        source.title += `\n\nSub Section:\n${obj.web_sub_title}`;

	const index = [...QEls.queue.children].indexOf(entry);
	entry.querySelector('.move-up-dl').onclick = e => moveEntry(
		obj.id, index - 1, api_key
	);
	entry.querySelector('.move-down-dl').onclick = e => moveEntry(
		obj.id, index + 1, api_key
	);
	entry.querySelector('.remove-dl').onclick = e => deleteEntry(
        obj.id, api_key
    );
	entry.querySelector('.blocklist-dl').onclick = e => deleteEntry(
        obj.id,
        api_key,
        true
    );

	if (obj.type === 'sabnzbd') {
		entry.querySelectorAll('.move-up-dl, .move-down-dl').forEach(button => button.remove());
		const block = entry.querySelector('.blocklist-dl');
		block.title = 'Remove & Block Release (keeps the SABnzbd job and files)';
		block.setAttribute('aria-label', block.title);
		block.onclick = async () => {
			block.disabled = true;
			try {
				const response = await deleteEntry(obj.id, api_key, true);
				if (response?.ok) removeQueueEntry(obj.id);
			} catch {
				entry.querySelector('.import-message').textContent = 'Release block not confirmed. Refresh Activity before retrying.';
			} finally {
				block.disabled = false;
			}
		};
		const remove = entry.querySelector('.remove-dl');
		remove.title = 'Stop tracking (keeps the SABnzbd job and files)';
		remove.setAttribute('aria-label', remove.title);
		const button = entry.querySelector('.import-dl');
		button.onclick = () => importCompleted(obj.id, api_key, entry);
	}
	updateQueueEntry(obj);
};

function updateQueueEntry(obj) {
	const tr = document.querySelector(`#queue > tr[data-id="${obj.id}"]`);
	if (!tr) return;
	tr.dataset.status = obj.status;
	const missing = obj.status === 'not found in sabnzbd';
	tr.querySelector('.queue-status').innerText = missing ? 'Not Found in SABnzbd'
		: obj.status === 'needs import' ? 'Needs Import' : obj.status.charAt(0).toUpperCase() + obj.status.slice(1);
	tr.querySelector('.import-dl').hidden = tr.dataset.type !== 'sabnzbd' || obj.status !== 'needs import';
	tr.querySelector('.mapping-help').hidden = tr.dataset.type !== 'sabnzbd'
		|| obj.status !== 'needs import' || !obj.mapping_blocked;
	if (tr.dataset.type === 'sabnzbd') {
		tr.querySelector('.blocklist-dl').hidden = obj.status !== 'failed' || !obj.failure_message;
	}
	if (!tr.querySelector('.import-dl').disabled) {
		let message = obj.warning_message || obj.failure_message || '';
		if (obj.status === 'needs import') {
			message = obj.import_message || 'Click Retry Import to check this job again.';
		} else if (missing) {
			message = 'This job is not in the SABnzbd queue or history. Kapowarr will keep checking.';
		} else if (tr.dataset.type === 'sabnzbd' && obj.status === 'status unavailable') {
			message = 'Could not check SABnzbd. Kapowarr will keep trying.';
		}
		tr.querySelector('.import-message').textContent = message;
	}
	tr.querySelector('td:nth-child(4)').innerText =
		obj.size < 0 ? '—' : convertSize(obj.size, 1);
	tr.querySelector('td:nth-child(5)').innerText =
		minDecimalPoints(Math.round(obj.speed / 100000) / 10, 2) + 'MB/s';
	tr.querySelector('td:nth-child(6)').innerText =
		obj.size === -1 && tr.dataset.type !== 'sabnzbd'
			? convertSize(obj.progress, 1)
			: minDecimalPoints(Math.round(obj.progress * 10) / 10, 2) + '%';
};

function removeQueueEntry(id) {
	document.querySelector(`#queue > tr[data-id="${id}"]`)?.remove();
};

function fillQueue(api_key) {
	fetchAPI('/activity/queue', api_key)
	.then(json => {
		QEls.queue.innerHTML = '';
		json.result.forEach(obj => addQueueEntry(api_key, obj));
	})
};

//
// Actions
//
async function importCompleted(id, apiKey, entry) {
	const button = entry.querySelector('.import-dl');
	const message = entry.querySelector('.import-message');
	button.disabled = true;
	message.textContent = 'Importing comic…';
	try {
		const response = await sendAPI('POST', `/activity/queue/${id}/import`, apiKey);
		if (response?.ok) removeQueueEntry(id);
	} catch (error) {
		const data = await error.json?.().catch(() => null);
		message.textContent = data?.result?.message || 'Import not confirmed. Check Activity and the library before retrying.';
		if (data?.error === 'CompletedImportBlocked') {
			entry.querySelector('.mapping-help').hidden = !data.result?.mapping_blocked;
		}
	} finally {
		button.disabled = false;
	}
}

function deleteAll(api_key) {
   sendAPI('DELETE', '/activity/queue', api_key);
};

function moveEntry(id, index, api_key) {
	sendAPI('PUT', `/activity/queue/${id}`, api_key, {
		index: index
	}, {})
	.then(response => {
		if (!response.ok)
			return;

		fillQueue(api_key);
	});
}

function deleteEntry(id, api_key, blocklist=false) {
	return sendAPI('DELETE', `/activity/queue/${id}`, api_key, {}, {
        blocklist: blocklist
    });
};

// code run on load

usingApiKey()
.then(api_key => {
	fillQueue(api_key);
	socket?.on('queue_added', data => addQueueEntry(api_key, data));
	socket?.on('queue_status', updateQueueEntry);
	socket?.on('queue_ended', data => removeQueueEntry(data.id));
    QEls.tool_bar.remove_all.onclick = e => deleteAll(api_key);
});
