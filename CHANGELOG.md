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
