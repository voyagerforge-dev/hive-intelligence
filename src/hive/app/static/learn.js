// Without script the lesson picker keeps its Open button.
for (const select of document.querySelectorAll('select[data-autosubmit]')) {
  select.form.querySelector('[data-autosubmit-button]').hidden = true;
  select.addEventListener('change', () => select.form.requestSubmit());
}
