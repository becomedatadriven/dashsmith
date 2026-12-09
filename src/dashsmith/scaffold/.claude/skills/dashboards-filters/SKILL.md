---
name: dashboards-filters
description: "Use when a dashboard needs filters, a dataset too large for the browser, serve: query, views, or per-person row access in access.yml."
---

# Filters, views and large datasets

A `serve: query` dataset stays on the server. The page reads `views/<name>.sql`, run on the stored rows with the
values of the filter bar bound, through `dash.view('<name>')`. docs/query-datasets.md in the dashsmith repo is the
reference; this is how to work with it.

## Decide what is serve: query

- **Filters alone never call for `serve: query`.** A `serve: browser` dataset (the default) carries any number of
  filters: the page draws its own controls, keeps their values in the URL with `dash.params()` /
  `dash.setParams()`, and filters in `dash.calc`. Transforms, alerts and `dashsmith export` read it. Most
  dashboards work this way, and a dashboard that already does needs no change.
- **Use `serve: query`** only when one of these holds:
  - the result is too large to send whole. Up to about 30,000 rows stays in the browser. Past about 100,000 it goes
    on the server. In between, keep it in the browser unless people open the page on phones;
  - the distinct combinations of the filter keys, counted on the warehouse, pass those sizes;
  - only some people may see some rows (`row_filters`).
- **What `serve: query` costs.** Transforms and alerts cannot read it. A dashboard with views or `filters:` is left
  out of `dashsmith export`. Each filter change is a request to the server.
- **Build a cube.** Aggregate the fact table to the grain of the filter keys (month, unit, product, supplier) with
  sums and counts. Store `sum(amount)` and `sum(units)`, never a price or a share: views re-aggregate, and
  `sum(amount) / sum(units)` in the view is the right weighted price.
- **Keep attributes in catalogs.** A unit's region, institution and type go in a small `serve: query` dataset keyed
  by unit, joined in the view. The cube keeps one column per key.
- **Count before building.** The cube's rows are its distinct key combinations: count them on the warehouse.
  Too many: coarsen a key, split by year, or read the finest grain through a raw-row view.

## Write it

```yaml
# dashboard.yml
datasets:
  deliveries: {serve: query}
  units: {serve: query}
filters:                                   # display order
  period: {type: date-range, default: last_12_months}
  region: {type: select, multiple: true, options: {view: regions}}
  unit:   {type: select, multiple: true, options: {view: units_in_region}}
  supplier: {type: text}
views:                                     # optional per view
  monthly: {max_rows: 5000, timeout: 10}
```

```sql
-- views/monthly.sql: one SELECT, datasets named as tables
SELECT d.month, sum(d.amount) AS amount, sum(d.units) AS units
FROM deliveries d
JOIN units u ON u.unit_id = d.unit_id
WHERE d.month BETWEEN :period_from AND :period_to
  AND u.region IN :region
  AND d.unit_id IN :unit
  AND (:supplier IS NULL OR d.supplier = :supplier)
GROUP BY d.month ORDER BY d.month

-- views/regions.sql: options: first column the value, optional second the label
SELECT DISTINCT region FROM units ORDER BY region

-- views/units_in_region.sql: dependent options use the filters declared before it
SELECT unit_id, unit_name FROM units WHERE region IN :region ORDER BY unit_name
```

```html
<div class="deliveries"><div data-draw="monthly"></div></div>
<script>
  dash.draw('monthly', (el) => {
    const v = dash.view('monthly');           // {status, data, error, truncated}
    if (v.status === 'error') { el.textContent = v.error; return; }
    if (!v.data) { el.textContent = 'Loading…'; return; }
    // draw v.data; while the next rows load, v.data keeps the previous ones
  });
</script>
```

- A filter reaches a view only where its SQL writes it. `:name` is one value; `<column> IN :name` is a `multiple`
  select, true for every row when nothing is selected (never `IN (:name)`); a date range `period` is
  `:period_from` and `:period_to`, inclusive dates.
