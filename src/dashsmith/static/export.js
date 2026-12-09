// "Download data" for elements marked with data-export: CSV and XLSX files made in the browser from rows the
// page already has. window.dashExport holds the writers; dash.download saves a file, and the menu and dialog
// attach after every draw through dash.onData.
(function () {
  // Columns in the first row's key order, then keys first seen in later rows.
  function columns(rows) {
    const seen = new Set();
    for (const row of rows) for (const key of Object.keys(row || {})) seen.add(key);
    return [...seen];
  }

  // A value as text: null and undefined are empty, objects and arrays are JSON.
  function text(value) {
    if (value === null || value === undefined) return '';
    if (value instanceof Date) return isNaN(value) ? '' : value.toISOString();
    if (typeof value === 'object') return JSON.stringify(value);
    return String(value);
  }

  // RFC 4180, UTF-8 with a byte-order mark so spreadsheet tools read accents correctly.
  function csv(rows) {
    const cols = columns(rows);
    if (!cols.length) return '\uFEFF';
    const cell = (value) => {
      const s = text(value);
      return /[",\r\n]/.test(s) ? `"${s.replace(/"/g, '""')}"` : s;
    };
    const lines = [cols.map(cell).join(',')];
    for (const row of rows) lines.push(cols.map((c) => cell((row || {})[c])).join(','));
    return '\uFEFF' + lines.join('\r\n') + '\r\n';
  }

  function xml(s) {
    return s
      .replace(/[^\t\n\r -\uD7FF\uE000-\uFFFD\u{10000}-\u{10FFFF}]/gu, '')
      .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;');
  }

  function columnName(index) {
    let name = '';
    for (let n = index + 1; n > 0; n = Math.floor((n - 1) / 26)) name = String.fromCharCode(65 + ((n - 1) % 26)) + name;
    return name;
  }

  function sheetXml(rows) {
    const cols = columns(rows);
    const cell = (value, ref) => {
      if (value === null || value === undefined || value === '') return '';
      if (typeof value === 'number' && Number.isFinite(value)) return `<c r="${ref}"><v>${value}</v></c>`;
      if (typeof value === 'boolean') return `<c r="${ref}" t="b"><v>${value ? 1 : 0}</v></c>`;
      return `<c r="${ref}" t="inlineStr"><is><t xml:space="preserve">${xml(text(value))}</t></is></c>`;
    };
    const body = [cols, ...rows.map((row) => cols.map((c) => (row || {})[c]))].map((values, r) =>
      `<row r="${r + 1}">${values.map((v, c) => cell(v, columnName(c) + (r + 1))).join('')}</row>`);
    return '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
      + '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
      + `<sheetData>${body.join('')}</sheetData></worksheet>`;
  }

  const CRC_TABLE = (() => {
    const table = new Uint32Array(256);
    for (let n = 0; n < 256; n++) {
      let c = n;
      for (let k = 0; k < 8; k++) c = c & 1 ? 0xedb88320 ^ (c >>> 1) : c >>> 1;
      table[n] = c >>> 0;
    }
    return table;
  })();

  function crc32(bytes) {
    let c = 0xffffffff;
    for (let i = 0; i < bytes.length; i++) c = CRC_TABLE[(c ^ bytes[i]) & 0xff] ^ (c >>> 8);
    return (c ^ 0xffffffff) >>> 0;
  }

  // A ZIP archive with every file stored (no compression), which is all an .xlsx needs.
  function zip(files) {
    const enc = new TextEncoder();
    const parts = [];
    const central = [];
    let offset = 0;
    for (const [name, content] of files) {
      const nameBytes = enc.encode(name);
      const data = enc.encode(content);
      const crc = crc32(data);
      const local = new DataView(new ArrayBuffer(30));
      local.setUint32(0, 0x04034b50, true);
      local.setUint16(4, 20, true);
      local.setUint16(8, 0, true);
      local.setUint32(14, crc, true);
      local.setUint32(18, data.length, true);
      local.setUint32(22, data.length, true);
      local.setUint16(26, nameBytes.length, true);
      parts.push(new Uint8Array(local.buffer), nameBytes, data);
      const entry = new DataView(new ArrayBuffer(46));
      entry.setUint32(0, 0x02014b50, true);
      entry.setUint16(4, 20, true);
      entry.setUint16(6, 20, true);
      entry.setUint32(16, crc, true);
      entry.setUint32(20, data.length, true);
      entry.setUint32(24, data.length, true);
      entry.setUint16(28, nameBytes.length, true);
      entry.setUint32(42, offset, true);
      central.push(new Uint8Array(entry.buffer), nameBytes);
      offset += 30 + nameBytes.length + data.length;
    }
    const centralSize = central.reduce((n, p) => n + p.length, 0);
    const end = new DataView(new ArrayBuffer(22));
    end.setUint32(0, 0x06054b50, true);
    end.setUint16(8, files.length, true);
    end.setUint16(10, files.length, true);
    end.setUint32(12, centralSize, true);
    end.setUint32(16, offset, true);
    const all = [...parts, ...central, new Uint8Array(end.buffer)];
    const out = new Uint8Array(all.reduce((n, p) => n + p.length, 0));
    let at = 0;
    for (const p of all) { out.set(p, at); at += p.length; }
    return out;
  }

  function xlsx(rows, sheetName = 'Data') {
    const head = '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>';
    const rel = 'http://schemas.openxmlformats.org/officeDocument/2006/relationships';
    return zip([
      ['[Content_Types].xml', head
        + '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        + '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        + '<Default Extension="xml" ContentType="application/xml"/>'
        + '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
        + '<Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
        + '</Types>'],
      ['_rels/.rels', head
        + '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        + `<Relationship Id="rId1" Type="${rel}/officeDocument" Target="xl/workbook.xml"/></Relationships>`],
      ['xl/workbook.xml', head
        + `<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" xmlns:r="${rel}">`
        + `<sheets><sheet name="${xml(sheetTitle(sheetName))}" sheetId="1" r:id="rId1"/></sheets></workbook>`],
      ['xl/_rels/workbook.xml.rels', head
        + '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        + `<Relationship Id="rId1" Type="${rel}/worksheet" Target="worksheets/sheet1.xml"/></Relationships>`],
      ['xl/worksheets/sheet1.xml', sheetXml(rows)],
    ]);
  }

  // A sheet name Excel accepts: none of / \\ ? * [ ] :, no apostrophe at either end, at most 31 characters.
  function sheetTitle(name) {
    const clean = String(name).replace(/[\\/?*[\]:]/g, ' ').replace(/\s+/g, ' ').trim()
      .replace(/^'+|'+$/g, '').trim();
    return [...clean].slice(0, 31).join('').trim() || 'Data';
  }

  // <dashboard>-<export name>-<YYYY-MM-DD>.<ext>. The name is NFKD-normalised with its combining marks dropped
  // (Ț and Ţ give t, é gives e), lowercased, and each run of characters other than a-z and 0-9 becomes '-';
  // a name with nothing left gives 'data'.
  function fileName(slug, name, ext, date = new Date()) {
    const part = String(name).normalize('NFKD').replace(/\p{M}+/gu, '').toLowerCase()
      .replace(/[^a-z0-9]+/g, '-').replace(/^-+|-+$/g, '') || 'data';
    const pad = (n) => String(n).padStart(2, '0');
    const day = `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())}`;
    return `${slug}-${part}-${day}.${ext}`;
  }

  // The menu item to focus after `key` in a menu of `count` items with item `index` focused, or null for a key
  // the menu does not handle. The arrows wrap around.
  function menuIndex(key, index, count) {
    if (key === 'ArrowDown') return (index + 1) % count;
    if (key === 'ArrowUp') return (index - 1 + count) % count;
    if (key === 'Home') return 0;
    if (key === 'End') return count - 1;
    return null;
  }

  // The dialog's line about the rows a download would save: their count, and for a view that stopped at its
  // max_rows (`truncated`), that the file holds only the first rows.
  function rowCount(result) {
    if (result.status === 'loading') return 'The data is still loading.';
    if (result.status !== 'ok') return `Not available: ${result.error}`;
    const n = (result.data || []).length;
    const text = n === 1 ? '1 row' : `${n.toLocaleString('en-US')} rows`;
    return result.truncated ? `${text}: the first only, at the view's row cap` : text;
  }

  window.dashExport = {columns, csv, xlsx, fileName, menuIndex, rowCount};

  const dash = window.dash;
  if (typeof document === 'undefined' || !dash) return;

  function save(bytes, name, type) {
    const url = URL.createObjectURL(new Blob([bytes], {type}));
    const a = document.createElement('a');
    a.href = url;
    a.download = name;
    document.body.append(a);
    a.click();
    a.remove();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
  }

  // The rows of a view (the ones on show, for the current filter values), else of a dataset or calc.
  const rowsOf = (name) => ((dash.manifest.views || []).includes(name) ? dash.view(name) : dash.data(name));

  // Downloads the rows of a view, dataset or calc: `rows: 'all'` takes `all` instead of `name`. A format other
  // than csv or xlsx, or rows other than shown or all, throws.
  function download(name, {format = 'csv', rows = 'shown', all, label} = {}) {
    if (format !== 'csv' && format !== 'xlsx') {
      throw new Error(`dash.download: format must be 'csv' or 'xlsx', not ${JSON.stringify(format)}`);
    }
    if (rows !== 'shown' && rows !== 'all') {
      throw new Error(`dash.download: rows must be 'shown' or 'all', not ${JSON.stringify(rows)}`);
    }
    const source = rows === 'all' && all ? all : name;
    const result = rowsOf(source);
    if (result.status !== 'ok') throw new Error(result.error || `${source} is ${result.status}`);
    const data = result.data || [];
    const file = fileName(dash.manifest.slug, label || name, format);
    if (format === 'xlsx') {
      save(xlsx(data, label || name), file, 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet');
    } else {
      save(csv(data), file, 'text/csv;charset=utf-8');
    }
  }
  dash.download = download;

  let dialog = null;
  // The open dialog's row count and Download button follow the data as it loads.
  let refreshDialog = null;
  // Where focus goes when the dialog closes: the element that opened it, or a later redraw's ⋯ button.
  let returnFocus = null;

  // The ⋯ button of a data-export element: the one on the page now, as a draw can replace it.
  function menuButton(el) {
    return el.querySelector(':scope > .export-menu');
  }

  function openDialog(el, opener) {
    const name = el.dataset.export;
    const all = el.dataset.exportAll;
    const label = el.dataset.exportName || name;
    if (!dialog) {
      dialog = document.createElement('dialog');
      dialog.className = 'export-dialog';
      dialog.setAttribute('aria-labelledby', 'export-dialog-title');
      dialog.addEventListener('click', (e) => { if (e.target === dialog) dialog.close(); });
      dialog.addEventListener('close', () => {
        refreshDialog = null;
        const target = returnFocus && returnFocus();
        returnFocus = null;
        if (target) target.focus();
      });
      document.body.append(dialog);
    }
    returnFocus = () => (opener && opener.isConnected ? opener : menuButton(el));
    dialog.innerHTML = `
      <form method="dialog" class="export-box">
        <h2 class="export-title" id="export-dialog-title"></h2>
        <fieldset><legend>File format</legend>
          <label><input type="radio" name="format" value="csv" checked> CSV</label>
          <label><input type="radio" name="format" value="xlsx"> XLSX</label>
        </fieldset>
        <fieldset class="export-rows"><legend>Rows</legend>
          <label><input type="radio" name="rows" value="shown" checked> Shown</label>
          <label><input type="radio" name="rows" value="all"> All</label>
        </fieldset>
        <p class="export-count"></p>
        <div class="export-actions">
          <button type="button" class="pill-btn" value="cancel">Cancel</button>
          <button type="button" class="pill-btn primary" value="download">Download</button>
        </div>
      </form>`;
    dialog.querySelector('.export-title').textContent = label;
    if (!all) dialog.querySelector('.export-rows').hidden = true;
    const form = dialog.querySelector('form');
    const count = dialog.querySelector('.export-count');
    const go = dialog.querySelector('[value="download"]');
    const choice = () => ({format: form.format.value, rows: form.rows.value});
    const update = () => {
      const result = rowsOf(choice().rows === 'all' && all ? all : name);
      count.textContent = rowCount(result);
      go.disabled = result.status !== 'ok' || !(result.data || []).length;
    };
    form.addEventListener('change', update);
    dialog.querySelector('[value="cancel"]').addEventListener('click', () => dialog.close());
    go.addEventListener('click', () => {
      try {
        download(name, {...choice(), all, label});
        dialog.close();
      } catch (err) {
        count.textContent = String(err.message || err);
      }
    });
    refreshDialog = update;
    update();
    if (!dialog.open) dialog.showModal();
  }

  // Closes every open menu and sets its button's aria-expanded to false; with `refocus`, focus goes to the
  // button of the menu that was open.
  function closeMenus(refocus = false) {
    document.querySelectorAll('.export-pop').forEach((m) => {
      m.remove();
      const button = menuButton(m.owner);
      if (!button) return;
      button.setAttribute('aria-expanded', 'false');
      if (refocus) button.focus();
    });
  }
  document.addEventListener('click', (e) => { if (!e.target.closest('[data-export-ui]')) closeMenus(); });
  document.addEventListener('keydown', (e) => {
    if (e.key === 'Escape' && document.querySelector('.export-pop')) closeMenus(true);
  });
  window.addEventListener('resize', () => closeMenus());
  window.addEventListener('scroll', () => closeMenus(), true);

  // One ⋯ button per data-export element; a draw that clears the element loses it, so this runs after every draw.
  function attach() {
    if (document.documentElement.hasAttribute('data-export-off')) return;
    document.querySelectorAll('[data-export]:not([data-export-menu="none"])').forEach((el) => {
      if (el.querySelector(':scope > .export-menu')) return;
      if (getComputedStyle(el).position === 'static') el.style.position = 'relative';
      el.classList.add('export-target');
      const button = document.createElement('button');
      button.type = 'button';
      button.className = 'export-menu';
      button.dataset.exportUi = '';
      button.title = 'More';
      button.setAttribute('aria-label', 'More');
      button.setAttribute('aria-haspopup', 'menu');
      const isOpen = [...document.querySelectorAll('.export-pop')].some((m) => m.owner === el);
      button.setAttribute('aria-expanded', String(isOpen));
      button.innerHTML = '<svg viewBox="0 0 20 20" aria-hidden="true"><circle cx="5" cy="10" r="1.6"/><circle cx="10" cy="10" r="1.6"/><circle cx="15" cy="10" r="1.6"/></svg>';
      button.addEventListener('click', (e) => {
        e.stopPropagation();
        const open = [...document.querySelectorAll('.export-pop')].some((m) => m.owner === el);
        closeMenus();
        if (open) return;
        const pop = document.createElement('div');
        pop.className = 'export-pop';
        pop.dataset.exportUi = '';
        pop.setAttribute('role', 'menu');
        pop.setAttribute('aria-label', 'More');
        const item = document.createElement('button');
        item.type = 'button';
        item.tabIndex = -1;
        item.setAttribute('role', 'menuitem');
        item.textContent = 'Download data';
        item.addEventListener('click', () => {
          closeMenus(true);
          openDialog(el, document.activeElement);
        });
        pop.append(item);
        // Arrow keys, Home and End move between the items; Tab leaves the menu and closes it.
        pop.addEventListener('keydown', (e) => {
          const items = [...pop.querySelectorAll('[role="menuitem"]')];
          if (e.key === 'Tab') { closeMenus(); return; }
          const next = menuIndex(e.key, items.indexOf(document.activeElement), items.length);
          if (next === null) return;
          e.preventDefault();
          items[next].focus();
        });
        // The menu lives on <body>, placed under the button, so a draw that clears the element leaves it open.
        const at = button.getBoundingClientRect();
        pop.owner = el;
        pop.style.top = `${at.bottom + 4}px`;
        pop.style.right = `${document.documentElement.clientWidth - at.right}px`;
        document.body.append(pop);
        button.setAttribute('aria-expanded', 'true');
        item.focus();
      });
      el.append(button);
    });
  }
  dash.onData(attach);
  dash.onData(() => { if (refreshDialog) refreshDialog(); });
  document.addEventListener('DOMContentLoaded', attach);
})();
