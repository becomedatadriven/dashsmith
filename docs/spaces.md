# Spaces

A space is a folder under `dashboards/` that groups dashboards. The sidebar shows each space you can open as a
collapsible parent with its dashboards under it. `access.yml` says who may open each space.

## Layout

```
dashsmith.yml
access.yml                      # optional: admins, groups, rules per space
dashboards/
  infra-costs/                  # has dashboard.yml: a dashboard in the Default space
    dashboard.yml
  growth/                       # no dashboard.yml: a space
    space.yml                   # optional: title, description, order
    country-acquisition/
      dashboard.yml
  finance/
    budget/
      dashboard.yml
  client-x/
    overview/
      dashboard.yml
```

- A folder under `dashboards/` with a `dashboard.yml` is a dashboard in the Default space. A folder without one
  is a space, and every folder in it is a dashboard with its own `dashboard.yml`. A folder with an `index.html`
  or a `queries/` folder but no `dashboard.yml` is a dashboard missing its `dashboard.yml`, an error.
- A space is one level deep. Folders starting with `.` or `_` are skipped.
- The space's name is its folder name, with the same rules as a dashboard slug. `default` is reserved for the
  Default space and cannot be a folder name.
- Dashboard slugs are unique across the whole project. The URL stays `/d/<slug>/`.
- Moving a dashboard between spaces is a `git mv`. Its link, its cached results and its query-log label
  (`dashsmith:<slug>/<dataset>`) stay the same.
- A project with no space folders shows a flat list of dashboards: no "Default" heading, no space names.

## space.yml

Optional. Presentation only; it never holds access rules.

```yaml
title: Finance                 # default: the folder name, capitalised
description: Budget, cash and board reporting.
order: 20                      # sidebar and home order; default 100, ties by title. Default space: 0
```

Unknown keys are an error.

## access.yml

```yaml
# Who sees every space, whatever its rule says.
admins: [data-engineers]

# Named sets of people. A member is an email, "@domain", a service token or another group.
groups:
  everyone: ["@acme.com"]
  data-engineers: [ann@acme.com, bob@acme.com]
  data: [data-engineers, cy@acme.com]          # groups nest
  client-x: ["@client-x.com"]

# A rule per space. A space with no rule is open to everyone.
x-internal: &internal {deny: [client-x]}       # a YAML anchor: one rule reused by many spaces
spaces:
  default: *internal                           # the dashboards straight under dashboards/
  growth: *internal
  finance: [data, cfo@acme.com, 9f2c1e.access] # a list is short for {allow: [...]}
  client-x: {allow: [client-x, data]}
```

### Entries

An entry is one of:

| Entry | Matches |
|---|---|
| a group name | anyone in that group, nested groups included |
| `ann@acme.com` | that email |
| `"@acme.com"` (also `"*@acme.com"`) | every address at that domain; not `x@sub.acme.com`, never a service token |
| `9f2c1e.access` | a Cloudflare Access service token (see below) |

- Quote `"@domain"` in YAML.
- Matching ignores case.
- A person can be in any number of groups.
- Group names are lowercase letters, digits, `-` and `_`.
- An entry that is none of these is an error, so a misspelt group name fails `validate` rather than match
  nobody.
- A group that contains itself, directly or through other groups, is an error.
- Top-level keys starting with `x-` are ignored, so they can hold YAML anchors. Any other unknown top-level key
  is an error.

### Rules

A rule is a list (short for `allow`) or a mapping with `allow`, `deny` or both. Each is a non-empty list.

- **No rule = everyone.** A space not listed under `spaces` is open to everyone who passes the project-wide sign-in
  rule. Without `access.yml`, every space is open and there are no admins.
- **Deny beats allow, admins beat both.** A person opens a space when they are an admin, or when they match
  `allow` (or the rule has no `allow`) and do not match `deny`.
- `default` takes a rule like any other space. A project that serves outside people puts a `deny` on it, or its
  internal dashboards are open to them.
- A key under `spaces` that matches no space folder is an error, so a typo cannot leave the real space open.
- `export: false` in a rule hides the automatic ⋯ Download data button on the space's dashboards, for everyone but admins
  (`finance: {allow: [data], export: false}`). It is a convenience, not a boundary: whoever opens a dashboard
  can still read its datasets. A rule with only `export: false` restricts no one.

### Outside users

Spaces narrow the project-wide rule and never widen it. People at `@client-x.com` must also pass
`auth.allowed_domains` or `auth.allowed_emails` in `dashsmith.yml`, or they get the project-wide Forbidden page
before any space is looked at. An admin outside that rule does not get in either.

