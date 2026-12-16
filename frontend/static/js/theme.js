const themeNames = new Set(['light', 'dark', 'spider-man', 'invincible', 'hulk']);

function applyTheme(theme) {
	const root = document.documentElement;
	const selected = themeNames.has(theme) ? theme : 'light';
	root.dataset.theme = selected;
	root.classList.toggle('dark-mode', selected !== 'light');
	document.cookie = `theme=${selected}; max-age=31536000; path=/; SameSite=Lax`;
	const meta = document.querySelector('meta[name="theme-color"]');
	if (meta) meta.content = getComputedStyle(root).getPropertyValue('--header-background-color').trim();
}

// Keep browser preferences from before themes were also rendered server-side.
let storedTheme;
try {
	storedTheme = JSON.parse(localStorage.getItem('kapowarr'))?.theme;
} catch { /* Fall back to the server-rendered theme. */ }
applyTheme(storedTheme ?? document.documentElement.dataset.theme);