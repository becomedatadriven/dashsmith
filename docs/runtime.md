# The page runtime

`index.html` is a fragment: markup, `<style>` and `<script>`, with no `<html>` or `<head>`. dashsmith puts it
under the top bar, full width, with [d3 v7](https://d3js.org) and `dash` already loaded.

| Call | Does |
|---|---|
| `dash.data(name)` | `{status, data, error}`; `status` is `loading`, `ok` or `error`; `data` is the rows |
| `dash.draw(name, el => …)` | draws every `data-draw="name"` element, again whenever data, parameters or the element's width change |
| `dash.calc(name, {inputs, fn})` | a dataset computed in the browser from others: `fn(...inputRows)` returns rows |
| `dash.params()` | page parameters, from the URL's query string and the defaults |
| `dash.setParams(obj)` | changes parameters (kept in the URL) and redraws |
| `dash.setDefaults(obj)` | parameter defaults, set before the first draw |
| `dash.setLink(fragment)` | the URL's `#fragment`, e.g. the open tab, so a shared link opens on it |
| `dash.onData(fn)` | runs after each redraw |
| `dash.colors` | the chart palette for the current light or dark theme |
| `dash.redraw()` / `dash.reload()` | draw again / fetch every dataset again |
| `dash.manifest` | `{slug, datasets}` |
| `dash.api(path)` | the URL of an API path, e.g. `dash.api('dashboards/sales')`, on the server or in a static copy |
| `dash.isStatic` | true on a static copy made by `dashsmith export`: nothing refreshes and there are no alerts |
| `dash.download(name, {format, rows, all, label})` | saves a dataset or calc as a file: `format` `csv` (default) or `xlsx`; `rows: 'all'` takes the dataset named by `all`; `label` names the file and the sheet. Throws when the data is not `ok`, for a `format` other than `csv` or `xlsx` and for `rows` other than `shown` (default) or `all` |

Each inline `<script>` runs in its own block scope, so two scripts may both declare `const x`. What scripts
share goes on `window`.

## Download data

An element with `data-export` gets a ⋯ button in its top-right corner, shown on hover, with one item: Download
data. It opens a dialog to pick CSV or XLSX and saves the rows of the named dataset or calc.

```html
<section data-export="top_towns_shown" data-export-all="top_towns" data-export-name="Top towns">
```

| Attribute | |
|---|---|
| `data-export="name"` | the dataset or calc saved as "Shown": the rows the tile draws |
| `data-export-all="name"` | optional: adds a Shown / All choice; All saves this dataset |
| `data-export-name="…"` | optional: the file and sheet name; the default is the dataset name |
| `data-export-menu="none"` | no button: the page calls `dash.download` from its own control |

The file is made in the browser from the rows the page already holds: CSV is UTF-8 with a BOM (Excel opens it
with the right characters), XLSX is one sheet with the column names on the first row. The file name is
`<dashboard>-<name>-<YYYY-MM-DD>.<ext>`: the name loses its accents (Țări și orașe gives `tari-si-orase`),
is lowercased, and keeps a-z and 0-9 with `-` between words; a name with no such characters left gives `data`.
The ⋯ menu works from the keyboard (arrow keys, Home, End, Escape) and the dialog returns focus to the button
when it closes. The dialog shows the row count; Download is off while the data loads,
on an error and with no rows.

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