- A single select or a date range used in a view needs a `default`. A text, number or date filter with no value
  is `NULL`: write `(:x IS NULL OR col = :x)`.
- Never write a filter value into SQL text, and never name a stored table (`<dashboard>__<dataset>`): name the
  dataset.
- Name views with a literal string, `dash.view('monthly')`: the page fetches only the views it names that way.
  `dash.data` of a `serve: query` dataset is an error.
- Aggregate in the view so it returns what the tile draws, well under its `max_rows` (default 50000). When it
  hits the cap, `truncated` is true; show that rather than a silently partial chart.
- `views/<name>.py` with `build(rows, params)` reshapes a view's rows in Python.
- Filter types: `select` (`values: [...]` or `options: {view: …}`, `multiple`), `date-range` (presets
  `last_7_days`, `last_30_days`, `last_90_days`, `last_12_months`, `this_month`, `last_month`, `this_year`,
  `last_year`, `year_to_date`, or `<from>..<to>`), `date`, `number` (`value: int` for whole numbers), `text`. A
  select with options takes `default: latest` or `first`.
- Draw no filter controls of your own: dashsmith renders the bar. A page may still set a filter with
  `dash.setParams({region: ['north']})`, e.g. on a click on a chart.

## Stores

Datasets are stored in DuckDB (`.cache/dashsmith.duckdb`) unless `dashsmith.yml` defines `stores:`. A dataset
picks another with `store: <name>`. A view runs on the store of the datasets it reads, so they must share one.
The view's SQL dialect is that store's: DuckDB, ClickHouse or Postgres. Store setup (writer accounts, what each
engine needs) is in docs/query-datasets.md; it is an operator's change, not a dashboard's.

## Row access per person

`row_filters` in `access.yml` limits the rows of `serve: query` datasets per person. Like space rules, it lives
there and nowhere else: never filter rows for access in the page or in view SQL.

```yaml
row_filters:
  region:                          # a column of every dataset listed
    datasets: [deliveries, units]  # names, or <dashboard>/<dataset>; required
    values:
      north-team: [north]          # group, email, "@domain" or service token
      ann@acme.com: [north, centre]
    unmatched: deny                # deny (default): no rows for anyone listed nowhere; all: every row
```

- Every view reading a listed dataset, options views included, sees only the person's rows. Admins see all.
- Several entries matching one person give the union of their values; several row filters on a dataset must all
  pass.
- Listed datasets must be `serve: query` and have the column; a refresh without it fails. Keep the access key in
  the cube itself, even when a catalog has it too, and list every dataset that holds restricted rows. A browser
  dataset would reach the browser whole.
- People a row filter covers cannot run raw-row views (`views.<name>.source`).
- State in the pull request who gains and who loses rows, as for space rules.

## Test it

1. `dashsmith validate`: every `:name` is a declared filter used in its right form, single selects and date
   ranges in views have defaults, pages read only existing views, `row_filters` lists `serve: query` datasets.
2. `dashsmith validate --run <folder>`: refreshes the datasets, runs every options view and every view with the
   default filter values, and prints rows, timing and the full error of a failing view.
3. `dashsmith serve --only <folder>` and open the page: change each filter, pick nothing in a multiple select,
   pick a range with no data, and check the phone width, where the bar folds behind a Filters button.

## Why is a view failing or empty?

- `view <name> failed (error 1a2b3c4d)` on the page: the log has the full error under that id, or run
  `dashsmith validate --run <folder>`.
- `dataset <name> has not loaded yet`: its first refresh failed; see the dataset's error. While the first refresh
  is still running, the view shows as loading and loads when the refresh ends.
- Empty for one person only: a row filter covers them; check their entries under `row_filters`.
- A filter seems ignored: the view's SQL does not write `:name`, or the URL value was invalid and its default
  applied (`/api/dashboards/<folder>/filters?<query>` shows the values the server accepted).
- `timed out after N s`: aggregate more in the cube, or raise `timeout` for that view.
