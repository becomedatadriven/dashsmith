// Filter bar: one control per filter declared in dashboard.yml, rendered above the page.
// The values live in the URL query: a control calls dash.setParams, and a page that calls dash.setParams itself
// moves the controls too. Options and the values the server accepted come from /api/dashboards/{slug}/filters,
// read again on every filter change, so a filter whose options depend on an earlier one follows it.
(function () {
  const bar = document.getElementById('dash-filters');
  if (!bar) return;
  const slug = dash.manifest.slug;
  const declared = new Set(dash.manifest.filters.map((f) => f.name));
  // A select shows a search box above this many options, and lists at most SHOWN of the matches.
  const SEARCH_ABOVE = 10;
  const SHOWN = 200;
  const DEBOUNCE_MS = 300;
  // Ticks in a multi-select apply this long after the last one, or when its popover closes.
  const TICK_MS = 400;
  const PRESETS = [
    ['last_7_days', 'Last 7 days'], ['last_30_days', 'Last 30 days'], ['last_90_days', 'Last 90 days'],
    ['last_12_months', 'Last 12 months'], ['this_month', 'This month'], ['last_month', 'Last month'],
    ['this_year', 'This year'], ['last_year', 'Last year'], ['year_to_date', 'Year to date'],
  ];
  const controls = new Map();
  let pending = null;
  let lastQuery = null;

  function el(tag, props = {}, children = []) {
    const node = document.createElement(tag);
    Object.entries(props).forEach(([k, v]) => {
      if (k === 'class') node.className = v;
      else if (k === 'text') node.textContent = v;
      else if (k.startsWith('aria-') || k.startsWith('data-') || k === 'role') node.setAttribute(k, v);
      else node[k] = v;
    });
    node.append(...children);
    return node;
  }

  function filterQuery() {
    const out = new URLSearchParams();
    new URLSearchParams(location.search).forEach((v, k) => { if (declared.has(k)) out.append(k, v); });
    return out.toString();
  }

  function set(name, value, delay = 0) {
    dash.setParams({[name]: value}, {delay});
  }

  // text and number: typing settles for DEBOUNCE_MS before the URL changes; Enter applies at once.
  function inputControl(box, name, type) {
    const input = el('input', {
      id: `filter-${name}`, class: 'filter-input', type: type === 'text' ? 'search' : type,
      autocomplete: 'off', spellcheck: false,
    });
    if (type === 'text') input.maxLength = 200;
    if (type === 'number') input.step = 'any';
    let timer = null;
    const apply = () => {
      clearTimeout(timer);
      timer = null;
      const v = input.value.trim();
      if (type === 'number' && v && !input.checkValidity()) return;
      if ((dash.params()[name] ?? '') !== v) set(name, v || null);
    };
    if (type === 'date') {
      input.addEventListener('change', apply);
    } else {
      input.addEventListener('input', () => { clearTimeout(timer); timer = setTimeout(apply, DEBOUNCE_MS); });
      input.addEventListener('keydown', (e) => { if (e.key === 'Enter') apply(); });
      input.addEventListener('change', apply);
    }
    box.append(input);
    return {
      update(f) {
        // The value being typed wins over the one the server sends back.
        if (timer || document.activeElement === input) return;
        input.value = f.value === null || f.value === undefined ? '' : String(f.value);
      },
    };
  }

  function rangeControl(box, name, hasDefault) {
    const preset = el('select', {id: `filter-${name}`, class: 'filter-input'});
    if (!hasDefault) preset.append(el('option', {value: '', text: 'Any time'}));
    PRESETS.forEach(([v, t]) => preset.append(el('option', {value: v, text: t})));
    preset.append(el('option', {value: 'custom', text: 'Custom range'}));
    const label = box.querySelector('.filter-label').textContent;
    const from = el('input', {type: 'date', class: 'filter-input', 'aria-label': `${label} from`});
    const to = el('input', {type: 'date', class: 'filter-input', 'aria-label': `${label} to`});
    const dates = el('span', {class: 'filter-dates', hidden: true}, [from, el('span', {text: '–', 'aria-hidden': 'true'}), to]);
    preset.addEventListener('change', () => {
      if (preset.value !== 'custom') { dates.hidden = true; set(name, preset.value || null); return; }
      dates.hidden = false;
      if (from.value && to.value) applyDates(); else from.focus();
    });
    function applyDates() {
      if (!from.value || !to.value) return;
      const [a, b] = [from.value, to.value].sort();
      set(name, `${a}..${b}`);
    }
    from.addEventListener('change', applyDates);
    to.addEventListener('change', applyDates);
    box.append(el('span', {class: 'filter-range'}, [preset, dates]));
    return {
      update(f) {
        const v = f.value || '';
        const range = /^(\d{4}-\d{2}-\d{2})\.\.(\d{4}-\d{2}-\d{2})$/.exec(v);
        if (range) {
          preset.value = 'custom';
          [from.value, to.value] = [range[1], range[2]];
          dates.hidden = false;
        } else if (preset.value !== 'custom' || v) {
          preset.value = v;
          dates.hidden = true;
        }
      },
    };
  }

  // A select, one value or several: a button showing the selection, and a popover with a search box (above
  // SEARCH_ABOVE options), the options as a listbox and Clear.
  function selectControl(box, name, multiple) {
    const text = el('span', {class: 'filter-value', text: 'All'});
    const chevron = el('span', {class: 'filter-chevron', 'aria-hidden': 'true'});
    const button = el('button', {
      id: `filter-${name}`, class: 'filter-select', type: 'button',
      'aria-haspopup': 'listbox', 'aria-expanded': 'false',
    }, [text, chevron]);
    box.append(button);
    let options = [];
    let unavailable = false;
    let selected = [];
    // Ticks not applied yet: the server's answer for the URL as it stands does not undo them.
    let ticking = false;
    let pop = null;
    window.addEventListener('dashsmith:params', () => { ticking = false; });

    const labelOf = (v) => {
      const o = options.find((x) => x.key === v);
      return o ? o.label : v;
    };
    function showSelection() {
      if (unavailable) text.textContent = 'Unavailable';
      else if (!selected.length) text.textContent = 'All';
      else if (selected.length === 1) text.textContent = labelOf(selected[0]);
      else text.textContent = `${selected.length} selected`;
      button.title = selected.length > 1 ? selected.map(labelOf).join(', ') : '';
    }

    function choose(key) {
      if (multiple) {
        selected = selected.includes(key) ? selected.filter((v) => v !== key) : [...selected, key];
        ticking = true;
        set(name, selected, TICK_MS);
      } else {
        selected = [key];
        set(name, key);
      }
      showSelection();
      if (pop) pop.mark();
      if (!multiple) close(true);
    }

    function clear() {
      // Clear disables itself: focus moves back to the list first, so the popover stays open.
      if (pop) pop.focus();
      selected = [];
      set(name, multiple ? [] : null);
      showSelection();
      if (pop) pop.mark();
    }

    function open() {
      if (pop || unavailable) return;
      const listId = `filter-${name}-list`;
      const list = el('ul', {id: listId, class: 'filter-options', role: 'listbox', tabIndex: -1,
        'aria-labelledby': `filter-${name}-label`});
      if (multiple) list.setAttribute('aria-multiselectable', 'true');
      const search = options.length > SEARCH_ABOVE ? el('input', {
        type: 'search', class: 'filter-search', placeholder: 'Search', autocomplete: 'off', spellcheck: false,
        role: 'combobox', 'aria-controls': listId, 'aria-expanded': 'true', 'aria-autocomplete': 'list',
        'aria-label': `Search ${box.querySelector('.filter-label').textContent}`,
      }) : null;
      const more = el('p', {class: 'filter-more', hidden: true});
      // Clear empties a multi-select (everything); a single select always holds a value or its default.
      const clearBtn = multiple ? el('button', {type: 'button', class: 'pill-btn', text: 'Clear'}) : null;
      const node = el('div', {class: 'filter-pop'}, [
        ...(search ? [search] : []), list, more,
        ...(clearBtn ? [el('div', {class: 'filter-pop-actions'}, [clearBtn])] : []),
      ]);
      const owner = search || list;
      let shown = [];
      let active = -1;

      function render() {
        const q = search ? search.value.trim().toLowerCase() : '';
        const matches = q ? options.filter((o) => o.search.includes(q)) : options;
        shown = matches.slice(0, SHOWN);
        list.replaceChildren(...shown.map((o, i) => el('li', {
          id: `${listId}-${i}`, role: 'option', 'data-i': String(i), text: o.label, 'aria-selected': 'false',
        })));
        more.hidden = matches.length <= shown.length && matches.length > 0;
        more.textContent = matches.length ? `Showing ${shown.length} of ${matches.length}. Type to narrow.`
          : 'No option matches.';
        mark();
        move(shown.length ? 0 : -1);
      }
      function mark() {
        list.querySelectorAll('li').forEach((li) => {
          li.setAttribute('aria-selected', String(selected.includes(shown[+li.dataset.i].key)));
        });
        if (clearBtn) clearBtn.disabled = !selected.length;
      }
      function move(i) {
        const items = list.children;
        if (items[active]) items[active].classList.remove('active');
        active = Math.max(-1, Math.min(i, items.length - 1));
        if (active < 0) { owner.removeAttribute('aria-activedescendant'); return; }
        items[active].classList.add('active');
        owner.setAttribute('aria-activedescendant', items[active].id);
        items[active].scrollIntoView({block: 'nearest'});
      }

      // One listener for the whole list, however many options it shows.
      list.addEventListener('click', (e) => {
        const li = e.target.closest('li[role="option"]');
        if (li) choose(shown[+li.dataset.i].key);
      });
      node.addEventListener('keydown', (e) => {
        if (e.key === 'Escape') { e.preventDefault(); close(true); return; }
        if (clearBtn && e.target === clearBtn) return;
        if (e.key === 'ArrowDown') { e.preventDefault(); move(active + 1); }
        else if (e.key === 'ArrowUp') { e.preventDefault(); move(active - 1); }
        else if (e.key === 'Home' && e.target === list) { e.preventDefault(); move(0); }
        else if (e.key === 'End' && e.target === list) { e.preventDefault(); move(shown.length - 1); }
        else if ((e.key === 'Enter' || (e.key === ' ' && e.target === list)) && active >= 0) {
          e.preventDefault();
          choose(shown[active].key);
        }
      });
      if (search) search.addEventListener('input', render);
      if (clearBtn) clearBtn.addEventListener('click', clear);
      node.addEventListener('focusout', (e) => {
        if (!node.contains(e.relatedTarget) && e.relatedTarget !== button) close(false);
      });

      document.body.append(node);
      pop = {node, render, mark, place: () => place(node), focus: () => owner.focus()};
      button.setAttribute('aria-expanded', 'true');
      render();
      place(node);
      owner.focus();
    }

    function place(node) {
      const r = button.getBoundingClientRect();
      const width = Math.min(Math.max(r.width, 280), innerWidth - 16);
      node.style.width = `${width}px`;
      node.style.left = `${Math.max(8, Math.min(r.left, innerWidth - width - 8))}px`;
      const below = innerHeight - r.bottom - 12;
      if (below < 220 && r.top > below) {
        node.style.top = '';
        node.style.bottom = `${innerHeight - r.top + 4}px`;
      } else {
        node.style.bottom = '';
        node.style.top = `${r.bottom + 4}px`;
      }
    }

    function close(refocus) {
      if (!pop) return;
      // Removing the focused popover fires focusout, which calls close again: pop is cleared first.
      const {node} = pop;
      pop = null;
      node.remove();
      button.setAttribute('aria-expanded', 'false');
      // Closing applies the ticks at once.
      if (ticking) dash.setParams({});
      if (refocus) button.focus();
    }

    button.addEventListener('click', () => (pop ? close(true) : open()));
    button.addEventListener('keydown', (e) => {
      if (e.key === 'ArrowDown' && !pop) { e.preventDefault(); open(); }
    });
    document.addEventListener('pointerdown', (e) => {
      if (pop && !pop.node.contains(e.target) && !button.contains(e.target)) close(false);
    });
    window.addEventListener('resize', () => pop && pop.place());
    window.addEventListener('scroll', () => pop && pop.place(), true);

    return {
      update(f) {
        unavailable = f.options === null;
        const next = (f.options || []).map((o) => {
          const key = String(o.value);
          const label = o.label === null || o.label === undefined ? key : String(o.label);
          return {key, label, search: label.toLowerCase()};
        });
        const changed = JSON.stringify(next.map((o) => [o.key, o.label])) !== JSON.stringify(options.map((o) => [o.key, o.label]));
        options = next;
        const value = f.value === null || f.value === undefined ? [] : [].concat(f.value);
        if (!ticking) selected = value.map(String);
        button.disabled = unavailable;
        showSelection();
        if (!pop) return;
        if (unavailable) close(false);
        else if (changed) pop.render();
        else pop.mark();
      },
    };
  }

  // On a phone the bar folds behind a Filters button that counts the filters set away from their default.
  const toggle = bar.querySelector('.filter-toggle');
  const count = bar.querySelector('.filter-count');
  toggle.addEventListener('click', () => {
    const open = !bar.classList.contains('open');
    bar.classList.toggle('open', open);
    toggle.setAttribute('aria-expanded', String(open));
  });
  function showCount() {
    const q = new URLSearchParams(location.search);
    let n = 0;
    bar.querySelectorAll('.filter').forEach((box) => {
      const values = q.getAll(box.dataset.filter);
      if (!values.length) return;
      // An empty multi-select key is a change only from a default.
      if (values.every((v) => v === '') && !('hasDefault' in box.dataset)) return;
      n += 1;
    });
    count.textContent = n ? String(n) : '';
    count.hidden = !n;
    toggle.title = n ? `${n} ${n === 1 ? 'filter' : 'filters'} set` : '';
  }
  showCount();

  bar.querySelectorAll('.filter').forEach((box) => {
    const {filter: name, type} = box.dataset;
    let control;
    if (type === 'select') control = selectControl(box, name, 'multiple' in box.dataset);
    else if (type === 'date-range') control = rangeControl(box, name, 'hasDefault' in box.dataset);
    else control = inputControl(box, name, type);
    controls.set(name, control);
  });

  // A selected value the server dropped (outside the options now that an earlier filter changed) leaves the URL.
  function reconcile(body) {
    const now = dash.params();
    const next = {};
    body.forEach((f) => {
      if (f.type !== 'select' || !(f.name in now)) return;
      const accepted = (f.value === null || f.value === undefined ? [] : [].concat(f.value)).map(String);
      if (f.multiple) {
        const given = [].concat(now[f.name]);
        const kept = given.filter((v) => accepted.includes(v));
        // With none left the key goes, and the default applies, as the server already did for this answer.
        if (kept.length !== given.length) next[f.name] = kept.length ? kept : null;
      } else if (!accepted.includes(String(now[f.name]))) {
        next[f.name] = null;
      }
    });
    if (Object.keys(next).length) dash.setParams(next);
  }

  async function refresh(force) {
    const qs = filterQuery();
    if (!force && qs === lastQuery) return;
    lastQuery = qs;
    if (pending) pending.abort();
    const control = new AbortController();
    pending = control;
    bar.setAttribute('aria-busy', 'true');
    let body;
    try {
      const res = await fetch(dash.api(`dashboards/${slug}/filters`) + (qs ? `?${qs}` : ''),
        {credentials: 'same-origin', signal: control.signal});
      if (!res.ok) throw new Error(res.statusText);
      body = await res.json();
    } catch (err) {
      if (control.signal.aborted) return;
      pending = null;
      lastQuery = null;
      bar.removeAttribute('aria-busy');
      console.error('filter bar', err);
      return;
    }
    if (control.signal.aborted) return;
    pending = null;
    bar.removeAttribute('aria-busy');
    body.forEach((f) => { if (controls.has(f.name)) controls.get(f.name).update(f); });
    reconcile(body);
  }

  window.addEventListener('dashsmith:params', () => { showCount(); refresh(false); });
  // After a refresh of the dashboard's data the options views may answer differently.
  window.addEventListener('dashsmith:reload', () => refresh(true));
  refresh(false);
})();
