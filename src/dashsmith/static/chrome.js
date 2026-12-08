// App bar: when the data was last refreshed, failures, the refresh button and the alerts bell. A static copy has
// neither button nor bell, and reads its status once.
(function () {
  const slug = dash.manifest.slug;
  const status = document.getElementById('dash-status');
  const button = document.getElementById('dash-refresh');
  let busy = false;

  function ago(iso) {
    if (!iso) return 'never';
    const min = Math.round((Date.now() - new Date(iso).getTime()) / 60000);
    if (min < 1) return 'just now';
    if (min < 60) return `${min} min ago`;
    const h = Math.round(min / 60);
    return h < 48 ? `${h} h ago` : `${Math.round(h / 24)} days ago`;
  }

  // The alerts bell, on a dashboard with alerts: the number firing, re-read after each refresh.
  const bell = document.querySelector('.bell');

  async function updateBell() {
    let body;
    try {
      const res = await fetch(dash.api(`dashboards/${slug}/alerts`), {credentials: 'same-origin'});
      if (!res.ok) return;
      body = await res.json();
    } catch (err) {
      return;
    }
    if (!body || !Array.isArray(body.alerts)) return;
    const firing = body.alerts.reduce((n, a) => n + a.firing, 0);
    let count = bell.querySelector('.bell-count');
    if (!firing) {
      if (count) count.remove();
    } else {
      if (!count) {
        count = document.createElement('span');
        count.className = 'bell-count';
        bell.append(count);
      }
      count.textContent = firing;
    }
    bell.title = firing ? `Alerts: ${firing} firing` : 'Alerts';
  }

  async function poll() {
    let state;
    try {
      const res = await fetch(dash.api(`dashboards/${slug}`), {credentials: 'same-origin'});
      state = await res.json();
    } catch (err) {
      status.textContent = 'Status unavailable';
      return;
    }
    const wasBusy = busy;
    busy = state.queued || !!state.running;
    const times = state.datasets.map((d) => d.refreshed_at).filter(Boolean).sort();
    const failed = state.datasets.filter((d) => d.error);
    const stale = state.datasets.filter((d) => d.stale);
    status.replaceChildren();
    if (busy) {
      status.append(state.running ? `Refreshing ${state.running}…` : 'Refresh queued…');
    } else {
      status.append(`Data from ${ago(times[0])}`);
      if (stale.length) status.append(` · ${stale.length} stale`);
      if (state.next_run) status.append(` · next refresh ${state.next_run.slice(5, 16).replace('T', ' ')} UTC`);
    }
    if (failed.length) {
      const e = document.createElement('span');
      e.className = 'err';
      e.title = failed.map((d) => `${d.name}: ${d.error}`).join('\n\n');
      e.textContent = ` · ${failed.length} failed`;
      status.append(e);
    }
    if (dash.isStatic) return;
    button.disabled = busy;
    if (wasBusy && !busy) {
      dash.reload();
      if (bell) updateBell();
    }
    setTimeout(poll, busy ? 3000 : 60000);
  }

  if (button) button.addEventListener('click', async () => {
    button.disabled = true;
    await fetch(dash.api(`dashboards/${slug}/refresh`), {method: 'POST', credentials: 'same-origin'});
    busy = true;
    poll();
  });

  poll();
})();
