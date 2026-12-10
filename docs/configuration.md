# Configuration

A project is a folder with a `dashsmith.yml` and a `dashboards/` folder. `dashsmith init` creates one.

## dashsmith.yml

Any value may read the environment: `${VAR}` fails when `VAR` is unset, `${VAR:-default}` falls back. Secrets
belong in the environment, not in the file.

| Key | Default | Meaning |
|---|---|---|
| `title` | `Dashboards` | The home page title and the browser tab |
| `repo_url` | none | A link in the top bar; a GitHub URL shows the GitHub mark. With it, the alerts page links each alert to its code: see [alerts.md](alerts.md#source-links) |
| `repo_ref` | `main` | The branch, tag or commit those source links open |
| `repo_dir` | none: `dashsmith.yml` is at the repository's root | The project folder's path inside the repository, e.g. `analytics` for `analytics/dashsmith.yml`; no `..` |
| `theme` | `auto` | What people see until they pick a theme with the top bar's button: `auto` (the system's), `light` or `dark` |
| `dashboards_dir` | `dashboards` | Relative to the file |
| `cache_dir` | `.cache` | The default store's file, `dashsmith.duckdb`, and alert state, `_alerts/`; `DASHSMITH_CACHE_DIR` overrides it |
| `default_source` | the only source, if there is one | The source `queries/<name>.sql` runs on |
| `sources` | none | Name → `{type, ...options}`; see [sources.md](sources.md) |
| `stores` | one DuckDB file, `<cache_dir>/dashsmith.duckdb` | Name → `{type, ...options}`: where datasets are stored (`duckdb`, `clickhouse`, `postgres`, plugins); see [query-datasets.md](query-datasets.md#stores) |
| `store` | the only store, if there is one | The store a dataset is on when it names none; required with several stores |
| `views` | see below | Defaults for every view: `max_rows` (50000), `timeout` (30 s), `workers` (4 threads), `cache_entries` (512 results), `cache_rows` (500000 rows across those results) |
| `agent` | none | `{type, ...options}`: the agent harness that answers questions about the dashboards; see [agents.md](agents.md) |
| `auth` | `{mode: none}` | See [auth.md](auth.md) |
| `scheduler` | `true` | `false` refreshes only at start-up and on "Refresh now" |
| `public_url` | none | The URL people open the app at; alert messages link to it. Required once any dashboard has an alert |
| `notifiers` | none | Name → `{type, ...options}`: where alerts are delivered (`log`, `slack`, plugins); see [alerts.md](alerts.md) |

## Environment

| Variable | Default | Meaning |
|---|---|---|
| `DASHSMITH_CONFIG` | `./dashsmith.yml` | The project file |
| `DASHSMITH_HOST` / `DASHSMITH_PORT` | `127.0.0.1` / `8000` | Where `dashsmith serve` listens (the image: `0.0.0.0`) |
| `DASHSMITH_CACHE_DIR` | `cache_dir` | The cache folder (the image: `/data`) |

## A dashboard

```
dashboards/<folder>/          # the folder name is the URL: /d/<folder>/
  dashboard.yml
  index.html
  queries/<name>.sql          # dataset <name> on default_source
  queries/<name>.<source>.sql # dataset <name> on <source>
  transforms/<name>.py        # dataset <name> computed in Python
  views/<name>.sql            # a view: SQL over the stored datasets, run per filter change; see query-datasets.md
  views/<name>.py             # optional: reshapes the rows of view <name>
  alerts/<name>.py            # a check that notifies when it fires; see alerts.md
```

`dashboard.yml`:

```yaml
title: Revenue
description: One line on the home page.
owner: ann@acme.com
refresh: "30 7 * * *"          # cron for every dataset
timezone: Europe/London        # the crons are wall-clock times here (default UTC)
datasets:
  daily:
    description: One row per day and platform.
    stale_after_hours: 30      # the page flags older data (default 30)
  monthly:
    refresh: "0 9 2 * *"       # this dataset's own cron
  orders:
    sources: [eu, us]          # queries/orders.sql on each source: datasets orders_eu and orders_us
  deliveries:
    serve: query               # browser (default): the page downloads the rows; query: views read them
    store: ch_cache            # the store it is on (default: `store` in dashsmith.yml)
filters:                       # the filter bar; see query-datasets.md
  period: {type: date-range, default: last_12_months}
views:                         # optional settings per view
  monthly: {max_rows: 5000, timeout: 10}
alerts:                        # one entry per alerts/<name>.py; see alerts.md
  over_budget:
    notify: [data-alerts]      # notifier names from dashsmith.yml
    owners: [ann@acme.com]     # optional: mentioned in FIRING and reminders
    remind_every: 24h          # optional: 30m, 4h, 1d or never (default 24h)
```

Per dataset, all optional:

| Key | Default | |
|---|---|---|
| `description` | none | What one row is |
| `refresh` | the dashboard's | Its own cron |
| `stale_after_hours` | 30 | The page flags older data |
| `sources` | the file's source | Runs the query on each source listed, one dataset each |
| `serve` | `browser` | `browser`: the page downloads the rows; `query`: they stay on the server and views read them |
| `store` | `store` in `dashsmith.yml` | The store that holds its rows |

`timezone` is an IANA name; a cron in it follows daylight saving, so `0 5 * * *` with
`America/Los_Angeles` runs at 05:00 there all year. The top bar shows the next run in UTC.

`sources` runs one query file on several sources, one dataset per source named `<query>_<source>`.
For the same tables in several databases (regions, shards, one database per customer); each refreshes and fails on its own, so one unreachable database leaves the others' rows on the page.

Folder names are lowercase letters, digits and `-`; dataset names are `snake_case` and never end in
`__staging`. A query is one statement without `FORMAT`.

`serve: query` keeps a dataset on the server: the page reads it through views, never whole. It suits a result too
large for the browser and fact tables with many filters; [query-datasets.md](query-datasets.md) covers views,
filters, stores and row access. A transform is always `serve: browser` and reads `serve: browser` datasets only.

## Where results are kept

Every dataset's last result is a table in a store, with its refresh times and last error. With no `stores` in
`dashsmith.yml`, that is one DuckDB file, `<cache_dir>/dashsmith.duckdb`. Alert state sits beside it, in
`<cache_dir>/_alerts/`. Mount `cache_dir` on a volume (the image's `/data`) so a restart serves the last results
at once and keeps open alerts.

At start-up, cache files in the per-dataset layout `<cache_dir>/<dashboard>/<dataset>.json` are imported into
the store for each dataset it has no result for, and moved to `<cache_dir>/_imported/`; see
[query-datasets.md](query-datasets.md#json-cache-files).

## When datasets run

- On each dataset's cron.
- At start-up, every dataset with no result, a changed query or transform, or a missed scheduled run.
- On "Refresh now" (`POST /api/dashboards/<folder>/refresh`): every dataset of the dashboard.
- A transform after its inputs, and again whenever one of them is refreshed.
- An alert after a refresh in which one of its inputs ran, once the transforms are done.

One dataset runs at a time. A failed run keeps serving the last good rows and shows the error.

## Transforms

```python
INPUTS = ["daily", "targets"]  # datasets it reads


def build(daily, targets):  # each is a list of dicts
    return [...]  # a list of dicts
```

Files starting with `_` are helper modules (`from ._model import fit`), not datasets. Packages they import go in
your image (`RUN pip install numpy`).
