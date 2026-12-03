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

Each inline `<script>` runs in its own block scope, so two scripts may both declare `const x`. What scripts
share goes on `window`.

## Styling

dashsmith's stylesheet defines variables with light and dark values; use them or bring your own:

- colour: `--color-fg`, `--color-fg-muted`, `--color-bg`, `--color-panel`, `--color-border-line`,
  `--color-good`, `--color-bad`
- charts: `--cds-chart-1` … `--cds-chart-8`, `--cds-chart-grid`, `--cds-chart-axis`, `--cds-text-secondary`
- type and space: `--font-anthropic-serif`, `--cds-font-size-title`, `--cds-font-size-caption`,
  `--cds-gap-md`, `--cds-gap-lg`, `--cds-radius`

Scope every selector under one root element of the page: the document also holds the top bar, the sidebar and
the search palette.