```yaml
auth:
  mode: proxy
  allowed_domains: [acme.com, client-x.com]
```

### Service tokens

A Cloudflare Access service token has no email. dashsmith identifies it by its common name,
`<client-id>.access`, and treats it like an email everywhere in `access.yml`: in a rule, in a group or in
`admins`.

```yaml
spaces:
  finance: [data, 9f2c1e.access]
```

This lets that token read the finance dashboards through the API. Find the client id in Cloudflare Zero Trust
→ Access → Service Auth; the token's common name is the client id followed by `.access`. The token must also
pass `auth.allowed_emails`; see [docs/auth.md](auth.md).

A token named nowhere reaches the spaces with no rule, and those whose rule has only a `deny` it does not match.

## What is hidden

A space you can't open is invisible. It is missing from the sidebar, the home page, the search palette and every
API response. A request for one of its dashboards gets the same answer as a dashboard that does not exist.

Space headings show only when you can open a space other than Default. When Default is the only space you can
open, the sidebar, the home page and the search palette are the flat list of a project with no space folders, byte
for byte, so nothing tells you that hidden spaces exist.

| Request | Not allowed |
|---|---|
| `GET /` | lists only dashboards in spaces you can open |
| `GET /d/<slug>/` | the "Dashboard not found" page, status 404 |
| `GET /api/dashboards` | lists only dashboards you can open |
| `GET /api/dashboards/<slug>` | 404 JSON, same body as a missing slug |
| `GET /api/dashboards/<slug>/datasets/<name>` | 404 before the store is read |
| `GET /api/dashboards/<slug>/views/<view>` | 404 before the view runs |
| `GET /api/dashboards/<slug>/filters` | 404 before any options view runs |
| `POST /api/dashboards/<slug>/refresh` | 404, nothing is queued |

The refused and the missing response are identical, headers included. The operator sees a log line:
`refused finance/budget for x@acme.com`.

The scheduler and the start-up refresh run every dashboard, whoever can see it.

The project-wide Forbidden page (403) is separate. It shows to someone outside `allowed_domains` /
`allowed_emails` and says nothing about any space.

## Row access

Spaces decide who opens a dashboard. `row_filters` in `access.yml` decides which rows of a `serve: query` dataset
each person reads (see [query-datasets.md](query-datasets.md)):

```yaml
row_filters:
  region:                                   # a column of every dataset listed
    datasets: [deliveries, finance/orders]  # dataset names (in every dashboard) or <dashboard>/<dataset>
    values:
      north-team: [north]                   # a group, email, "@domain" or service token: the values they read
      ann@acme.com: [north, centre]
      "@client-x.com": [west]
    unmatched: deny                         # deny (default): no rows for anyone listed nowhere; all: every row
```

- A person reads the rows whose column holds one of their values. When several entries match them (a group and
  their own email), they read the union of the values.
- Several row filters on one dataset combine: a row must pass each.
- A row filter **covers** a person when one of its entries matches them, or when none does and it says
  `unmatched: deny`. Admins are never covered.
- Values are strings, numbers or dates, compared as the column's type. A value that is not of that type matches no
  row, and the log says so once.
- `datasets` is required. Every dataset listed must be `serve: query` and on a store that can filter rows; a
  listed name that matches no dataset, a `serve: browser` dataset or a dataset on a store that cannot filter rows
  stops `serve` from starting. A browser dataset goes to the page whole, and the transforms and alerts that read
  it see every row, so no row filter holds on one. A refresh that returns a listed dataset without
  the column, or with it as a boolean or JSON, fails, and the dataset keeps its last rows.
- `row_filters` needs a sign-in: with `auth.mode: none` it is an error.

How it holds. Every view that reads a listed dataset, options views included, reads it through a CTE of the
dataset's name that keeps only the person's rows, with the values bound as parameters; the view's SQL cannot reach
the unfiltered table by that name. View results are cached per row scope, so nobody is served another person's
result. A person a row filter covers:

- reads no dataset whole: `serve: query` datasets are not in the page's manifest, and the dataset endpoint
  answers 404 for them, to everyone;
- gets an error from a view over a row-filtered dataset on a store that cannot filter rows, never every row;
- is refused every raw-row view, which runs on the warehouse, where no CTE can shadow a table;
- sees neither the row count nor the error text of a row-filtered dataset in the dashboard's state, only "the last
  refresh failed".

`dashsmith validate --run` checks that a CTE hides the table it is named after on every store holding a
row-filtered dataset, and fails when it does not.

## What is not protected

Spaces rest on the identity the auth mode provides.

