(() => {
  const form = document.getElementById('request-form');
  if (!form) return;
  const announce = document.getElementById('copy-status');
  const staleNote = document.querySelector('.stale-note');
  const copyButtons = [...form.querySelectorAll('[data-copy]')];

  if (navigator.clipboard) {
    copyButtons.forEach(button => {
      const label = button.textContent;
      button.hidden = false;
      button.addEventListener('click', async () => {
        try {
          await navigator.clipboard.writeText(document.getElementById(button.dataset.copy).textContent);
          button.textContent = 'Copied';
          announce.textContent = `${label}: done`;
        } catch (_) {
          button.textContent = 'Select the text to copy';
        }
        setTimeout(() => { button.textContent = label; }, 2000);
      });
    });
  }

  // The text on the page belongs to the values it was built from.
  const markStale = () => {
    staleNote.hidden = false;
    copyButtons.forEach(button => { button.disabled = true; });
  };
  const rebuild = () => form.requestSubmit(document.getElementById('build'));
  form.addEventListener('input', markStale);
  form.querySelectorAll('[data-build]').forEach(control => control.addEventListener('change', rebuild));

  // Next free numbers and settings are remembered per project and environment. No token or value
  // field is ever stored.
  const key = `hive-requests:${form.dataset.storage}`;
  const kept = [...form.querySelectorAll('[data-keep]')].filter(element => element.matches('input'));
  try {
    const stored = JSON.parse(localStorage.getItem(key) || '{}');
    if (form.dataset.restore === 'yes') {
      let restored = false;
      kept.forEach(input => {
        if (!input.value && stored[input.name]) {
          input.value = stored[input.name];
          restored = true;
        }
      });
      if (restored) {
        form.querySelectorAll('[data-with-restore]').forEach(input => { input.disabled = false; });
        rebuild();
      }
    } else if (form.dataset.keep === 'yes') {
      kept.forEach(input => { stored[input.name] = input.value; });
      localStorage.setItem(key, JSON.stringify(stored));
    }
  } catch (_) { /* The page works without storage. */ }
})();
