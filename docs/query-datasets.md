# Large datasets: serve: query, views and filters

A `serve: browser` dataset goes to the browser whole, and the page filters it there. That is right for a result
the SQL already aggregates to what the page draws. For a fact table with many filters, a `serve: query` dataset
keeps the rows on the server. The page reads **views** instead: SQL files that run on the stored rows with the
values of a standard **filter bar** bound as parameters, and return only what a tile draws.

The warehouse still sees one query per dataset per cron, however many people click. A filter change runs a view
on the store, usually in milliseconds, and identical requests share one run and one cached result.

```
dashboards/deliveries/
  dashboard.yml
  index.html
  queries/deliveries.sql     # serve: query: the cube, one row per month, unit, product and supplier
  queries/units.sql          # serve: query: a catalog of units with their region
  views/monthly.sql          # what the chart draws, for the filter values of the request
  views/monthly.py           # optional: reshapes the view's rows in Python
  views/regions.sql          # the options of the region filter
```

```yaml
# dashboard.yml
title: Deliveries
owner: ann@acme.com
refresh: "0 6 * * *"
datasets:
  deliveries: {serve: query}
  units: {serve: query}
filters:
  period: {type: date-range, default: last_12_months}
  region: {type: select, multiple: true, options: {view: regions}, label: Region}
  supplier: {type: text}
views:
  monthly: {max_rows: 5000, timeout: 10}
```

```sql
-- views/monthly.sql
SELECT d.month, sum(d.amount) AS amount, sum(d.units) AS units
FROM deliveries d
JOIN units u ON u.unit_id = d.unit_id
WHERE d.month BETWEEN :period_from AND :period_to
  AND u.region IN :region
  AND (:supplier IS NULL OR d.supplier = :supplier)
GROUP BY d.month
ORDER BY d.month
```

```html
<div class="deliveries"><div data-draw="monthly"></div></div>
<script>
  dash.draw('monthly', (el) => {
    const v = dash.view('monthly');
    if (v.status === 'error') { el.textContent = v.error; return; }
    if (!v.data) { el.textContent = 'Loading…'; return; }
    // draw v.data; v.truncated says the view hit its row cap
  });
</script>
```

## When to use serve: query

Filters on their own do not call for `serve: query`. A `serve: browser` dataset carries any number of filters:
the page draws its own controls, keeps their values in the URL with `dash.params()` / `dash.setParams()`, and
filters the rows in `dash.calc`. Filtering is then instant, transforms and alerts read the dataset, and
`dashsmith export` copies the dashboard. That is the default, and the right choice for most dashboards.

Use `serve: query` when one of these holds:

- **The result is too large to send whole.** Every viewer downloads a `serve: browser` dataset on every page
  load. Up to about 30,000 rows the page stays quick. Past about 100,000 it gets slow, on phones first. In
  between, keep it in the browser unless people open the page on phones.
- **The filter keys multiply the rows.** The browser needs one row per distinct combination of the filter keys.
  Count those combinations on the warehouse: several keys with many values each can pass the sizes above even
  when each filter is small. A stored dataset holds them all, and a view aggregates for the values picked.
