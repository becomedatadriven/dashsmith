# Configuration

A project is a folder with a `dashsmith.yml` and a `dashboards/` folder. `dashsmith init` creates one.

## dashsmith.yml

Any value may read the environment: `${VAR}` fails when `VAR` is unset, `${VAR:-default}` falls back. Secrets
belong in the environment, not in the file.

| Key | Default | Meaning |
|---|---|---|
| `title` | `Dashboards` | The home page title and the browser tab |
| `repo_url` | none | A link in the top bar; a GitHub URL shows the GitHub mark |
| `theme` | `auto` | What people see until they pick a theme with the top bar's button: `auto` (the system's), `light` or `dark` |
| `dashboards_dir` | `dashboards` | Relative to the file |
| `cache_dir` | `.cache` | Where results are stored; `DASHSMITH_CACHE_DIR` overrides it |
| `default_source` | the only source, if there is one | The source `queries/<name>.sql` runs on |
| `sources` | none | Name → `{type, ...options}`; see [sources.md](sources.md) |
| `auth` | `{mode: none}` | See [auth.md](auth.md) |
| `scheduler` | `true` | `false` refreshes only at start-up and on "Refresh now" |
| `public_url` | none | The URL people open the app at; alert messages link to it. Required once any dashboard has an alert |
| `notifiers` | none | Name → `{type, ...options}`: where alerts are delivered (`log`, `slack`, plugins); see [alerts.md](alerts.md) |

## Environment

| Variable | Default | Meaning |
|---|---|---|
| `DASHSMITH_CONFIG` | `./dashsmith.yml` | The project file |
| `DASHSMITH_HOST` / `DASHSMITH_PORT` | `127.0.0.1` / `8000` | Where `dashsmith serve` listens (the image: `0.0.0.0`) |
| `DASHSMITH_CACHE_DIR` | `cache_dir` | Where results are stored (the image: `/data`) |

## A dashboard

```
dashboards/<folder>/          # the folder name is the URL: /d/<folder>/
  dashboard.yml
  index.html
  queries/<name>.sql          # dataset <name> on default_source
  queries/<name>.<source>.sql # dataset <name> on <source>
  transforms/<name>.py        # dataset <name> computed in Python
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
alerts:                        # one entry per alerts/<name>.py; see alerts.md
  over_budget:
    notify: [data-alerts]      # notifier names from dashsmith.yml
    owners: [ann@acme.com]     # optional: mentioned in FIRING and reminders
    remind_every: 24h          # optional: 30m, 4h, 1d or never (default 24h)
```

`timezone` is an IANA name; a cron in it follows daylight saving, so `0 5 * * *` with
`America/Los_Angeles` runs at 05:00 there all year. The top bar shows the next run in UTC.

`sources` runs one query file on several sources, one dataset per source named `<query>_<source>`.
For the same tables in several databases (regions, shards, one database per customer); each refreshes and fails on its own, so one unreachable database leaves the others' rows on the page.

Folder names are lowercase letters, digits and `-`; dataset names are `snake_case`. A query is one statement
without `FORMAT`.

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
