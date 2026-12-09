// Runs static/dash.js under node with a stub browser, then an async test body.
// Usage: node harness.js <dash.js path> <body>. The body sees:
//   setManifest(obj)        the page manifest dash.js reads at load
//   location / history      a URL whose search and hash replaceState updates
//   load()                  evaluates dash.js; window.dash is then set
//   fireDOMContentLoaded()  runs the DOMContentLoaded listeners
//   fetches                 every fetch: {url, signal}
//   resolve(i, body, status = 200)  answers fetch i; an aborted fetch can still be answered
//   tick()                  lets pending promises and animation frames run
//   loadScript(path)        evaluates another static script, e.g. export.js after load()
// and prints the JSON of what the body returns.
const fs = require('fs');
const vm = require('vm');

const [dashPath, body] = process.argv.slice(2);

let manifest = {slug: 'x', datasets: [], views: [], filters: []};
globalThis.setManifest = (m) => { manifest = m; };

const docListeners = {};
globalThis.document = {
  documentElement: {dataset: {}},
  getElementById(id) {
    return id === 'dash-manifest' ? {textContent: JSON.stringify(manifest)} : null;
  },
  querySelectorAll() { return []; },
  addEventListener(type, fn) { (docListeners[type] ||= []).push(fn); },
};
globalThis.fireDOMContentLoaded = () => (docListeners.DOMContentLoaded || []).forEach((fn) => fn());

const events = new EventTarget();
globalThis.window = globalThis;
globalThis.addEventListener = events.addEventListener.bind(events);
globalThis.removeEventListener = events.removeEventListener.bind(events);
globalThis.dispatchEvent = events.dispatchEvent.bind(events);

globalThis.location = {pathname: '/d/x/', search: '', hash: ''};
globalThis.history = {
  replaceState(_state, _title, url) {
    const u = new URL(url, 'http://host');
    location.pathname = u.pathname;
    location.search = u.search;
    location.hash = u.hash;
  },
};

const fetches = [];
globalThis.fetches = fetches;
globalThis.fetch = (url, opts = {}) => new Promise((done) => {
  fetches.push({url, signal: opts.signal || null, done});
});
globalThis.resolve = (i, json, status = 200) => fetches[i].done({
  ok: status >= 200 && status < 300,
  status,
  statusText: String(status),
  json: async () => json,
});

globalThis.requestAnimationFrame = (fn) => setTimeout(fn, 0);
globalThis.ResizeObserver = class { observe() {} unobserve() {} disconnect() {} };
globalThis.CSS = {escape: (s) => String(s)};
globalThis.getComputedStyle = () => ({getPropertyValue: () => ''});
globalThis.tick = () => new Promise((done) => setTimeout(done, 5));

globalThis.load = () => vm.runInThisContext(fs.readFileSync(dashPath, 'utf8'), {filename: dashPath});
globalThis.loadScript = (path) => vm.runInThisContext(fs.readFileSync(path, 'utf8'), {filename: path});

(async () => {
  const fn = new Function(`return (async () => {${body}})();`);
  const out = await fn();
  process.stdout.write(JSON.stringify(out === undefined ? null : out));
  process.exit(0);
})().catch((err) => {
  process.stderr.write(String(err && err.stack || err));
  process.exit(1);
});
