// Page runtime: loads the dashboard's datasets and redraws on data, parameter and size changes.
// The API matches the claude.ai Dashboard artifact, so its pages move over unchanged:
//   dash.data(name)            -> {status: 'loading' | 'ok' | 'error', data, error, refreshedAt}
//   dash.view(name)            -> {status: 'loading' | 'ok' | 'error', data, error, truncated}: a view of the
//                                 dashboard, fetched with the filter values on load and on every filter change
//   dash.draw(name, fn)        -> fn(el) for every [data-draw=name] element, on every redraw, and again
//                                 when the element's width changes (a tab shown, the sidebar, the window)
//   dash.calc(name, {inputs, fn}) -> derived dataset from other datasets
//   dash.params() / dash.setParams(obj[, {delay}]) -> page parameters, kept in the URL query; a filter
//                                 declared `multiple` is a list, written as a repeated key (state=A&state=B)
//   dash.reloadViews()         -> fetch every view again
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
  const filters = new Map((manifest.filters || []).map((f) => [f.name, f]));
  const isList = (name) => {
    const f = filters.get(name);
    return !!f && f.multiple && f.type !== 'date-range';
  };
  // name -> {status, data, error, truncated}; the views' in-flight requests, one AbortController each.
  const views = new Map();
  const inflight = new Map();
  (manifest.views || []).forEach((n) => views.set(n, {status: 'loading', data: null, error: null, truncated: false}));
  // The filter part of the URL query the views were last fetched with.
  let viewQuery = null;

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
    filters.forEach((f, k) => { if (isList(k) && !(k in out)) out[k] = []; });
    const q = new URLSearchParams(location.search);
    // A list filter's empty key (`state=`) is an explicit empty selection: everything.
    q.forEach((v, k) => { out[k] = isList(k) ? q.getAll(k).filter((x) => x !== '') : v; });
    return out;
  }

  const same = (a, b) => JSON.stringify(a) === JSON.stringify(b);
  // Changes made with a delay wait here until the delay passes or an immediate change applies them.
  let delayed = null;
  let delayTimer = null;
  // Views first load on DOMContentLoaded; a change made before then is in the URL that load reads.
  let started = false;

  // setParams(obj): null removes a key (its default applies). A filter declared `multiple` takes a list, written
  // as a repeated key, and an empty list is written `key=` (everything, even when the filter has a default).
  // setParams(obj, {delay: ms}) applies after `ms` without a further change; the next immediate call applies it.
  function setParams(next, opts = {}) {
    if (opts.delay > 0) {
      delayed = {...delayed, ...next};
      clearTimeout(delayTimer);
      delayTimer = setTimeout(() => setParams({}), opts.delay);
      return;
    }
    if (delayed) {
      next = {...delayed, ...next};
      delayed = null;
      clearTimeout(delayTimer);
    } else if (!Object.keys(next).length) {
      return;
    }
    const q = new URLSearchParams(location.search);
    Object.entries(next).forEach(([k, v]) => {
      if (isList(k) && Array.isArray(v)) {
        q.delete(k);
        if (same(v, defaults[k])) return;
        if (!v.length) q.append(k, '');
        v.forEach((item) => q.append(k, item));
      } else if (v === null || v === undefined || v === '' || v === defaults[k]) {
        q.delete(k);
      } else {
        q.set(k, v);
      }
    });
    const qs = q.toString();
    history.replaceState(null, '', location.pathname + (qs ? `?${qs}` : '') + location.hash);
    // The filter bar listens, and so can a page.
    window.dispatchEvent(new CustomEvent('dashsmith:params'));
    if (started && filterQuery() !== viewQuery) loadViews();
    redraw();
  }

  // The declared filters of the URL query, in URL order: what the view and filter endpoints read.
  function filterQuery() {
    const out = new URLSearchParams();
    new URLSearchParams(location.search).forEach((v, k) => { if (filters.has(k)) out.append(k, v); });
    return out.toString();
  }

  function view(name) {
    return views.get(name) || {status: 'error', data: null, error: `unknown view ${name}`, truncated: false};
  }

  async function loadView(name) {
    if (inflight.has(name)) inflight.get(name).abort();
    const control = new AbortController();
    inflight.set(name, control);
    const prev = views.get(name);
    // The rows on show stay readable while the next ones load.
    views.set(name, {status: 'loading', data: prev ? prev.data : null, error: null, truncated: !!(prev && prev.truncated)});
    const qs = filterQuery();
    let next;
    try {
      const res = await fetch(api(`dashboards/${manifest.slug}/views/${name}`) + (qs ? `?${qs}` : ''),
        {credentials: 'same-origin', signal: control.signal});
      const body = await res.json();
      // A view over a dataset whose first load has not finished stays loading; the top bar reloads it when the
      // run ends.
      if (res.ok && body.status === 'pending') next = {status: 'loading', data: null, error: null, truncated: false};
      else if (!res.ok || body.status !== 'ok') throw new Error(body.error || body.detail || res.statusText);
      else next = {status: 'ok', data: body.rows, error: null, truncated: !!body.truncated};
    } catch (err) {
      next = {status: 'error', data: null, error: String(err.message || err), truncated: false};
    }
    // A newer load took over: this response never lands.
    if (control.signal.aborted) return;
    inflight.delete(name);
    views.set(name, next);
    redraw();
  }

  function loadViews() {
    viewQuery = filterQuery();
    return Promise.all([...views.keys()].map(loadView));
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

  // Every dataset and every view: on load, and after a refresh of the dashboard.
  function loadAll() {
    return Promise.all([...manifest.datasets.map(load), loadViews()]);
  }

  const dash = {
    data, view, draw, calc, params, setParams, onData,
    colors: [],
    // Load every dataset and view again (after a refresh of the dashboard); the filter bar re-reads its options.
    reload() {
      window.dispatchEvent(new CustomEvent('dashsmith:reload'));
      return loadAll();
    },
    reloadViews: loadViews,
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
  document.addEventListener('DOMContentLoaded', () => {
    started = true;
    loadAll();
  });
})();
