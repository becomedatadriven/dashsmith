// Page runtime: loads the dashboard's datasets and redraws on data, parameter and size changes.
// The API matches the claude.ai Dashboard artifact, so its pages move over unchanged:
//   dash.data(name)            -> {status: 'loading' | 'ok' | 'error', data, error, refreshedAt}
//   dash.draw(name, fn)        -> fn(el) for every [data-draw=name] element, on every redraw, and again
//                                 when the element's width changes (a tab shown, the sidebar, the window)
//   dash.calc(name, {inputs, fn}) -> derived dataset from other datasets
//   dash.params() / dash.setParams(obj) -> page parameters, kept in the URL query
//   dash.onData(fn)            -> fn() after every redraw
//   dash.colors                -> chart palette from the --cds-chart-N CSS variables
//   dash.setLink(fragment)     -> the #fragment of the page's URL
(function () {
  const manifest = JSON.parse(document.getElementById('dash-manifest').textContent);
  // Links start with the page's base path; a static copy (`dashsmith export`) serves the API as .json files.
  const root = document.documentElement;
  const base = root.dataset.base || '/';
  const isStatic = 'static' in root.dataset;
  const api = (path) => `${base}api/${path}${isStatic ? '.json' : ''}`;
  const datasets = new Map();
  const calcs = new Map();
  const drawers = [];
  const listeners = [];
  const defaults = {};
  let scheduled = false;
  manifest.datasets.forEach((n) => datasets.set(n, {status: 'loading', data: null}));

  function readColors() {
    const css = getComputedStyle(document.documentElement);
    const out = [];
    for (let i = 1; i <= 8; i++) {
      const v = css.getPropertyValue(`--cds-chart-${i}`).trim();
      if (v) out.push(v);
    }
    return out;
  }

  function params() {
    const out = {...defaults};
    new URLSearchParams(location.search).forEach((v, k) => { out[k] = v; });
    return out;
  }

  function setParams(next) {
    const q = new URLSearchParams(location.search);
    Object.entries(next).forEach(([k, v]) => {
      if (v === null || v === undefined || v === '' || v === defaults[k]) q.delete(k); else q.set(k, v);
    });
    const qs = q.toString();
    history.replaceState(null, '', location.pathname + (qs ? `?${qs}` : '') + location.hash);
    redraw();
  }

  function data(name) {
    if (calcs.has(name)) return computeCalc(name);
    return datasets.get(name) || {status: 'error', data: null, error: `unknown dataset ${name}`};
  }

  function computeCalc(name) {
    const c = calcs.get(name);
    const inputs = c.inputs.map((n) => data(n));
    const failed = inputs.find((q) => q.status === 'error');
    if (failed) return {status: 'error', data: null, error: failed.error};
    if (inputs.some((q) => q.status !== 'ok')) return {status: 'loading', data: null};
    try {
      return {status: 'ok', data: c.fn(...inputs.map((q) => q.data))};
    } catch (err) {
      console.error(`dash.calc('${name}')`, err);
      return {status: 'error', data: null, error: String(err)};
    }
  }

  function calc(name, spec) {
    calcs.set(name, {inputs: spec.inputs || [], fn: spec.fn, title: spec.title, description: spec.description});
    redraw();
  }

  function draw(name, fn) {
    drawers.push({name, fn});
    redraw();
  }

  function onData(fn) {
    listeners.push(fn);
  }

  // An element drawn at one width (0 while its tab was hidden) is drawn again once its width settles.
  const drawnWidth = new WeakMap();
  let settle = null;
  const sizes = new ResizeObserver((entries) => {
    if (!entries.some((e) => Math.abs(e.target.clientWidth - (drawnWidth.get(e.target) ?? -1)) > 1)) return;
    clearTimeout(settle);
    settle = setTimeout(redraw, 120);
  });

  function redraw() {
    if (scheduled) return;
    scheduled = true;
    requestAnimationFrame(() => {
      scheduled = false;
      dash.colors = readColors();
      for (const {name, fn} of drawers) {
        document.querySelectorAll(`[data-draw="${CSS.escape(name)}"]`).forEach((el) => {
          try { fn(el); } catch (err) { console.error(`dash.draw('${name}')`, err); }
          drawnWidth.set(el, el.clientWidth);
          sizes.observe(el);
        });
      }
      for (const fn of listeners) {
        try { fn(); } catch (err) { console.error('dash.onData', err); }
      }
    });
  }

  async function load(name) {
    datasets.set(name, {status: 'loading', data: null});
    try {
      const res = await fetch(api(`dashboards/${manifest.slug}/datasets/${name}`), {credentials: 'same-origin'});
      const body = await res.json();
      // A dataset whose first run has not finished stays loading; the top bar reloads it when the run ends.
      if (res.ok && body.status === 'pending') { datasets.set(name, {status: 'loading', data: null}); redraw(); return; }
      if (!res.ok || body.status !== 'ok') throw new Error(body.error || body.detail || res.statusText);
      datasets.set(name, {status: 'ok', data: body.rows, error: body.error, refreshedAt: body.refreshed_at, stale: body.stale});
    } catch (err) {
      datasets.set(name, {status: 'error', data: null, error: String(err.message || err)});
    }
    redraw();
  }

  function loadAll() {
    return Promise.all(manifest.datasets.map(load));
  }

  const dash = {
    data, draw, calc, params, setParams, onData,
    colors: [],
    reload: loadAll,
    // Draw everything again now.
    redraw,
    manifest,
    // The URL of an API path, e.g. api('dashboards/sales'), on the server or in a static copy.
    api,
    // True on a static copy: nothing refreshes and there are no alerts.
    isStatic,
    // Defaults for params(); a page sets them before its first draw.
    setDefaults(obj) { Object.assign(defaults, obj); redraw(); },
    // The #fragment of the page's link, e.g. the open tab, so a shared link opens on it.
    setLink(fragment) {
      const hash = fragment ? `#${fragment}` : '';
      if (location.hash !== hash) history.replaceState(null, '', location.pathname + location.search + hash);
    },
  };
  window.dash = dash;

  // A new theme changes the CSS variables dash.colors reads: draw again with them.
  window.addEventListener('dashsmith:theme', redraw);
  document.addEventListener('DOMContentLoaded', loadAll);
})();
