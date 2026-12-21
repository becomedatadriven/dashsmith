# dashsmith 0.14.0

- `auth.proxy.cloudflare.gateway_audience`: the Access audience of an API gateway that forwards its callers'
  tokens. dashsmith accepts those tokens too and reads the caller's email from them. A gateway request reads
  freely; any other method needs `X-Gateway-Write: 1` (403 without it), which also stands in for the same-origin
  check on acknowledging an alert. Unset, nothing changes. See docs/auth.md.
- Acknowledging an alert accepts a JSON body (`{"key", "reason"}`) and answers it in JSON: 200 with the
  acknowledgement, or the error's status with `{"detail"}`. The page's form works as before.

# dashsmith 0.13.0

- `fire_after` and `resolve_after` on an alert's entry in `dashboard.yml`: an instance fires only after that
  many scheduled refreshes in a row return its key, and resolves only after that many in a row do not. Before
  firing it is *pending* (no message, no thread); before resolving it is *recovering* (same thread, ack kept,
  no reminders). Only scheduled refreshes count: "Refresh now", the start-up refresh and the start-up
  evaluation of a new alert move no count, and an evaluation in error advances and resets nothing. Both default
  to 1, which behaves as before; existing alert state files load unchanged. See docs/alerts.md.
- `check` may declare a keyword-only `firing`: the keys firing or recovering now, to apply a lower threshold to
  them so a value hovering around the line does not fire and resolve on every refresh.
- The alerts page shows pending instances ("Pending 1/3") and recovering ones ("Recovering 1/2");
  `GET /api/dashboards/<folder>/alerts` gives each instance a `streak` and `pending_since`, and its `state` can
  be `pending` or `recovering`. `firing` and the bell count firing and recovering instances.
- `dashsmith validate` prints what `fire_after` and `resolve_after` mean for the alert's crons; `validate --run`
  prints pending instances, then the `[FIRING]` they would send.

# dashsmith 0.12.0

- `GET /health/alerts` says, per alert, whether it was evaluated after the last scheduled refresh of its inputs:
  `ok`, `late`, `never`, `error`, `delivery_failing` or `unscheduled` (scheduler off), with `expected_by` and
  `last_evaluated_at`. It answers 200 when every alert is ok or unscheduled and 503 otherwise, so a scheduler
  task polling it fails when an alert did not run. `dashboard` and `alert` narrow it, `late_after` sets the
  grace in minutes (default 30). It is public like `/health` and returns no values or error text.
- With the scheduler on, an alert that has never been evaluated is evaluated at start-up on the stored rows,
  once the start-up refresh is done: a new alert on fresh results does not wait for its inputs' next
  scheduled refresh. Alerts evaluated before are left alone.

# dashsmith 0.11.0

- The alerts page links each alert to the code of its `check` on GitHub: the file that defines it, at the line
  its definition starts. The link needs `repo_url`; `repo_ref` (default `main`) picks the branch, tag or commit,
  and `repo_dir` gives the project folder's path inside the repository. See docs/alerts.md.
- The alerts page shows each alert's description under its title, as plain text in paragraphs: `description:`
  on its entry in `dashboard.yml`, else the docstring of `alerts/<name>.py`. `GET /api/dashboards/<folder>/alerts`
  returns it as `description`. The scaffold's agent guide and alerts skill ask for a plain-language docstring on
  every alert.
- The Docker image installs the versions pinned in `uv.lock`, each checked against its hash, then the dashsmith
  wheel without dependencies, so it holds the versions CI tested.
- CI, the release workflow, the demo export and the image build download packages through Aikido Safe Chain,
  pinned to one release and checked against its hash. It blocks known malware and versions published less than
  48 hours ago. The published image does not contain Safe Chain. See docs/security.md.

# dashsmith 0.10.0

- Every dataset is stored in DuckDB (<cache_dir>/dashsmith.duckdb by default). On the first start, dashsmith imports the JSON cache files in cache_dir and moves them to cache_dir/_imported/; nothing needs to change in a project. One process opens the file at a time: stop dashsmith serve before running dashsmith export on the same cache_dir.
- `serve: query` keeps a dataset on the server. The page reads it through views, `views/<name>.sql` run on the
  stored rows with the filter values bound as parameters, and `dash.view(name)` in the runtime. A refresh streams
  the source's rows into the store in batches and swaps them in at once. Views have a row cap, a timeout, a
  result cache keyed on the datasets' versions and bounded by `views.cache_entries` and `views.cache_rows`, their
  own thread pool and optional `views/<name>.py` transforms.
  `data-export` and `dash.download` save a view's rows too.
- `filters:` in `dashboard.yml`: select (fixed values, or options from a view that may depend on earlier
  filters), date range with presets, date, number and text. dashsmith draws a filter bar above the page, folded
  behind a Filters button on a phone, keeps the values in the URL and checks every value on the server.
- `row_filters` in `access.yml` limits the rows of `serve: query` datasets per person: each view reads them
  through a CTE that keeps that person's rows, options views included. Admins see every row. A row filter on a
  `serve: browser` dataset, on a dataset no dashboard has or on a store that cannot filter rows stops `serve` from
  starting; under `auth.mode: proxy` without the Cloudflare JWT check, start-up warns that the email header can be
  forged.
- Raw-row views: `source: <source>` on a view runs it on a ClickHouse or Postgres source instead of the store,
  with a row cap, a 60 s cache and `max_per_minute`.
