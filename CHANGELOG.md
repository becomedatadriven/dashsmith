# dashsmith 0.6.4

- Home page: every card on a row is as tall as the tallest one, across spaces too.

# dashsmith 0.6.3

- Home page: a space with up to six dashboards takes one column per dashboard whenever the window has that
  many columns, so a space of three shares its row with smaller ones; a larger space, or one wider than the
  window, takes the whole row.

# dashsmith 0.6.2

- Home page: spaces share one grid of card columns. A space with one or two dashboards takes that many columns
  and leaves the rest of the row to the next space; a space with three or more takes the whole row. On a phone
  every space takes the whole row.
- The access skill `dashsmith init` adds is `dashboards-access` (`.claude/skills/dashboards-access/SKILL.md`).

# dashsmith 0.6.1

- `dashsmith init` adds a `dashsmith-access` skill (`.claude/skills/dashsmith-access/SKILL.md`): the access
  rules and the steps for changing `access.yml`. The scaffold CLAUDE.md points to it.

# dashsmith 0.6.0

- Spaces: a folder under `dashboards/` without a `dashboard.yml` groups the dashboards inside it. The sidebar
  shows each space as a collapsible parent, and the home page groups its cards the same way, for a viewer who
  can open a space other than Default; anyone else sees the flat list. Dashboards straight under `dashboards/`
  are in the Default space; their URLs, caches and query labels are unchanged.
- `access.yml`: admins, groups that nest, and an `allow` / `deny` rule per space. A space with no rule is open to
  everyone; deny beats allow and admins beat both. Entries are emails, `@domain`, Cloudflare Access service
  tokens (`<client-id>.access`) and groups. A space you can't open is missing from the sidebar, the home page,
  the search palette and the API, and its dashboard links return the "Dashboard not found" page.
- `dashsmith validate` checks `access.yml` and prints who can open each space. `serve` refuses to start on an
  invalid `access.yml` and warns when the auth mode cannot enforce its rules. docs/spaces.md has the details.
- The "Forbidden" and "Dashboard not found" pages are styled like the rest of the app.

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