- **Rows per person.** Row filters in `access.yml` apply to `serve: query` datasets only (see
  [Row access](#row-access)).

A transform is always `serve: browser`, and it cannot read a `serve: query` dataset.

## The cube pattern

A cube is a `serve: query` dataset whose SQL aggregates the fact table to the grain of the filter keys: one row
per month, unit, product and supplier, with sums and counts. Views then aggregate further for whatever the
filters pick.

- **Keep attributes out of the cube.** A key often carries many filters: a unit has a region, an institution and
  a type; a product has an ingredient, a form and a group. Put each in a catalog, its own small `serve: query`
  dataset keyed like the cube, and join it in the view. The cube keeps one column per key, not one per attribute.
- **Store sums and counts, not ratios.** A view re-aggregates, so an average stored per row comes out wrong.
  Store `sum(amount)` and `sum(units)` and compute the weighted price as `sum(amount) / sum(units)` in the view.
- **Count it first.** The cube's row count is the number of distinct key combinations. Run
  `SELECT count(*) FROM (SELECT DISTINCT month, unit_id, product_id, supplier_id FROM …)` on the warehouse before
  building. Too many rows: coarsen a key (month instead of day), split by year into several datasets, or read the
  finest grain through a [raw-row view](#raw-row-views).

```sql
-- queries/deliveries.sql: the cube
SELECT toStartOfMonth(delivered_at) AS month, unit_id, product_id, supplier,
       sum(amount) AS amount, sum(units) AS units, count() AS deliveries
FROM warehouse.deliveries
GROUP BY month, unit_id, product_id, supplier

-- queries/units.sql: a catalog
SELECT unit_id, unit_name, region, institution FROM warehouse.units
```

## Stores

Every dataset, `serve: browser` and `serve: query` alike, is stored in a store, one table per dataset with a
metadata table beside them. A refresh streams the source's result into a staging table in batches, so a large
result never sits in memory whole, then swaps it in at once: readers see the previous rows until the swap, and a
failed refresh keeps them.

With no `stores` in `dashsmith.yml`, a project has one DuckDB store named `local`, the file
`<cache_dir>/dashsmith.duckdb`. To store datasets elsewhere:

```yaml
# dashsmith.yml
stores:
  local:
    type: duckdb
  ch_cache:
    type: clickhouse
    host: ${CLICKHOUSE_HOST}
    database: dashsmith_cache
    user: dashsmith_writer
    password: ${CLICKHOUSE_WRITER_PASSWORD}
    secure: true
store: local               # the default store; required when there are several
```

```yaml
# dashboard.yml
datasets:
  deliveries: {serve: query, store: ch_cache}
```

- A dataset is stored on its `store`, else on the default. Naming a store `dashsmith.yml` does not define is an
  error.
- A view runs on the store of the datasets it reads, so they must all be on one store.
- Column types follow the values: booleans, integers, other numbers as floats, ISO dates from 1900 to 2299 as
  dates, other text as strings, lists and objects as JSON. A column with mixed values widens: integers and floats
  to float, dates and strings to string, anything else to JSON. Timestamps are strings; cast them in a view.
- Each stored table is named `<dashboard>__<dataset>` (with a hash when that passes 54 bytes). Views never use
  that name: they name the dataset.
- While a store cannot be read, the home page and the dashboard pages stay up: each of its datasets shows "the
  store could not be read", and the views over it answer an error until the store is back.

### duckdb

| Option | Default | |
|---|---|---|
| `path` | `<cache_dir>/dashsmith.duckdb` | relative to the project folder |

One process holds a DuckDB file: a second `dashsmith serve` or `export` on the same file stops with
`<path> is in use by another dashsmith process`. View SQL runs with external access off and no extensions
loaded, so it reads only the stored tables. Mount `cache_dir` on a volume (the image's `/data`) so a restart
serves the last results at once.

### clickhouse

Needs the `clickhouse` extra.

| Option | Default | |
|---|---|---|
| `host` | required | |
| `database` | required | must exist |
| `port` | 8123, or 8443 with `secure` | the HTTP interface |
| `secure` | `false` | HTTPS |
| `user` / `password` | `default` / empty | a writer account, separate from the sources' read-only one |
| `max_execution_time` | 900 | seconds, for each of the store's own requests |

The account needs to create, alter, exchange, rename, drop, insert into and select from tables in `database`,
and nothing outside it. Views run on the same account with `readonly=2`, `max_execution_time` set to the view's
timeout and `log_comment` set to `dashsmith:<dashboard>/view:<view>`.

- A refresh loads a staging table of its own, `_dashsmith_staging_<hash>_<random>`, and swaps it in with
  `EXCHANGE TABLES`, which needs an Atomic database, the default engine. Every write gets a version no other
  write has, so a cached view result never pairs one write's version with another's rows.
- Run one process that writes each ClickHouse store: one `dashsmith serve`, and no `dashsmith export` refreshing
  the same store at the same time. Each write of a second writer still lands whole, and the metadata kept is
  that of the last swap, but two refreshes of one dataset that swap within moments of each other can leave
  metadata that describes the other's rows, and reads of that dataset may fail until its next refresh.
  `dashsmith validate --run` writes under names of its own and is safe alongside.
- The tables are plain MergeTree, not replicated. Use a single server, or a setup where reads reach the server
  that holds the tables, not a multi-replica cluster behind a load balancer.
- Under `readonly=2`, table functions still run. Deny the writer account `URL`, `REMOTE`, `FILE` and similar
  table functions, so a view reads only the stored tables.
- Dates are stored as Date32 (1900–2299), and date filter values bind as Date32 too.

### postgres

Needs the `postgres` extra.

| Option | Default | |
|---|---|---|
| `dsn`, or `host`, `port`, `dbname`, `user`, `password`, `sslmode` | as for the postgres source | a writer account |
| `schema` | required | must exist |
| `statement_timeout` | 900 | seconds, for each of the store's own statements |

The account needs `USAGE` and `CREATE` on `schema` (`GRANT USAGE, CREATE ON SCHEMA dashsmith_cache TO
dashsmith_writer`). A refresh loads the staging table with `COPY`, replaces the dataset's table and writes its
metadata in one transaction, holding an advisory lock on the dataset, so two processes never write it at once.
Views run on a connection of their own, in a `READ ONLY` transaction with `statement_timeout` set to the view's
timeout and `search_path` set to `schema`.

- Postgres truncates a column name longer than 63 bytes, and two keys that share their first 63 bytes fail the
  refresh.
- `sum()` of a bigint comes back as numeric, so a view reports it as float. Cast when you need int:
  `sum(units)::bigint`.
- Store connections show as `dashsmith:store/<name>` in `pg_stat_activity`; a view shows as
  `dashsmith:<dashboard>/view:<view>`.
- The writer transaction sets `idle_in_transaction_session_timeout=0` for itself, so a source that pauses between
  batches does not end it.

### A store of your own

A store is a class registered under the `dashsmith.stores` entry points, like a source plugin; see
[sources.md](sources.md#a-store-of-your-own).

### JSON cache files

At start-up, `serve` and `export` import the cache files a `cache_dir` holds as
`<cache_dir>/<dashboard>/<dataset>.json`, for each dataset of the loaded dashboards that its store has nothing
recorded for. The rows and the refresh
times come over as they were, so nothing looks stale or refreshes early. Each imported file moves to
`<cache_dir>/_imported/<dashboard>/<dataset>.json`; a file that cannot be imported is logged and stays where it
is, and its dataset refreshes as if it had no result.

## Views

A view is `views/<name>.sql`: one `SELECT` in the SQL of the store it runs on. It reads the dashboard's datasets
by their names, as tables, and may join them. `serve: browser` datasets are readable too: they are in the same
store. The page reads it with `dash.view('<name>')`; the page never sends SQL.

| Write | Binds |
|---|---|
| `:supplier` | the single value of filter `supplier`, typed; `NULL` when it has none |
| `region IN :region` | a `multiple` filter: true for every row when nothing is selected |
| `region NOT IN :region` | the same, negated; also true for every row when nothing is selected |
| `:period_from`, `:period_to` | a date range named `period`: both dates, inclusive |

- **A filter reaches a view only where its SQL writes it.** dashsmith adds no `WHERE` of its own, so a view that
  ignores a filter shows every value of it.
- **Values never enter the SQL text.** Each `:name` becomes the store's own bind syntax (DuckDB `$name`, ClickHouse
  `{name:Type}`, Postgres `%(name)s`), with the type of the filter, and the values travel as driver parameters.
  `:name` inside a string, a quoted name or a comment is left alone.
- A multi-select is written `<column> IN :name` as a whole condition, without parentheses: `IN (:name)`, a
  multi-select anywhere else, and a single value after `IN` are errors. A date range used whole (`:period`) is an
  error; use `:period_from` and `:period_to`.
- A single select or a date range that a view uses needs a `default`, so it is never `NULL`. A text, number or
  date filter with no value binds `NULL`: write `(:supplier IS NULL OR supplier = :supplier)`.
- One statement per view.
- A view never names a stored table (`<dashboard>__<dataset>`), a staging table (`…__staging`,
  `_dashsmith_staging_…`) or the metadata table (`_dashsmith_datasets`): it is refused. Name the dataset.

### Settings

Per view, in `dashboard.yml`, all optional:

```yaml
views:
  monthly:
    description: Amount and units per month.
    max_rows: 5000             # the most rows it returns
    timeout: 10                # seconds
  lots:
    source: warehouse          # a raw-row view; see below
    max_per_minute: 10
```

Project defaults, in `dashsmith.yml`:

```yaml
views:
  max_rows: 50000              # default 50000
  timeout: 30                  # seconds, default 30
  workers: 4                   # threads that run views, default 4
  cache_entries: 512           # results kept, default 512
  cache_rows: 500000           # rows those results hold in all, default 500000
```

- **Cap.** A view returns at most `max_rows` rows; `truncated` is true when there were more. Aggregate in SQL so it
  never is.
- **Timeout.** A view running past its timeout is cancelled on the store and answers
  `view <name> timed out after <n> s`.
- **Cache.** Results are kept by view, filter values, the person's row access and the version of each dataset
  read; a refresh of a dataset makes its views run again. Identical requests in flight share one run. The cache
  keeps the most recently used results, at most `cache_entries` of them and `cache_rows` rows in all, which bounds
  its memory; a single result of more than `cache_rows` rows is served but not kept.
- **Own threads.** Views run in their own pool, so a burst of clicks never delays a refresh, and a refresh never
  blocks a click.
- **Errors.** A failing view answers `view <name> failed (error 1a2b3c4d)`; the log holds the full error under
  that id, since it can name tables and quote values. `dashsmith validate --run` prints it in full.

### View transforms

`views/<name>.py` next to `views/<name>.sql` reshapes the view's rows in Python, for what SQL does badly (a
forecast, a model, rules over the rows):

```python
def build(rows, params):  # rows: the view's rows as dicts; params: the filter values, by filter name
    return [{**r, "price": r["amount"] / r["units"] if r["units"] else None} for r in rows]
```

It returns a list of dicts. Files starting with `_` are helper modules the transforms import
(`from ._model import fit`).

### The endpoint

`GET /api/dashboards/<dashboard>/views/<view>?<filter values>` returns
`{name, status, rows, truncated, max_rows, error}`. It checks space access as the dataset endpoint does, and reads
the filter values from the query string as the page's URL writes them.

## Filters

`filters:` in `dashboard.yml` declares the filters, in display order. dashsmith renders them as a filter bar above
the page, keeps their values in the URL and checks every value on the server.

```yaml
filters:
  year:     {type: select, options: {view: years}, default: latest}
  region:   {type: select, multiple: true, options: {view: regions}}
  unit:     {type: select, multiple: true, options: {view: units_in_region}}
  channel:  {type: select, values: [retail, hospital], default: retail}
  period:   {type: date-range, default: last_12_months}
  day:      {type: date}
  min_units: {type: number, value: int}
  supplier: {type: text, label: Supplier name}
```

| Key | |
|---|---|
| `type` | `select`, `date-range`, `date`, `number` or `text` |
| `multiple` | a select of several values |
| `values` | a select's fixed options |
| `options` | `{view: <name>}`: a select's options from a view |
| `value` | the bound type: `int`, `float`, `string` or `date` |
| `default` | the value when the URL has none, or an invalid one |
| `label` | the text shown; default the filter's name |

- **Types.** A number is a float unless `value: int`; a date and a date range bind dates; a text binds a string.
  A select binds its `value`, else the type of its options view's first column, else string.
- **Options views.** The first column is the value, an optional second one the label. An options view may use the
  filters declared before it, which gives dependent options: `units_in_region` writes `WHERE region IN :region`,
  so picking a region narrows the units. Each options view belongs to one filter. Options views read datasets
  through the person's row access like any view, so nobody is offered a value they cannot see.
- **Defaults.** A value, or a list for a `multiple` select. A select with options also takes `latest` (the
  largest option) or `first`. A date range takes a preset or `<from>..<to>`.
- **Presets:** `last_7_days`, `last_30_days`, `last_90_days`, `last_12_months`, `this_month`, `last_month`,
  `this_year`, `last_year`, `year_to_date`, counted from today in the dashboard's `timezone`.
- **Checked on the server.** A value of the wrong type, outside a select's options, too long (200 characters) or
  too many (1,000) falls back to the default and never reaches SQL.

The URL holds each filter as a query parameter: `?region=north&region=south` for a multiple select (`region=`,
empty, is an explicit "everything"), `?period=last_30_days` or `?period=2025-01-01..2025-03-31` for a date range.
A link with filters opens the same view. A page reads them with `dash.params()` and changes them with
`dash.setParams()`, and the bar follows; see [runtime.md](runtime.md#filters).

## Row access

`row_filters` in `access.yml` limits the rows of `serve: query` datasets per person: a view reads each listed
dataset through a CTE of the dataset's name that keeps only that person's rows. See
[spaces.md](spaces.md#row-access) for the rules and for what they protect.

## Raw-row views

Some questions sit below the cube's grain: lot numbers, single deliveries, a raw export. A view with
`source: <source>` in `dashboard.yml` runs on that warehouse source instead of the store, with the same bound
parameters, row cap and timeout. It is the one path where a click reaches the warehouse, and it is visible in
`dashboard.yml` and in the warehouse's query log (`dashsmith:<dashboard>/view:<view>`).

```yaml
views:
  lots:
    source: warehouse
    max_rows: 1000
    max_per_minute: 10         # default 10
```

- The source is a ClickHouse or Postgres source; a raw-row view reads warehouse tables, not the dashboard's
  datasets.
- Results are cached for 60 s: the warehouse data behind them has no version to key on.
- It runs at most `max_per_minute` times a minute, counted across everyone; a cached or shared result does not
  count. Past that it answers `view <name> runs at most <n> times a minute; try again shortly`.
- It is refused to anyone a row filter covers: dashsmith cannot shadow warehouse tables.
- On ClickHouse it runs with `readonly=1`, as source queries do. When the account is a readonly profile
  (`readonly_user: true`, or after the server refuses the settings once), dashsmith retries without its settings.
  The view then has no server-side `max_execution_time`, and a query that times out on the client keeps running on
  the server. Give that account a server-side `max_execution_time` in its profile.
- On Postgres it runs on a connection of its own, in a read-only transaction with `statement_timeout` set to the
  view's timeout.

## What validate checks

`dashsmith validate` fails on:

- a page reading `dash.data` of a `serve: query` dataset, or `dash.view` of a view that does not exist;
- a transform or an alert reading a `serve: query` dataset, a transform declared `serve: query`;
- a dataset on a store `dashsmith.yml` does not define, or named like a staging table (`…__staging`);
- a view naming a stored table, a staging table or the metadata table; a view of several statements; a view
  reading datasets on different stores;
- a `:name` that is no declared filter, a multi-select outside `<column> IN :name`, `IN (:name)`, a single value
  after `IN`, a date range used whole, a single select or date range used with no default;
- a filter of an unknown type, a select with neither `values` nor `options`, `options` naming no view, a
  default or a value that is not of the filter's type, an options view used by two filters or using its own
  filter or one declared after it;
- a raw-row view on a source that is not defined or runs no views, or that reads the dashboard's datasets;
- `row_filters` listing a dataset that does not exist, a `serve: browser` one, or one on a store that cannot
  filter rows, and `row_filters` with `auth.mode: none`.

`dashsmith validate --run` also refreshes every dataset, runs every options view as the filters resolve to their
defaults, then every other view but the raw-row ones with those values, printing rows and timing and the full
text of any error. An
options view whose first column has another type than its filter's `value` fails. Datasets on a DuckDB store run
into an in-memory database, so the project's file stays closed; datasets on a ClickHouse or Postgres store are
written under the dashboard name `dashsmith_validate__<dashboard>` and dropped at the end. For each store holding
a row-filtered dataset it checks that a CTE hides the table it is named after, as row filters need.
