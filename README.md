<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/becomedatadriven/dashsmith/main/.github/assets/logo-dark.svg">
    <img alt="dashsmith" src="https://raw.githubusercontent.com/becomedatadriven/dashsmith/main/.github/assets/logo-light.svg" height="56">
  </picture>
</p>

<h3 align="center">Dashboards as code that your coding agent writes.</h3>

<p align="center">
  <a href="https://pypi.org/project/dashsmith/"><img alt="PyPI" src="https://img.shields.io/pypi/v/dashsmith.svg"></a>
  <a href="https://pypi.org/project/dashsmith/"><img alt="Python versions" src="https://img.shields.io/pypi/pyversions/dashsmith.svg"></a>
  <a href="https://github.com/becomedatadriven/dashsmith/actions/workflows/ci.yml"><img alt="CI" src="https://github.com/becomedatadriven/dashsmith/actions/workflows/ci.yml/badge.svg"></a>
  <a href="https://github.com/becomedatadriven/dashsmith/blob/main/LICENSE"><img alt="License" src="https://img.shields.io/badge/license-Apache%202.0-blue.svg"></a>
</p>

<p align="center">
  <a href="https://becomedatadriven.github.io/dashsmith/"><b>Live demo</b></a> ·
  <a href="https://github.com/becomedatadriven/dashsmith/tree/main/docs"><b>Docs</b></a> ·
  <a href="docs/comparison.md"><b>How it compares</b></a>
</p>

Each dashboard is a folder: SQL files, one HTML page, optional Python and alerts. Your coding agent writes the
whole folder in one pull request, you review it like code, and a service account runs the queries on a schedule,
so the page loads at once for everyone behind your login and nobody needs warehouse access. A dashboard built as a
claude.ai artifact moves over with its page unchanged.

<p align="center">
  <a href="https://becomedatadriven.github.io/dashsmith/"><img alt="The demo: a home page of dashboards in spaces, a UK house prices dashboard, the switch to dark mode, and search to the US flights and GitHub dashboards" src="https://raw.githubusercontent.com/becomedatadriven/dashsmith/main/.github/assets/demo.gif" width="900"></a>
</p>

<table>
  <tr>
    <td width="33%" align="center"><a href="https://becomedatadriven.github.io/dashsmith/d/uk-house-prices/"><picture><source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/becomedatadriven/dashsmith/main/.github/assets/housing-dark.png"><img alt="UK house prices dashboard" src="https://raw.githubusercontent.com/becomedatadriven/dashsmith/main/.github/assets/housing-light.png" width="280"></picture></a></td>
    <td width="33%" align="center"><a href="https://becomedatadriven.github.io/dashsmith/d/us-flights/"><picture><source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/becomedatadriven/dashsmith/main/.github/assets/flights-dark.png"><img alt="US flight punctuality dashboard" src="https://raw.githubusercontent.com/becomedatadriven/dashsmith/main/.github/assets/flights-light.png" width="280"></picture></a></td>
    <td width="33%" align="center"><a href="https://becomedatadriven.github.io/dashsmith/d/github-data-tools/"><picture><source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/becomedatadriven/dashsmith/main/.github/assets/github-dark.png"><img alt="GitHub stars of data tools dashboard" src="https://raw.githubusercontent.com/becomedatadriven/dashsmith/main/.github/assets/github-light.png" width="280"></picture></a></td>
  </tr>
  <tr>
    <td valign="top"><b>UK house prices</b><br>Three queries, a line chart with end labels, a ranked table and an alert on the national median.</td>
    <td valign="top"><b>US flight punctuality</b><br>Yearly on-time rate, flights per year and airlines ranked against the average.</td>
    <td valign="top"><b>GitHub stars of data tools</b><br>Small multiples and a leaderboard computed by a Python transform.</td>
  </tr>
</table>

<p align="center"><sub>The demo is <a href="examples/demo">examples/demo</a>, exported to GitHub Pages every day with <code>dashsmith export</code> from the public datasets on play.clickhouse.com.</sub></p>

## How a project looks

```
dashboards/
  revenue/
    dashboard.yml        # title, owner, refresh cron
    queries/daily.sql    # one dataset per query
    transforms/model.py  # optional: Python on top of the query results
    alerts/over.py       # optional: a check that notifies people when it fires
    index.html           # the page: your markup, d3 and the `dash` runtime
  finance/               # a folder without dashboard.yml is a space
    space.yml            # optional: title, description, order
    budget/              # dashboards in it, same layout as above
```

`access.yml` at the project root lists who may open each space.

- **Anyone in the company can open it.** Queries run on the schedule, not when someone opens the page, so
  pages load instantly and nobody needs warehouse access or a personal token.
- **Plain files in git.** Review a dashboard like code; a coding agent writes one as easily as you do.
- **Any page you want.** No widget grid: the page is HTML with d3 and the `dash` runtime.
- **Python when SQL is not enough.** A transform reads other datasets and returns rows: a forecast, a model,
  rules over several result sets.
