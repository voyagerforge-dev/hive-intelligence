(() => {
  const preference = matchMedia('(prefers-color-scheme: dark)');
  const root = document.documentElement;
  const key = 'hive-theme';
  try {
    const saved = localStorage.getItem(key);
    if (saved === 'dark' || saved === 'light') root.dataset.theme = saved;
  } catch (_) { /* The current page can still change theme without storage. */ }
  const isDark = () => root.dataset.theme ? root.dataset.theme === 'dark' : preference.matches;
  document.addEventListener('DOMContentLoaded', () => {
    const control = document.querySelector('[data-theme-toggle]');
    if (!control) return;
    const label = control.querySelector('span');
    const icons = control.querySelectorAll('[data-theme-icon]');
    const update = () => {
      const action = isDark() ? 'light' : 'dark';
      label.textContent = action === 'light' ? 'Light mode' : 'Dark mode';
      icons.forEach(icon => icon.toggleAttribute('hidden', icon.dataset.themeIcon !== action));
    };
    control.addEventListener('click', () => {
      root.dataset.theme = isDark() ? 'light' : 'dark';
      try { localStorage.setItem(key, root.dataset.theme); } catch (_) { /* Storage is optional. */ }
      update();
    });
    preference.addEventListener('change', update);
    update();
    control.hidden = false;
  });
})();
