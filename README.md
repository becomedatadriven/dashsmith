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
  <a href="https://becomedatadriven.github.io/dashsmith/"><b>Demo</b></a> ·
  <a href="https://github.com/becomedatadriven/dashsmith/tree/main/docs"><b>Docs</b></a> ·
  <a href="https://github.com/becomedatadriven/dashsmith/blob/main/docs/comparison.md"><b>How it compares</b></a>
</p>

A dashboard is a folder of SQL, one HTML page and optional Python: languages your coding agent already writes, so
there is no BI language to teach it and no chart type to wait for. It arrives as one pull request you review like
code, and a service account runs the queries on a schedule, so the page loads at once for everyone behind your
login, with no warehouse access needed.

<p align="center">
  <a href="https://becomedatadriven.github.io/dashsmith/"><img alt="The demo: a home page of dashboards in spaces, a UK house prices dashboard, the switch to dark mode, and search to the US flights and GitHub dashboards" src="https://raw.githubusercontent.com/becomedatadriven/dashsmith/main/.github/assets/demo.gif" width="900"></a>
</p>

## Why SQL, HTML and Python

**Your agent already speaks them.** A BI tool has its own modelling language, chart configuration and API, and a
coding agent has to learn them first, from docs and tool descriptions it carries in its context: tokens spent on the
tool before the first chart, on every task. dashsmith asks for
SQL, HTML and Python, which coding agents write every day. The whole guide an agent reads here is a 181-line
[`CLAUDE.md`](https://github.com/becomedatadriven/dashsmith/blob/main/src/dashsmith/scaffold/CLAUDE.md.tmpl) and three
[skills](https://github.com/becomedatadriven/dashsmith/tree/main/src/dashsmith/scaffold/.claude/skills), about 500 lines in all.

**Any chart, today.** A BI tool draws the chart types it has shipped, in its own grid; anything else waits on its
roadmap. Here the page is HTML and d3: if an agent can draw it in a browser, it is on your dashboard, in the layout
you asked for.

**Easy in, easy out.** A dashboard from a BI tool or a claude.ai artifact moves here as its SQL and a page that
draws the same thing; going the other way means rebuilding every chart in that tool's terms. Here a dashboard is
plain files in your repo, and `dashsmith export` writes them out as a static site.

<table>
  <tr>
    <th width="50%" align="left">Simple: three commands, three files, one container</th>
    <th width="50%" align="left">Flexible: any page in HTML, Python wherever SQL stops</th>
  </tr>
  <tr>
    <td valign="top">

- `pip install`, `dashsmith init`, `dashsmith serve`: a working dashboard on public data, no credentials.
- A new dashboard is three files: `dashboard.yml`, a `.sql` query, an `index.html`.
- One config file, `dashsmith.yml`; secrets stay in environment variables.
- One image to deploy: `FROM` the published image, `COPY` your dashboards.
- One pull request per dashboard; `dashsmith validate --run` checks it before you merge.

</td>
    <td valign="top">

- `dash.params` keeps a page's filters in its URL, so a link opens the same view.
- A Python transform turns datasets into new rows: a forecast, a model, rules across several results.
- An alert is a Python `check()` that returns what is firing.
- Sources and notifiers are plugins: one package with an entry point adds a warehouse or a chat tool.
- One dashboard can mix warehouses: `daily.sql` runs on the default source, `daily.bq.sql` on the source named `bq`.

</td>
  </tr>
</table>

<sub>In the team where it was built, 6 people added 11 dashboards in 6 weeks, most of them as one pull request
written by a coding agent.</sub>

## Quick start

```bash
pip install "dashsmith[clickhouse]"
dashsmith init my-dashboards
cd my-dashboards
dashsmith serve          # http://127.0.0.1:8000
```

`init` writes a project that reads ClickHouse's public playground, so it works without credentials: a
`dashsmith.yml`, a first dashboard, a `Dockerfile`, and a `CLAUDE.md` with skills that teach your coding agent
how dashboards are written here.

<details>
<summary>Extras: one per source driver</summary>

A bare `dashsmith` installs no driver. Pick the extras you use, e.g. `dashsmith[clickhouse,bigquery]`, or `all`.

| Extra | Installs | For |
|---|---|---|
| `clickhouse` | httpx | `type: clickhouse` |
| `postgres` | psycopg | `type: postgres` |
| `bigquery` | google-auth, httpx | `type: bigquery` |
| `oidc` | authlib | `auth.mode: oidc` |

`dashsmith sources` lists every source type and names the extra a missing driver needs.

</details>

## How a project looks

```
dashboards/
  revenue/
    dashboard.yml        # title, owner, refresh cron
    queries/daily.sql    # one dataset per query
    transforms/model.py  # optional: Python on top of the query results
    views/monthly.sql    # optional: SQL over datasets kept on the server, run per filter change
    alerts/over.py       # optional: a check that notifies people when it fires
    index.html           # the page: your markup, d3 and the `dash` runtime
  finance/               # a folder without dashboard.yml is a space
    space.yml            # optional: title, description, order
    budget/              # dashboards in it, same layout as above
access.yml               # who may open each space
```

Also: spaces with access rules ([docs/spaces.md](https://github.com/becomedatadriven/dashsmith/blob/main/docs/spaces.md)), your login behind a proxy or with OIDC
([docs/auth.md](https://github.com/becomedatadriven/dashsmith/blob/main/docs/auth.md)), ClickHouse, BigQuery and Postgres built in with other sources as plugins
([docs/sources.md](https://github.com/becomedatadriven/dashsmith/blob/main/docs/sources.md)), a static copy for any static host ([docs/export.md](https://github.com/becomedatadriven/dashsmith/blob/main/docs/export.md)),
and Download data (CSV, XLSX) on any table or chart ([docs/runtime.md](https://github.com/becomedatadriven/dashsmith/blob/main/docs/runtime.md#download-data)).

## Large datasets

A dataset marked `serve: query` stays on the server. The page reads it through views, SQL files that run on the
stored rows for the values of a filter bar dashsmith draws from `dashboard.yml`, and each view returns only the
rows its tile draws. A fact table of millions of rows gets interactive filters, the warehouse still sees one
query per cron however many people click, and `row_filters` in `access.yml` limits each person to their own rows.
Results are stored in DuckDB by default, or in a ClickHouse or Postgres database of your own:
[docs/query-datasets.md](https://github.com/becomedatadriven/dashsmith/blob/main/docs/query-datasets.md).

## Alerts

An alert is a Python function next to the dashboard. It reads the dashboard's datasets after each refresh and
returns what is firing; dashsmith posts it to Slack (or any notifier plugin), reminds while it lasts, takes an
acknowledgement from a page in dashsmith, and says when it is back. Each episode is one thread; the first message
always shows the latest status.

<p align="center">
  <img alt="An alert in a chat channel: FIRING with the owner mentioned, a reminder after 24 hours in the thread, an acknowledgement given on the dashboard's alerts page that turns the message grey, then RESOLVED in green" src="https://raw.githubusercontent.com/becomedatadriven/dashsmith/main/.github/assets/alerts.gif" width="820">
</p>

```python
# dashboards/cloud-costs/alerts/over_budget.py
INPUTS = ["budget"]
TITLE = "Cloud spend over budget"


def check(budget, *, now):
    return [
        {
            "key": r["provider"],
            "summary": f"{r['provider']} projected ${r['projected']:,.0f} vs budget ${r['budget']:,.0f}",
        }
        for r in budget
        if r["projected"] > r["budget"] * 1.10
    ]
```

Routing, owners and reminders go in `dashboard.yml`; the rest is in [docs/alerts.md](https://github.com/becomedatadriven/dashsmith/blob/main/docs/alerts.md).

## Examples

<table>
  <tr>
    <td width="33%" align="center"><a href="https://becomedatadriven.github.io/dashsmith/d/uk-house-prices/"><picture><source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/becomedatadriven/dashsmith/main/.github/assets/housing-dark.png"><img alt="UK house prices dashboard" src="https://raw.githubusercontent.com/becomedatadriven/dashsmith/main/.github/assets/housing-light.png" width="280"></picture></a></td>
    <td width="33%" align="center"><a href="https://becomedatadriven.github.io/dashsmith/d/us-flights/"><picture><source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/becomedatadriven/dashsmith/main/.github/assets/flights-dark.png"><img alt="US flight punctuality dashboard" src="https://raw.githubusercontent.com/becomedatadriven/dashsmith/main/.github/assets/flights-light.png" width="280"></picture></a></td>
    <td width="33%" align="center"><a href="https://becomedatadriven.github.io/dashsmith/d/github-data-tools/"><picture><source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/becomedatadriven/dashsmith/main/.github/assets/github-dark.png"><img alt="GitHub stars of data tools dashboard" src="https://raw.githubusercontent.com/becomedatadriven/dashsmith/main/.github/assets/github-light.png" width="280"></picture></a></td>
  </tr>
  <tr>
    <td valign="top"><b>UK house prices</b><br>Three queries, a line chart with end labels, a ranked table and an alert on the national median (<code>check()</code> in 20 lines).</td>
    <td valign="top"><b>US flight punctuality</b><br>Yearly on-time rate, flights per year and airlines ranked against the average.</td>
    <td valign="top"><b>GitHub stars of data tools</b><br>Small multiples and a leaderboard computed by a Python transform.</td>
  </tr>
</table>

<p align="center"><sub>The demo is <a href="https://github.com/becomedatadriven/dashsmith/tree/main/examples/demo">examples/demo</a>, exported to GitHub Pages every day with <code>dashsmith export</code> from the public datasets on play.clickhouse.com.</sub></p>

<p align="center"><sub>A fourth dashboard, <b>US flight explorer</b> (<a href="https://github.com/becomedatadriven/dashsmith/tree/main/examples/demo/dashboards/travel/flight-explorer">travel/flight-explorer</a>), shows <code>serve: query</code>, a filter bar and views: a cube of 44,000 rows, year, airline and departure state filters with dependent options, and a table you can download. It runs under <code>dashsmith serve</code> in examples/demo and is not in the static copy, which leaves out dashboards with views or filters.</sub></p>

## From a claude.ai artifact

A dashboard built as a claude.ai artifact moves over with its page unchanged. An artifact queries the warehouse with its author's connection every time it opens, so it stops when their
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

More sources (BigQuery, Postgres, plugins) and every option: [docs/configuration.md](https://github.com/becomedatadriven/dashsmith/blob/main/docs/configuration.md). The
page runtime: [docs/runtime.md](https://github.com/becomedatadriven/dashsmith/blob/main/docs/runtime.md).

## Deploy

Build your project's image on the published one:

```dockerfile
FROM ghcr.io/becomedatadriven/dashsmith:0.8
COPY dashsmith.yml /srv/project/
COPY dashboards /srv/project/dashboards
```

The container listens on port 8000 and keeps results in `/data` (mount a volume so a restart serves the last
results at once). Put it behind your proxy or set `auth.mode: oidc`.

The image installs the exact versions in `uv.lock`, checked against their hashes, and CI, releases and the image
build download packages through Aikido Safe Chain: [docs/security.md](https://github.com/becomedatadriven/dashsmith/blob/main/docs/security.md).

## Commands

| Command | Does |
|---|---|
| `dashsmith serve [--only a,b] [--no-scheduler]` | the web app and the refresh scheduler |
| `dashsmith validate [--run] [folders…]` | checks every dashboard and alert loads; `--run` also runs its queries and transforms and evaluates its alerts, sending nothing |
| `dashsmith export <dir> [--base /path/]` | a static copy of the dashboards open to everyone, for any static host ([docs/export.md](https://github.com/becomedatadriven/dashsmith/blob/main/docs/export.md)) |
| `dashsmith init [dir]` | a new project |
| `dashsmith sources` | the installed source types, plugins included |

## License

Apache-2.0. Built by the data team at [Sweatcoin](https://sweatco.in), part of
[becomedatadriven](https://github.com/becomedatadriven).