- `stores:` in `dashsmith.yml`: ClickHouse and Postgres stores next to DuckDB, chosen per dataset with
  `store:`, and store plugins under the `dashsmith.stores` entry points. The ClickHouse store loads each write into
  a staging table of its own and gives it a version no other write has; one writing process per ClickHouse store
  is the recommended setup.
- `Source.stream` yields a query's rows in batches; a source plugin that implements only `query` still works.
- `dashsmith stores` lists the installed store types, plugins included.
- `dashsmith validate` checks views, filters and row filters; `validate --run` also runs every view with the
  filters' defaults. `dashsmith export` leaves out dashboards with views, filters or row-filtered datasets.
- `examples/demo`: a US flight explorer with a `serve: query` cube, three filters and two views.

# dashsmith 0.9.0

- Download data: an element with `data-export="<dataset or calc>"` gets a ⋯ menu that saves its rows as CSV or
  XLSX, made in the browser. `data-export-all` adds a Shown / All choice, `data-export-name` names the file,
  `data-export-menu="none"` leaves the button to the page. `dash.download(name, options)` in the runtime.
  File names keep the name's letters without accents, or `data`. `dash.download` throws on an unknown `format` or
  `rows`. The menu and dialog work from the keyboard and with screen readers.
- `access.yml`: `export: false` in a space's rule hides the menu on that space's dashboards, for everyone but
  admins.

# dashsmith 0.8.0

- `dashsmith export <dir> [--base /path/] [--only a,b]` writes a static copy of the dashboards open to everyone,
  for any static host: home, pages, each dataset as JSON, the assets. Outdated datasets run first; spaces that
  `access.yml` restricts are left out; alerts are not evaluated. Exit 1 when a dataset carries an error.
- Pages take a base path (`<html data-base>`), so a project can be served under a sub-path. `dash.api(path)` and
  `dash.isStatic` in the runtime.
- `examples/demo`: three dashboards on the ClickHouse public playground, published daily to GitHub Pages.
- README rewritten; `docs/export.md` and `docs/comparison.md`.

# dashsmith 0.7.3

- Published on PyPI: `pip install "dashsmith[all]"`. A release tag publishes the package through PyPI trusted
  publishing, next to the image on GHCR.
- `dashsmith init` writes a `CLAUDE.md` that installs the same version from PyPI.

# dashsmith 0.7.2

- Home: a space folds on a click of its name. A folded space leaves the grid for one line of folded spaces above
  it, showing its name and dashboard count (`Default (6)`), and goes back to its place when it opens; the cards
  around it slide to their new places. Each browser remembers the folded spaces. No animation under
  `prefers-reduced-motion`.

# dashsmith 0.7.1

- Slack messages are attachments with a color bar by kind: red for `[FIRING]` and `[STILL FIRING]`, grey for
  `[ACKED]`, amber for `[ERROR]`, green for `[RESOLVED]` and `[ERROR CLEARED]`.
- `[FIRING]` is also the first reply of its thread, so the thread holds the episode's every message while its
  first message shows the latest status. The rule is `dashsmith.notifiers.deliver_in_thread`; a notifier with
  threads sets `threads = True`.
- The Slack notifier takes `members` (email → Slack member id) to mention owners without the
  `users:read.email` scope. A lookup the token may not make writes the email as text and is not retried.
- The Slack notifier uses only the standard library. The `slack` extra installs nothing and stays for existing
  installs.
- `dashsmith init` adds a `dashboards-alerts` skill: where an alert's logic goes, routing, notifiers, testing
  without posting anywhere real, and why an alert did or didn't fire.
- The alert contract is `dashsmith.alerting.lifecycle`, `dashsmith.notifiers.base` and
  `dashsmith.notifiers.slack`: standard library only, checked by a test. docs/alerts.md describes it.

# dashsmith 0.7.0

- Alerts: `alerts/<name>.py` in a dashboard is a Python check over its datasets, run after each refresh of its
  inputs. It returns what is firing now, one item per instance (`key`, `summary`, optional `values` and
  `as_of`); each instance has its own episode: `[FIRING]` in a new thread, `[STILL FIRING Nh]` every
  `remind_every`, `[RESOLVED]` when it is back. An evaluation that can't run (a failed input, `check` raising,
  a malformed result) sends one `[ERROR]` and one `[ERROR CLEARED]` and changes no instance. docs/alerts.md
  has the details.
- Routing in `dashboard.yml` under `alerts:` (`notify`, `owners`, `remind_every`); `dashsmith.yml` gains
  `public_url` (the links in messages) and `notifiers`.
- Notifiers are plugins under the `dashsmith.notifiers` entry point. Built in: `log`, and `slack` (the `slack`
  extra), which threads each episode, rewrites its first message to the latest status and mentions owners.
  A message a notifier does not accept is retried on the next scheduler tick, only to that notifier.
- The lifecycle rules live in `dashsmith.alerting.lifecycle`, a standard-library-only alert-state contract
  (states, transitions, acknowledgement, per-notifier delivery, a storage interface) usable outside dashsmith.
  dashsmith keeps the state in `<cache_dir>/_alerts/`.
- `/d/<folder>/alerts/` lists a dashboard's alerts, their instances and last 50 messages, with the dashboard's
  access. A firing instance can be acknowledged there with a reason: `[ACKED]` goes to its thread and reminders
  stop until it is back. A bell in the dashboard's top bar links to it with the number firing.
  `GET /api/dashboards/<folder>/alerts` returns the same as JSON.
- `dashsmith validate` checks alerts, their routing, notifier types and extras, and `public_url`, without
  reading credentials; `--run` also evaluates each alert on the rows it computed and prints the messages a first
  evaluation would send, sending nothing.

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
