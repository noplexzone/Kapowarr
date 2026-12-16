const profileCards = document.querySelector('#profile-cards');
const profileDialog = document.querySelector('#profile-dialog');
const profileEditStatus = document.querySelector('#profile-edit-status');
const profileTitle = document.querySelector('#profile-title');
const cancelProfile = document.querySelector('#cancel-profile');
const downloaderLabels = {usenet: 'Usenet', ddl: 'Direct download', torrent: 'Torrent'};
const profileDownloaders = document.querySelector('#profile-downloaders');
const profileOrderStatus = document.querySelector('#profile-order-status');
const newProfile = document.querySelector('#new-profile');
const profileForm = document.querySelector('#profile-editor');
const profileFields = document.querySelector('#profile-fields');
const profileRules = document.querySelector('#profile-rules');
const profileStatus = document.querySelector('#profile-status');
const deleteProfile = document.querySelector('#delete-profile');
const addRule = document.querySelector('#add-profile-rule');
const ruleTemplate = document.querySelector('#profile-rule-template');

function addProfileRule(rule = {kind: 'phrase', text: '', points: 0}) {
	if (profileRules.children.length >= 100) return;
	const row = ruleTemplate.content.firstElementChild.cloneNode(true);
	row.dataset.kind = rule.kind;
	if (rule.kind === 'provider') {
		row.querySelector('.rule-text').setAttribute('aria-label', 'Indexer name');
		row.querySelector('.legacy-rule').hidden = false;
	}
	row.querySelector('.rule-text').value = rule.text;
	row.querySelector('.rule-points').value = rule.points;
	row.querySelector('.remove-rule').onclick = () => {
		row.remove();
		addRule.disabled = false;
	};
	profileRules.append(row);
	addRule.disabled = profileRules.children.length >= 100;
	return row;
}

function editDownloaderOrder(preference, savedOrder) {
	let ranked = Boolean(savedOrder);
	let dragged;
	const order = savedOrder?.slice() ?? (preference === 'ddl' ? ['ddl', 'usenet', 'torrent'] : Object.keys(downloaderLabels));
	const move = (from, to, arrow) => {
		if (profileFields.disabled || from === to) return;
		order.splice(to, 0, order.splice(from, 1)[0]);
		ranked = true;
		render();
		if (arrow !== undefined) {
			const buttons = profileDownloaders.children[to].querySelectorAll('button');
			(buttons[arrow].disabled ? buttons[1 - arrow] : buttons[arrow]).focus();
		}
	};
	const render = () => {
		profileDownloaders.replaceChildren(...order.map((key, i) => {
			const row = document.createElement('li');
			const name = document.createElement('span');
			name.textContent = downloaderLabels[key];
			const grip = document.createElement('span');
			grip.className = 'profile-drag-handle';
			grip.textContent = '⠿';
			grip.setAttribute('aria-hidden', 'true');
			grip.draggable = true;
			const buttons = [-1, 1].map((step, arrow) => {
				const button = document.createElement('button');
				const target = i + step;
				button.type = 'button';
				button.textContent = step < 0 ? '↑' : '↓';
				button.title = `Move ${downloaderLabels[key]} ${step < 0 ? 'up' : 'down'}`;
				button.setAttribute('aria-label', button.title);
				button.disabled = target < 0 || target >= order.length;
				button.onclick = () => move(i, target, arrow);
				return button;
			});
			grip.ondragstart = event => {
				if (profileFields.disabled) { event.preventDefault(); return; }
				dragged = i;
				event.dataTransfer.setData('text/plain', key);
				event.dataTransfer.effectAllowed = 'move';
				row.classList.add('dragging');
			};
			grip.ondragend = () => {
				dragged = undefined;
				row.classList.remove('dragging');
				profileDownloaders.querySelector('.drop-target')?.classList.remove('drop-target');
			};
			row.ondragover = event => {
				if (dragged === undefined || dragged === i) return;
				event.preventDefault();
				event.dataTransfer.dropEffect = 'move';
				row.classList.add('drop-target');
			};
			row.ondragleave = event => {
				if (!row.contains(event.relatedTarget)) row.classList.remove('drop-target');
			};
			row.ondrop = event => {
				if (dragged === undefined) return;
				event.preventDefault();
				const from = dragged;
				dragged = undefined;
				move(from, i);
			};
			row.append(name, ...buttons, grip);
			return row;
		}));
		profileOrderStatus.textContent = ranked ? order.map(key => downloaderLabels[key]).join(' → ')
			: preference === 'any' ? 'Currently ranked equally. Reorder to set a priority.' : `${downloaderLabels[preference]} first; other protocols tied.`;
	};
	render();
	return () => ({protocol: ranked && order[0] !== 'torrent' ? order[0] : ranked ? 'any' : preference,
		download_order: ranked ? order : null});
}

