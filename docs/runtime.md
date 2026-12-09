# The page runtime

`index.html` is a fragment: markup, `<style>` and `<script>`, with no `<html>` or `<head>`. dashsmith puts it
under the top bar, full width, with [d3 v7](https://d3js.org) and `dash` already loaded.

| Call | Does |
|---|---|
| `dash.data(name)` | `{status, data, error}`; `status` is `loading`, `ok` or `error`; `data` is the rows |
| `dash.view(name)` | `{status, data, error, truncated}`: a view's rows for the current filter values; `truncated` when it hit its row cap |
| `dash.draw(name, el => …)` | draws every `data-draw="name"` element, again whenever data, parameters or the element's width change |
| `dash.calc(name, {inputs, fn})` | a dataset computed in the browser from others: `fn(...inputRows)` returns rows |
| `dash.params()` | page parameters, from the URL's query string and the defaults; a `multiple` filter is a list |
| `dash.setParams(obj[, {delay}])` | changes parameters (kept in the URL) and redraws; `null` removes one; `{delay: ms}` applies after `ms` without a further change |
| `dash.setDefaults(obj)` | parameter defaults, set before the first draw |
| `dash.setLink(fragment)` | the URL's `#fragment`, e.g. the open tab, so a shared link opens on it |
| `dash.onData(fn)` | runs after each redraw |
| `dash.colors` | the chart palette for the current light or dark theme |
| `dash.redraw()` / `dash.reload()` | draw again / fetch every dataset and view again |
| `dash.reloadViews()` | fetch every view again |
| `dash.manifest` | `{slug, title, datasets, views, filters}` |
| `dash.api(path)` | the URL of an API path, e.g. `dash.api('dashboards/sales')`, on the server or in a static copy |
| `dash.isStatic` | true on a static copy made by `dashsmith export`: nothing refreshes and there are no alerts |
| `dash.download(name, {format, rows, all, label})` | saves a view, dataset or calc as a file: `format` `csv` (default) or `xlsx`; `rows: 'all'` takes the one named by `all`; `label` names the file and the sheet. Throws when the data is not `ok`, for a `format` other than `csv` or `xlsx` and for `rows` other than `shown` (default) or `all` |

Each inline `<script>` runs in its own block scope, so two scripts may both declare `const x`. What scripts
share goes on `window`.

## Views

`dash.view('name')` reads a view of the dashboard: `views/<name>.sql`, run on the server for the current filter
values (see [query-datasets.md](query-datasets.md)). The page fetches the views it names with a literal
`dash.view('name')` on load, and again whenever a filter value changes; a newer change cancels the request in
flight. While the next rows load, `status` is `loading` and `data` keeps the previous rows, so a chart can stay on
screen. A view over a dataset whose first refresh has not finished stays `loading` until the refresh ends, then
loads. `dash.draw` runs again when a view's rows arrive.

```js
dash.draw('monthly', (el) => {
  const v = dash.view('monthly');
  if (v.status === 'error') { el.textContent = v.error; return; }
  if (!v.data) { el.textContent = 'Loading…'; return; }
  drawChart(el, v.data);
  if (v.truncated) el.append(note('Showing the first rows only'));
});
```

`dash.data` reads only `serve: browser` datasets and `dash.calc` builds only on them; a `serve: query` dataset
is read through a view. `data-export` and `dash.download` save views, datasets and calcs; a view saves the rows on
show, for the current filter values.

## Filters

A dashboard with `filters:` in `dashboard.yml` gets a filter bar above the page, one control per filter in
declaration order: a dropdown for a select (with a search box past 10 options, and Clear for a multiple one), a
preset menu with a custom range for a date range, and inputs for a date, a number or a text. The bar works in light
and dark, and on a phone it folds behind a Filters button that counts the filters set away from their default.

The values live in the URL's query string, so a link opens the same view:

| Filter | In the URL | `dash.params()` |
|---|---|---|
| select | `?year=2025` | `'2025'` |
| `multiple` select | `?region=north&region=south`; `?region=` is an explicit empty selection: everything | `['north', 'south']`; `[]` |
| date range | `?period=last_30_days` or `?period=2025-01-01..2025-03-31` | the same text |
| date, number, text | `?day=2025-03-01`, `?min_units=10`, `?supplier=acme` | the text |

A filter with no value in the URL uses its default. A control calls `dash.setParams`, and a page may call it too:
`dash.setParams({region: ['north']})` moves the bar and fetches the views again. A text or number input applies
300 ms after typing stops (Enter at once), and ticks in a multiple select apply 400 ms after the last one or when
its dropdown closes.

The server checks each value: one it does not accept (wrong type, not an option, too long) is replaced by the
filter's default before any view runs. `GET /api/dashboards/<slug>/filters?<query>` returns each filter with the
value the server accepted and its options.

## Download data

An element with `data-export` gets a ⋯ button in its top-right corner, shown on hover, with one item: Download
data. It opens a dialog to pick CSV or XLSX and saves the rows of the named view, dataset or calc.

```html
<section data-export="top_towns_shown" data-export-all="top_towns" data-export-name="Top towns">
```

| Attribute | |
|---|---|
| `data-export="name"` | the view, dataset or calc saved as "Shown": the rows the tile draws |
| `data-export-all="name"` | optional: adds a Shown / All choice; All saves this view, dataset or calc |
| `data-export-name="…"` | optional: the file and sheet name; the default is `name` |
| `data-export-menu="none"` | no button: the page calls `dash.download` from its own control |

The file is made in the browser from the rows the page already holds: CSV is UTF-8 with a BOM (Excel opens it
with the right characters), XLSX is one sheet with the column names on the first row. The file name is
`<dashboard>-<name>-<YYYY-MM-DD>.<ext>`: the name loses its accents (Țări și orașe gives `tari-si-orase`),
is lowercased, and keeps a-z and 0-9 with `-` between words; a name with no such characters left gives `data`.
The ⋯ menu works from the keyboard (arrow keys, Home, End, Escape) and the dialog returns focus to the button
when it closes. The dialog shows the row count; Download is off while the data loads, on an error and with no
rows. A view that stopped at its `max_rows` saves only the rows it returned, and the dialog says so: `100 rows:
the first only, at the view's row cap`. `dash.download` on such a view saves the same rows and gives no warning;
a page that calls it from its own control and needs the warning reads `truncated` from `dash.view(name)`.

To make "Shown" match the screen when the page filters, filter in a `dash.calc` and point `data-export` at the
calc, not at the dataset a draw function filters inside itself. A space with `export: false` in `access.yml` shows
no ⋯ button; a page's own control that calls `dash.download` still works there (see [docs/spaces.md](spaces.md)).

## Styling

dashsmith's stylesheet defines variables with light and dark values; use them or bring your own:

- colour: `--color-fg`, `--color-fg-muted`, `--color-bg`, `--color-panel`, `--color-border-line`,
  `--color-good`, `--color-bad`
- charts: `--cds-chart-1` … `--cds-chart-8`, `--cds-chart-grid`, `--cds-chart-axis`, `--cds-text-secondary`
- type and space: `--font-anthropic-serif`, `--cds-font-size-title`, `--cds-font-size-caption`,
  `--cds-gap-md`, `--cds-gap-lg`, `--cds-radius`

Scope every selector under one root element of the page: the document also holds the top bar, the sidebar and
the search palette.

## Light and dark

The theme is on `<html>` as `data-theme="light"` or `data-theme="dark"`. Each person picks auto (the system's),
light or dark with the button in the top bar, kept in their browser; until they do, `theme` in `dashsmith.yml`
decides. The variables above switch with it, and `dash.draw` runs again with the new `dash.colors`.

A colour of the page's own that differs by theme goes under the attribute, never under
`@media (prefers-color-scheme: dark)`, which follows the system and not the button:

```css
.my-dash { --accent: #2a78d6; }
:root[data-theme="dark"] .my-dash { --accent: #8aa2ff; }
```

A page that draws outside `dash.draw` listens for the change: `window.addEventListener('dashsmith:theme', …)`.
