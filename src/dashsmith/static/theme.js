// The page's theme, set on <html> as data-theme="light|dark" before the page draws.
// A person's choice (auto, light or dark) is kept in this browser; until they make one, the project's
// default (theme in dashsmith.yml, on <html data-theme-default>) applies. auto follows the system.
(function () {
  const KEY = 'dashsmith-theme';
  const CHOICES = ['auto', 'light', 'dark'];
  const root = document.documentElement;
  const system = window.matchMedia('(prefers-color-scheme: dark)');

  // Where the browser refuses storage, the choice lasts until the page is left.
  let unsaved = null;

  function saved() {
    try { return localStorage.getItem(KEY) || unsaved; } catch (err) { return unsaved; }
  }

  function choice() {
    const value = saved();
    if (CHOICES.includes(value)) return value;
    return CHOICES.includes(root.dataset.themeDefault) ? root.dataset.themeDefault : 'auto';
  }

  function apply() {
    const picked = choice();
    const theme = picked === 'auto' ? (system.matches ? 'dark' : 'light') : picked;
    const changed = root.dataset.theme !== theme;
    root.dataset.theme = theme;
    root.dataset.themeChoice = picked;
    document.querySelectorAll('[data-theme-toggle]').forEach((button) => {
      button.title = `Theme: ${picked} (click to change)`;
      button.setAttribute('aria-label', button.title);
    });
    if (changed) window.dispatchEvent(new CustomEvent('dashsmith:theme', {detail: {theme}}));
  }

  function next() {
    const picked = CHOICES[(CHOICES.indexOf(choice()) + 1) % CHOICES.length];
    unsaved = picked;
    try { localStorage.setItem(KEY, picked); } catch (err) { /* kept in unsaved */ }
    apply();
  }

  system.addEventListener('change', apply);
  document.addEventListener('DOMContentLoaded', () => {
    document.querySelectorAll('[data-theme-toggle]').forEach((button) => button.addEventListener('click', next));
    apply();
  });
  apply();
})();