usingApiKey().then(async apiKey => {
	if (!apiKey) return;
	let profiles;
	let activeId;
	let saving = false;
	let returnFocus;
	let downloaderPreference;
	const openEditor = (profile, trigger) => {
		activeId = profile?.id ?? null;
		returnFocus = trigger;
		profileTitle.textContent = profile ? `Edit Profile: ${profile.name}` : 'Add Profile';
		profileEditStatus.textContent = '';
		profileForm.elements.namedItem('name').value = profile?.name ?? '';
		downloaderPreference = editDownloaderOrder(profile?.protocol ?? 'usenet', profile ? profile.download_order : Object.keys(downloaderLabels));
		profileRules.replaceChildren();
		addRule.disabled = false;
		profile?.rules.forEach(addProfileRule);
		deleteProfile.hidden = activeId === null || activeId === 1;
		profileDialog.showModal();
		profileForm.elements.namedItem('name').focus();
	};
	const renderCards = () => {
		const cards = profiles.map(profile => {
			const card = document.createElement('button');
			card.type = 'button';
			card.className = 'quality-card';
			card.dataset.profileId = profile.id;
			const name = document.createElement('strong');
			name.textContent = profile.name;
			const chips = document.createElement('span');
			chips.className = 'quality-chips';
			const first = profile.download_order?.[0] ?? profile.protocol;
			const labels = [first === 'any' ? 'Equal downloader rank' : `${downloaderLabels[first]} first`,
				`${profile.rules.length} ${profile.rules.length === 1 ? 'custom format' : 'custom formats'}`];
			if (profile.id === 1 && profile.name.toLowerCase() !== 'default') labels.unshift('Default');
			for (const label of labels) {
				const chip = document.createElement('span');
				chip.textContent = label;
				chips.append(chip);
			}
			card.append(name, chips);
			card.onclick = () => openEditor(profile, card);
			return card;
		});
		profileCards.replaceChildren(...cards, newProfile);
	};
	const busy = value => { saving = profileFields.disabled = value; };
	profileDialog.addEventListener('cancel', event => { if (saving) event.preventDefault(); });
	profileDialog.addEventListener('close', () => returnFocus?.focus({preventScroll: true}));
	cancelProfile.onclick = () => profileDialog.close();
	try {
		const response = await fetchAPI('/quality-profiles', apiKey);
		if (!response) return;
		profiles = response.result;
		renderCards();
		profileStatus.textContent = '';
		newProfile.disabled = false;
	} catch {
		profileStatus.textContent = 'Could not load profiles. Reload to try again.';
		return;
	}
	newProfile.onclick = () => openEditor(null, newProfile);
	addRule.onclick = () => addProfileRule()?.querySelector('.rule-text').focus();
	profileForm.onsubmit = async event => {
		event.preventDefault();
		const payload = {
			name: profileForm.elements.namedItem('name').value,
			...downloaderPreference(),
			rules: Array.from(profileRules.children, row => ({
				kind: row.dataset.kind,
				text: row.querySelector('.rule-text').value,
				points: row.querySelector('.rule-points').valueAsNumber
			}))
		};
		busy(true);
		try {
			const path = activeId === null ? '/quality-profiles' : `/quality-profiles/${activeId}`;
			const response = await sendAPI(activeId === null ? 'POST' : 'PUT', path, apiKey, {}, payload);
			if (!response) return;
			const {result: saved} = await response.json();
			profiles = [...profiles.filter(p => p.id !== saved.id), saved]
				.sort((a, b) => a.id === 1 ? -1 : b.id === 1 ? 1 : a.name.localeCompare(b.name));
			renderCards();
			returnFocus = profileCards.querySelector(`[data-profile-id="${saved.id}"]`);
			profileDialog.close();
			profileStatus.textContent = 'Profile saved.';
		} catch (error) {
			profileEditStatus.textContent = error.status === 400
				? 'Check that the profile name is unique and that custom formats have distinct, nonempty text.'
				: 'Could not save the profile. Your edits are still here.';
		} finally { busy(false); }
	};
	deleteProfile.onclick = async () => {
		if (!window.confirm('Delete this profile? Volumes using it will switch to the default profile.')) return;
		busy(true);
		try {
			const response = await sendAPI('DELETE', `/quality-profiles/${activeId}`, apiKey);
			if (!response) return;
			profiles = profiles.filter(p => p.id !== activeId);
			renderCards();
			returnFocus = newProfile;
			profileDialog.close();
			profileStatus.textContent = 'Profile deleted.';
		} catch {
			profileEditStatus.textContent = 'Could not delete the profile.';
		} finally { busy(false); }
	};
});
