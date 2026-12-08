# dashsmith 0.5.0

- ClickHouse is the `clickhouse` extra, like BigQuery and Postgres: a bare `pip install dashsmith` installs no
  source driver. A project adds the extras of the sources it uses to its install, e.g. `dashsmith[clickhouse]`
  or `dashsmith[clickhouse,bigquery]`; `dashsmith sources` names the one a source is missing, and a ClickHouse
  source without it fails with the install line. The image installs `all` and is unchanged.

# dashsmith 0.4.0

- A theme button in the top bar: auto (the system's), light or dark, kept in each person's browser. `theme` in
  dashsmith.yml is the default until they pick one. The theme is on `<html data-theme>`; a page's own colours
  for dark mode go under `:root[data-theme="dark"]`, not under `prefers-color-scheme` (docs/runtime.md).

# dashsmith 0.3.0

- `timezone` in dashboard.yml: its crons are wall-clock times in that IANA zone, daylight saving included.
- `sources` on a dataset: one query file runs on several sources, one dataset per source (`<query>_<source>`),
  each refreshed and failing on its own.
- `auth.oidc.email_claims`: the claims the email is read from, e.g. `[email, preferred_username]` for
  Microsoft Entra ID accounts without a mailbox address. docs/auth.md has an Entra section.
- `dash.data` reports a dataset whose first run has not finished as `loading`, not as an error; the page picks
  it up when the run ends.

# dashsmith 0.2.0

- A `postgres` source (the `postgres` extra; the image has it): each query in its own read-only transaction,
  labelled with `application_name`, under a `statement_timeout`. See [docs/sources.md](docs/sources.md).
- `dashsmith sources` names the extra a source's missing driver needs; the README lists the extras, so an
  install takes only the ones it uses (`dashsmith[postgres]`, `dashsmith[bigquery,postgres]`).

# dashsmith 0.1.1

- A source that cannot be built (a missing credential, an unreadable key) no longer stops the app: the datasets
  on it fail with the reason, every other dashboard runs. `dashsmith validate --run` reports it the same way.

# dashsmith 0.1.0

First release.

- Dashboards as folders: `dashboard.yml`, `queries/*.sql`, optional `transforms/*.py`, one `index.html`.
- Refresh on a cron per dashboard or per dataset; results stored and served from disk; "Refresh now" per dashboard.
- Sources: ClickHouse and BigQuery built in; more through the `dashsmith.sources` entry points.
- Authentication: none, a reverse proxy (with Cloudflare Access JWT verification) or OIDC.
- The `dash` page runtime, compatible with the claude.ai Dashboard artifact.
- `dashsmith init | serve | validate [--run] | sources`.
