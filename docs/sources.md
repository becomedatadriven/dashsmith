# Data sources

Each entry under `sources` is a name and a `type`, plus that type's options. `dashsmith sources` lists the
installed types.

A source whose options fail (a missing key, unreadable credentials) does not stop the app: the datasets on it
fail with the reason and every other dashboard runs. Write `${VAR:-}` for a credential that may be absent, e.g.
on a laptop without the BigQuery key.

## clickhouse

Needs the `clickhouse` extra (the image has it).

| Option | Default | |
|---|---|---|
| `host` | required | |
| `port` | 8123, or 8443 with `secure` | the HTTP interface |
| `secure` | `false` | HTTPS |
| `user` / `password` | `default` / empty | ideally a read-only account |
| `max_execution_time` | 900 | seconds |
| `settings` | none | extra query settings, e.g. `{max_memory_usage: 10000000000}` |
| `readonly_user` | `false` | the account's profile is read-only (see below) |

Every query runs with `readonly=1`, starts with `/* dashsmith:<folder>/<dataset> */` and sets the same
`log_comment`, so `system.query_log` shows which dashboard ran it:

```sql
SELECT log_comment, query_duration_ms, read_bytes FROM system.query_log
WHERE log_comment LIKE 'dashsmith:%' AND type = 'QueryFinish' ORDER BY event_time DESC
```

A user whose profile is itself read-only may not change `log_comment` or `max_execution_time`. With
`readonly_user: true`, or after the server first refuses them, the source stops sending both; the comment in the
query text stays. Put the limits in the user's profile instead.

## bigquery

Needs the `bigquery` extra (the image has it).

| Option | Default | |
|---|---|---|
| `credentials_json` | required | a service-account key, as a JSON string |
| `project` | the key's project | where jobs run and are billed |
| `location` | none | e.g. `EU` |
| `max_bytes_billed` | 50 GB | a query over it fails instead of billing more |
| `timeout` | 900 | seconds |

The account needs `roles/bigquery.jobUser` on the project and `roles/bigquery.dataViewer` on the datasets. Jobs
carry the labels `app=dashsmith` and `dataset=<folder>_<dataset>`.

## postgres

Needs the `postgres` extra (the image has it). It prepares no statements on the server, so it works through
PgBouncer in transaction mode too.

| Option | Default | |
|---|---|---|
| `dsn` | none | a libpq connection string or `postgresql://` URL; the options below override its keys |
| `host` | required without `dsn` | |
| `port` | 5432 | |
| `dbname` | required without `dsn` | |
| `user` / `password` | libpq's defaults | ideally a read-only role |
| `sslmode` | `prefer` | `require` for a managed server (Azure, RDS, Cloud SQL) |
| `statement_timeout` | 900 | seconds |
| `search_path` | the role's | e.g. `reporting, public`, so queries name views without their schema |

A dataset is a single statement, and it runs in its own read-only transaction, so a write fails even for a role
that may write. It sets
`application_name` to `dashsmith:<folder>/<dataset>` and starts with the same comment, so `pg_stat_activity`
and the server's log show which dashboard ran it:

```sql
SELECT application_name, state, now() - query_start AS running FROM pg_stat_activity
WHERE application_name LIKE 'dashsmith:%'
```

A read-only role for dashsmith:

```sql
CREATE ROLE dashsmith LOGIN PASSWORD '...';
GRANT USAGE ON SCHEMA reporting TO dashsmith;
GRANT SELECT ON ALL TABLES IN SCHEMA reporting TO dashsmith;
ALTER DEFAULT PRIVILEGES IN SCHEMA reporting GRANT SELECT ON TABLES TO dashsmith;
```

Numerics arrive in the page as numbers, i.e. floats, so a value past 15 significant digits loses precision
(`NaN` and infinities arrive as `null`), dates and timestamps as ISO strings,
intervals as seconds, arrays and `json` as lists and objects.

## A source of your own

A source is a class with a `type`, a `from_config` and a `query` that returns rows as dicts. Publish it as a
package that registers it under the `dashsmith.sources` entry points; once installed next to dashsmith, its
type works in `dashsmith.yml`.

```python
# dashsmith_snowflake/__init__.py
import snowflake.connector

from dashsmith.sources import QueryError, Source
from dashsmith.sources.base import option


class Snowflake(Source):
    """Options: account, user, password, warehouse, database, role."""

    type = "snowflake"

    def __init__(self, name, **params):
        super().__init__(name)
        self.params = params

    @classmethod
    def from_config(cls, name, options):
        keys = ("account", "user", "password", "warehouse", "database", "role")
        return cls(name, **{k: option(options, k, name, default="") for k in keys})

    def query(self, sql, label):
        try:
            with snowflake.connector.connect(
                **self.params, session_parameters={"QUERY_TAG": f"dashsmith:{label}"}
            ) as conn:
                cur = conn.cursor(snowflake.connector.DictCursor)
                return [dict(row) for row in cur.execute(sql)]
        except snowflake.connector.Error as exc:
            raise QueryError(str(exc)) from exc
```

```toml
# pyproject.toml of the plugin
[project.entry-points."dashsmith.sources"]
snowflake = "dashsmith_snowflake:Snowflake"
```

```yaml
sources:
  sf:
    type: snowflake
    account: ${SNOWFLAKE_ACCOUNT}
    user: ${SNOWFLAKE_USER}
    password: ${SNOWFLAKE_PASSWORD}
    warehouse: REPORTING
```

Rules for `query`:

- Return JSON-friendly values: numbers as numbers, dates as ISO strings.
- Raise `QueryError` with the database's message on failure; the page shows it.
- It runs in a worker thread, one query at a time; block freely.
- `close()` runs at shutdown, for connection pools.

### Streaming a large result

A refresh reads a dataset with `stream(sql, label, batch_rows=10_000)`, which yields the rows in batches, and
writes each batch to the store as it arrives. The default `stream` runs `query`, turns its rows into JSON values
(dates and times as ISO strings, `Decimal` as a string) and cuts them into batches, so a source with only `query`
holds its whole result in memory once. The built-in ClickHouse, Postgres and BigQuery sources read the result in
parts and hold one batch at a time. A source whose driver can read a result in parts overrides `stream`:

```python
from dashsmith.stores.values import to_json


class Snowflake(Source):
    def stream(self, sql, label, batch_rows=10_000):
        try:
            with snowflake.connector.connect(
                **self.params, session_parameters={"QUERY_TAG": f"dashsmith:{label}"}
            ) as conn:
                cur = conn.cursor(snowflake.connector.DictCursor)
                cur.execute(sql)
                while batch := cur.fetchmany(batch_rows):
                    yield [{k: to_json(v) for k, v in row.items()} for row in batch]
        except snowflake.connector.Error as exc:
            raise QueryError(str(exc)) from exc
```

Rules for `stream`:

- Yield lists of at most `batch_rows` dicts of JSON values.
- Raise `QueryError` at any point, even after some batches: the refresh fails, the rows written so far are
  dropped, and the dataset keeps its last good rows.