- **Your warehouse.** ClickHouse, BigQuery and Postgres built in, each driver an extra; other sources are
  plugins (see [docs/sources.md](https://github.com/becomedatadriven/dashsmith/blob/main/docs/sources.md)).
- **Alerts.** A Python check over a dashboard's datasets posts to Slack (or any notifier plugin) when something
  goes wrong, reminds while it lasts and says when it is back; acknowledge it from a page in dashsmith. See
  [docs/alerts.md](https://github.com/becomedatadriven/dashsmith/blob/main/docs/alerts.md).
- **Spaces.** Group dashboards in folders; `access.yml` says who may open each one, and a space you can't open
  is invisible. See [docs/spaces.md](https://github.com/becomedatadriven/dashsmith/blob/main/docs/spaces.md).
- **Your login.** Behind Cloudflare Access, oauth2-proxy or any proxy that sets an email header, or with OIDC
  (Google, Okta, Entra…) built in.

When to pick dashsmith, and when Streamlit, Evidence or Lightdash fits better: [docs/comparison.md](docs/comparison.md).

## Quick start

```bash
pip install "dashsmith[all]"
dashsmith init my-dashboards
cd my-dashboards
dashsmith serve          # http://127.0.0.1:8000
```

Each source's driver is an extra, and a bare `dashsmith` installs none. `all` installs every extra; pick only
the ones you use instead, e.g. `dashsmith[clickhouse]` or `dashsmith[clickhouse,bigquery]`.

| Extra | Installs | For |
|---|---|---|
| `clickhouse` | httpx | `type: clickhouse` |
| `postgres` | psycopg | `type: postgres` |
| `bigquery` | google-auth, httpx | `type: bigquery` |
| `oidc` | authlib | `auth.mode: oidc` |

`dashsmith sources` lists every source type and names the extra a missing driver needs.

`init` creates a project that reads ClickHouse's public playground (the `clickhouse` extra), so it works
without credentials: a `dashsmith.yml`, a first dashboard, a `Dockerfile` and a `CLAUDE.md` that teaches an AI
assistant how to write dashboards here.

## From a claude.ai artifact

An artifact queries the warehouse with its author's connection every time it opens, so it stops when their
access does and colleagues without warehouse access see nothing. On dashsmith the same page reads results a
service account computed on a schedule.

1. Each query the artifact runs becomes `queries/<dataset>.sql`; scripts that post-process results become
   `transforms/<name>.py`.
2. The artifact's page becomes `index.html`. `dash.data`, `dash.draw`, `dash.calc`, `dash.params`,
   `dash.setParams` and `dash.setLink` work as in the artifact.
3. `dashsmith validate --run <folder>` runs everything; compare the numbers, then open the page.

Step by step: [docs/porting-artifacts.md](https://github.com/becomedatadriven/dashsmith/blob/main/docs/porting-artifacts.md).

## Configuration

`dashsmith.yml` at the project root; `${VAR}` and `${VAR:-default}` read the environment, so secrets stay out of
the file.

```yaml
title: Data dashboards
repo_url: https://github.com/acme/dashboards   # optional: a link in the top bar
theme: light                       # auto (default) | light | dark, until a person picks one

default_source: warehouse
sources:
  warehouse:
    type: clickhouse
    host: ${CLICKHOUSE_HOST}
    user: ${CLICKHOUSE_USER}
    password: ${CLICKHOUSE_PASSWORD}
    secure: true
  bq:
    type: bigquery                 # the bigquery extra
    credentials_json: ${BIGQUERY_CREDENTIALS_JSON}
    project: acme-analytics
  app:
    type: postgres                 # the postgres extra
    dsn: ${APP_DATABASE_URL}
    sslmode: require

auth:
  mode: proxy                      # none | proxy | oidc
  allowed_domains: [acme.com]

public_url: https://dashboards.example.com   # links in alert messages
notifiers:                         # where alerts are delivered
  data-alerts:
    type: slack
    token: ${SLACK_BOT_TOKEN}
    channel: C0123456789
```

`queries/<name>.sql` runs on the default source; `queries/<name>.bq.sql` on the source named `bq`.

Full reference: [docs/configuration.md](https://github.com/becomedatadriven/dashsmith/blob/main/docs/configuration.md). Authentication:
[docs/auth.md](https://github.com/becomedatadriven/dashsmith/blob/main/docs/auth.md). Spaces and access: [docs/spaces.md](https://github.com/becomedatadriven/dashsmith/blob/main/docs/spaces.md). Alerts:
[docs/alerts.md](https://github.com/becomedatadriven/dashsmith/blob/main/docs/alerts.md). The page runtime:
[docs/runtime.md](https://github.com/becomedatadriven/dashsmith/blob/main/docs/runtime.md). Moving a claude.ai artifact over:
[docs/porting-artifacts.md](https://github.com/becomedatadriven/dashsmith/blob/main/docs/porting-artifacts.md).

## Deploy

Build your project's image on the published one:

```dockerfile
FROM ghcr.io/becomedatadriven/dashsmith:0.7
COPY dashsmith.yml /srv/project/
COPY dashboards /srv/project/dashboards
```

The container listens on port 8000 and keeps results in `/data` (mount a volume so a restart serves the last
results at once). Put it behind your proxy or set `auth.mode: oidc`.

## Commands

| Command | Does |
|---|---|
| `dashsmith serve [--only a,b] [--no-scheduler]` | the web app and the refresh scheduler |
| `dashsmith validate [--run] [folders…]` | checks every dashboard and alert loads; `--run` also runs its queries and transforms and evaluates its alerts, sending nothing |
| `dashsmith export <dir> [--base /path/]` | a static copy of the dashboards open to everyone, for any static host ([docs/export.md](docs/export.md)) |
| `dashsmith init [dir]` | a new project |
| `dashsmith sources` | the installed source types, plugins included |

## License

Apache-2.0. Built by the data team at [Sweatcoin](https://sweatco.in), part of
[becomedatadriven](https://github.com/becomedatadriven).
