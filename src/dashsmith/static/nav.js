// Sidebar with every dashboard, toggled from the app bar at any time, and the Ctrl/Cmd+K search.
(function () {
  const body = document.body;

  // ── Sidebar ─────────────────────────────────────────────────────────
  // On wide screens it sits beside the page and stays as left; on narrow ones it opens over it.
  const KEY = 'dashboards.nav-open';
  const wide = window.matchMedia('(min-width: 1100px)');
  const remembered = () => { try { return localStorage.getItem(KEY) === '1'; } catch (e) { return false; } };
  const remember = (open) => { try { localStorage.setItem(KEY, open ? '1' : '0'); } catch (e) { /* private window */ } };

  function setNav(open, save = true) {
    body.classList.toggle('nav-open', open);
    document.querySelectorAll('.nav-toggle').forEach((b) => b.setAttribute('aria-expanded', String(open)));
    if (save && wide.matches) remember(open);
  }
  document.querySelectorAll('[data-nav-toggle]').forEach((el) =>
    el.addEventListener('click', () => setNav(!body.classList.contains('nav-open'))));
  wide.addEventListener('change', () => setNav(wide.matches && remembered(), false));
  setNav(wide.matches && remembered(), false);
  requestAnimationFrame(() => body.classList.add('nav-ready'));

  // Each space folds on a click of its heading; the folded names are kept in localStorage. The space holding the
  // current page stays open.
  const FOLDED = 'dashboards.nav-folded';
  const folded = () => { try { const v = JSON.parse(localStorage.getItem(FOLDED)); return Array.isArray(v) ? v : []; } catch (e) { return []; } };
  const saveFolded = (names) => { try { localStorage.setItem(FOLDED, JSON.stringify(names)); } catch (e) { /* private window */ } };
  const fold = folded();
  document.querySelectorAll('.nav-space').forEach((section) => {
    const head = section.querySelector('.nav-space-head');
    const name = section.dataset.space;
    const holdsPage = !!section.querySelector('[aria-current="page"]');
    head.setAttribute('aria-expanded', String(holdsPage || !fold.includes(name)));
    head.addEventListener('click', () => {
      const open = head.getAttribute('aria-expanded') !== 'true';
      head.setAttribute('aria-expanded', String(open));
      saveFolded(open ? folded().filter((n) => n !== name) : [...new Set([...folded(), name])]);
    });
  });

  // ── Search palette ──────────────────────────────────────────────────
  const index = JSON.parse(document.getElementById('dash-index').textContent);
  const base = document.documentElement.dataset.base || '/';
  const current = window.dash ? dash.manifest.slug : null;
  const palette = document.getElementById('palette');
  const input = document.getElementById('palette-q');
  const list = document.getElementById('palette-list');
  const empty = document.getElementById('palette-empty');
  const isMac = /Mac|iPhone|iPad/.test(navigator.platform);
  document.querySelectorAll('[data-mod-key]').forEach((k) => { k.textContent = isMac ? '⌘K' : 'Ctrl K'; });
  let shown = [];
  let active = 0;

  function render() {
    const q = input.value.trim().toLowerCase();
    shown = index.filter((d) => !q || (d.title + ' ' + d.description + ' ' + d.owner + ' ' + (d.space || '')).toLowerCase().includes(q));
    active = Math.min(active, Math.max(shown.length - 1, 0));
    list.replaceChildren(...shown.map((d, i) => {
      const li = document.createElement('li');
      li.id = `palette-opt-${i}`;
      li.setAttribute('role', 'option');
      li.setAttribute('aria-selected', String(i === active));
      const a = document.createElement('a');
      a.href = `${base}d/${d.slug}/`;
      const t = document.createElement('span'); t.className = 'p-title'; t.textContent = d.title;
      a.append(t);
      const tags = document.createElement('span'); tags.className = 'p-tags';
      if (d.space) { const sp = document.createElement('span'); sp.className = 'p-space'; sp.textContent = d.space; tags.append(sp); }
      if (d.slug === current) { const c = document.createElement('span'); c.className = 'p-here'; c.textContent = 'open now'; tags.append(c); }
      if (tags.children.length) a.append(tags);
      if (d.description) { const s = document.createElement('span'); s.className = 'p-desc'; s.textContent = d.description; a.append(s); }
      li.append(a);
      li.addEventListener('mousemove', () => { if (active !== i) { active = i; mark(); } });
      return li;
    }));
    empty.hidden = shown.length > 0;
    mark();
  }
  function mark() {
    list.querySelectorAll('li').forEach((li, i) => li.setAttribute('aria-selected', String(i === active)));
    const el = list.children[active];
    input.setAttribute('aria-activedescendant', el ? el.id : '');
    if (el) el.scrollIntoView({block: 'nearest'});
  }
  function openPalette() {
    if (palette.open) return;
    input.value = '';
    active = 0;
    render();
    palette.showModal();
    input.focus();
  }

  document.getElementById('search-open').addEventListener('click', openPalette);
  document.addEventListener('keydown', (ev) => {
    if ((ev.metaKey || ev.ctrlKey) && ev.key.toLowerCase() === 'k') { ev.preventDefault(); palette.open ? palette.close() : openPalette(); return; }
    if (ev.key === 'Escape' && !palette.open && !wide.matches && body.classList.contains('nav-open')) setNav(false);
  });
  input.addEventListener('input', () => { active = 0; render(); });
  input.addEventListener('keydown', (ev) => {
    if (ev.key === 'ArrowDown') { ev.preventDefault(); active = Math.min(active + 1, shown.length - 1); mark(); }
    else if (ev.key === 'ArrowUp') { ev.preventDefault(); active = Math.max(active - 1, 0); mark(); }
    else if (ev.key === 'Enter' && shown[active]) { ev.preventDefault(); location.href = `${base}d/${shown[active].slug}/`; }
  });
  // A click on the dimmed area around the box closes it.
  palette.addEventListener('click', (ev) => { if (ev.target === palette) palette.close(); });
})();