- **`auth.mode: none`** has no identity, so every space is open. dashsmith logs at start-up:
  `access.yml restricts client-x, default, finance, growth, but auth.mode is none: every space is open`.
- **`auth.mode: proxy` without `auth.proxy.cloudflare`**: the email header can be forged by anyone who reaches
  the app without going through the proxy. Spaces add nothing over what the network gives. dashsmith logs at
  start-up: `access.yml restricts ..., but auth.mode proxy has no Cloudflare JWT check: the email header can be
  forged`, and, when `access.yml` sets `row_filters`, `access.yml sets row_filters, but auth.mode proxy has no
  Cloudflare JWT check: the email header can be forged`: a forged header reads another person's rows. Set
  `auth.proxy.cloudflare` (see [docs/auth.md](auth.md)) or keep the app reachable only through the proxy.

Spaces give no per-dashboard access: a dashboard that needs a narrower audience than its space moves to its own
space.

**Browser datasets reach the browser whole. Views do not.** Whoever opens a dashboard can read every
`serve: browser` dataset of it, whatever the page shows, and `export: false` does not change that. A view returns
only its rows, through the person's row filters. Data that some viewers of a dashboard must not see is
`serve: query` and read through views.

**Row filters protect viewers, not authors.** View SQL is written in the dashboard repository by trusted authors
and arrives through a reviewed pull request. dashsmith refuses a view that names a stored table
(`<dashboard>__<dataset>`), a staging table (`…__staging`, `_dashsmith_staging_…`) or the metadata table
(`_dashsmith_datasets`) directly.
It cannot stop an author who builds a table name at run time: ClickHouse `merge()`, a Postgres `U&"…"` name,
DuckDB `query_table`. Review view SQL like any other code with data access.

## Check it

`dashsmith validate` fails on:

- a folder in a space without `dashboard.yml`, or a space with no dashboards;
- a folder straight under `dashboards/` with an `index.html` or a `queries/` folder but no `dashboard.yml`
  (`<folder>: dashboard.yml is missing`);
- two dashboards with the same slug;
- a folder named `default`;
- an `access.yml` problem: an unknown top-level key, a `groups` or `spaces` section that is neither empty nor a
  mapping, an entry that is not a group, email, `@domain` or `<id>.access`, a `spaces` key that matches no
  folder, an empty rule, a rule key other than `allow` / `deny`, a repeated key, a group cycle. A YAML syntax error or a repeated key stops at the first one; every other
  problem is listed;
- a `row_filters` problem: a column name that is not one, a missing `datasets`, a listed dataset that does not
  exist, is `serve: browser` or sits on a store that cannot filter rows, an entry that is not a group, email,
  `@domain` or `<id>.access`, a value that is not a string, number or date, `unmatched` other than `deny` or
  `all`, or `row_filters` with `auth.mode: none`.

When the project has spaces or an `access.yml`, it prints who can open each space. For the example above:

```
overview: 1 datasets, refresh '0 7 * * *' UTC
budget: 1 datasets, refresh '0 7 * * *' UTC
country-acquisition: 1 datasets, refresh '0 7 * * *' UTC
infra-costs: 1 datasets, refresh '0 7 * * *' UTC
spaces:
  default    rule        infra-costs
             deny:  client-x (@client-x.com)
  client-x   rule        overview
             allow: client-x (@client-x.com), data (data-engineers (ann@acme.com, bob@acme.com), cy@acme.com)
  finance    rule        budget
             allow: data (data-engineers (ann@acme.com, bob@acme.com), cy@acme.com), cfo@acme.com, 9f2c1e.access
  growth     rule        country-acquisition
             deny:  client-x (@client-x.com)
admins: data-engineers (ann@acme.com, bob@acme.com)
```

A misspelt space name:

```
spaces.finnance: no space folder named 'finnance'
```

A misspelt group name:

```
groups.data: 'nobody' is neither a defined group, an email, '@domain' nor '<id>.access'
```

`dashsmith validate a b` checks only the dashboards you name, and the spaces block still lists every dashboard
of every space. It reads them from the folder layout, so a broken dashboard you did not name leaves the block
complete.

`dashsmith serve` reads `access.yml` at start-up and refuses to start when it is invalid. A change reaches the
running app with a deploy.

Put the output of `validate` in CI. A pull request that changes `access.yml` then shows who gains or loses a
space.

## Guard access.yml

Anyone can add a dashboard or a space folder. Changing who sees it is one file, so one CODEOWNERS line puts every
access change behind the admins:

```
/access.yml  @acme/dashboard-admins
```

Turn on "Require review from Code Owners" for the main branch.
