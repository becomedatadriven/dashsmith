# Data sources

Each entry under `sources` is a name and a `type`, plus that type's options. `dashsmith sources` lists the
installed types.

A source whose options fail (a missing key, unreadable credentials) does not stop the app: the datasets on it
fail with the reason and every other dashboard runs. Write `${VAR:-}` for a credential that may be absent, e.g.
on a laptop without the BigQuery key.

## clickhouse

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
