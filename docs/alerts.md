# Alerts

An alert is a Python check over a dashboard's datasets. Each time its data refreshes, dashsmith runs the check,
and when something it watches goes wrong it tells people through a notifier (Slack, the log, or a plugin): once
when it starts, again on a cadence while it lasts, and once when it is back. Someone can acknowledge it from a
page in dashsmith to stop the reminders.

## Write an alert

A dashboard that projects each cloud provider's spend for the month has a `budget` transform with one row per
provider and month: `provider`, `month`, `projected`, `budget`. The alert posts when a projection is more than
10% over budget:

```
dashboards/cloud-costs/
  dashboard.yml
  queries/spend.sql
  transforms/budget.py
  alerts/
    over_budget.py
```

```python
# alerts/over_budget.py
"""Posts when a cloud provider's projected spend for the current month is more than 10% over its budget, one
message per provider. For the people who own the cloud budget."""

INPUTS = ["budget"]  # the datasets it reads, as for a transform: serve: browser ones
TITLE = "Cloud spend over budget"  # optional; default: the file name, "Over budget"


def check(budget, *, now):
    """What is firing now: one item per instance. An empty list means all clear."""
    month = now.strftime("%Y-%m")
    items = []
    for r in budget:
        if r["month"] != month or not r["projected"] or not r["budget"]:
            continue
        over = r["projected"] / r["budget"] - 1
        if over > 0.10:
            items.append(
                {
                    "key": r["provider"],
                    "summary": f"{r['provider']} projected ${r['projected']:,.0f} "
                    f"vs budget ${r['budget']:,.0f} (+{over:.0%})",
                    "values": {"projected": r["projected"], "budget": r["budget"]},
                }
            )
    return items
```

```yaml
# dashboard.yml
alerts:
  over_budget:
    notify: [data-alerts]          # notifier names from dashsmith.yml; at least one
    owners: [someone@example.com]  # mentioned in FIRING and reminders; optional
    remind_every: 24h              # 30m, 4h, 1d…; "never" sends no reminders; default 24h
    fire_after: 2                  # scheduled refreshes in a row it must breach before [FIRING]; default 1
    resolve_after: 2               # scheduled refreshes in a row it must be clear before [RESOLVED]; default 1
```

- The module's docstring, at the top of `alerts/<name>.py`, is the alert's **description**: the alerts page
  shows it under the title, for people who don't read Python. Write it in plain language: what the alert
  watches, the threshold, and who it is for. `check`'s own docstring documents the code and is not shown.
- `description:` on the alert's entry in `dashboard.yml` takes its place when given; it must be a non-empty
  string:

  ```yaml
  alerts:
    over_budget:
      notify: [data-alerts]
      description: >-
        Posts when a cloud provider's projected spend for the current month is more than 10% over its budget,
        one message per provider.
  ```

  With neither, the page shows no description.

- `check` gets each input's stored rows (a list of dicts), as a transform's `build` does. It may declare a
  keyword-only `now` (an aware UTC datetime); dashsmith passes the time of the evaluation. It may also declare a
  keyword-only `firing`: a frozenset of the keys firing now (firing or recovering, see
  [Fire after, resolve after](#fire-after-resolve-after)), to apply a lower threshold to them.
- Inputs are `serve: browser` datasets. A `serve: query` dataset (see [query-datasets.md](query-datasets.md))
  is not one: watch a query or a transform that aggregates to the figure the alert checks, which the page can
  show too.
- Each item is one **instance** with its own episode: AWS and GCP fire and resolve on their own.
  - `key` (required): a string of up to 200 characters, unique within one result.
  - `summary` (required): one line shown in the messages and on the page.
  - `values` (optional): a mapping shown as a small table on the page.
  - `as_of` (optional): the date the data runs to, shown as "data through". Without it, messages show the
    oldest refresh time of the alert's inputs.
- Files starting with `_` in `alerts/` are helpers: `from ._rules import over` works as in `transforms/`.
- An alert file with no entry under `alerts:` in `dashboard.yml`, or an entry with no file, does not load: an
  alert that tells no one is a mistake.

## Routing

The names in `notify` are notifiers defined in `dashsmith.yml`, with the URL messages link to:

```yaml
# dashsmith.yml
public_url: https://dashboards.example.com   # required once any alert exists
notifiers:
  data-alerts:
    type: slack
    token: ${SLACK_BOT_TOKEN}
    channel: C0123456789
  local:
    type: log
```

A notifier `notify` names that `dashsmith.yml` does not define is a `validate` error. Changes to `notify`,
`owners` or `remind_every` apply from the alert's next message; changes to `fire_after` or `resolve_after` from
its next evaluation, on the counts already reached.

## When it runs

After a refresh in which at least one of the alert's inputs ran (on its cron, at start-up or on "Refresh now"),
once that refresh's transforms are done. An alert has no schedule of its own. With the scheduler on, an alert
that has never been evaluated (one just added to a dashboard whose results are fresh) is also evaluated at
start-up, on the stored rows, once the start-up refresh is done; that first evaluation notifies like any other.

Only an evaluation after a **scheduled** refresh of one of the alert's inputs (or of a dataset they are built
from) counts toward `fire_after` and `resolve_after`. An evaluation after "Refresh now", after the start-up
refresh, or the first evaluation at start-up, still runs `check` and still fires and resolves an alert whose
counts are 1, but starts, advances and ends no count: see [Fire after, resolve after](#fire-after-resolve-after).

The refresher's scheduler, every 30 seconds, also works from the stored state without running `check`: it sends
reminders that are due and retries messages that a notifier did not accept. With the scheduler off
(`scheduler: false` or `serve --no-scheduler`), those retries, reminders and error notices wait for the alert's
next evaluation.

## Lifecycle

With `fire_after` and `resolve_after` at their default of 1, an instance has two states, `normal` and `firing`
(above 1, see [Fire after, resolve after](#fire-after-resolve-after)). One evaluation decides, for each key,
whether it fires now; a key seen before and missing from the result does not.

| Was | Fires now | Acknowledged | Becomes | Message |
|---|---|---|---|---|
| normal | yes | – | firing | `[FIRING]`, a new thread |
| firing | yes | no | firing | `[STILL FIRING Nh]` once `remind_every` has passed since the last message |
| firing | yes | yes | firing | none: the acknowledgement holds reminders |
| firing | no | – | normal | `[RESOLVED]`, with the acknowledgement if there was one |
| normal | no | – | normal | none |

`N` is the whole hours since the episode started. Each episode is one thread: `[FIRING]` opens it and is also
its first reply, every later message is a reply, and the first message is rewritten to the latest status, so the
channel shows where each instance stands and the thread its whole history. A notifier without threads sends each
message once, on its own.

```
[FIRING] Cloud spend over budget — AWS
AWS projected $18,412 vs budget $16,447 (+12%)
Cloud costs · data through 2026-12-07
See the dashboard → https://dashboards.example.com/d/cloud-costs/
Acknowledge → https://dashboards.example.com/d/cloud-costs/alerts/#over_budget/AWS
Owners: someone@example.com
```

## Fire after, resolve after

Data that is noisy on one refresh (a partial day, an early-month projection, a source that loads late) should
not page anyone, and a row that drops out of one partial load should not end an episode. Two keys on the alert's
entry handle that, counted in scheduled refreshes:

| Key | Type | Default | Meaning |
|---|---|---|---|
| `fire_after` | whole number, 1-100 | `1` | An instance fires on its Nth scheduled evaluation in a row that returns its key. Before that it is **pending**: no message, no thread. |
| `resolve_after` | whole number, 1-100 | `1` | A firing instance resolves on its Nth scheduled evaluation in a row that does not return its key. Before that it is **recovering**: no message. |

They count evaluations, not time: `fire_after: 30m` is a `validate` error. `dashsmith validate` prints what the
counts mean for the alert's crons, for example "fires after 2 scheduled refreshes in a row (about 1 day of
breaching)" for a daily refresh. With both at 1, `pending` and `recovering` never happen and the alert behaves as
the [Lifecycle](#lifecycle) table says.

With `F` = `fire_after` and `R` = `resolve_after`, a scheduled evaluation moves an instance like this:

| Was | Returns its key | Count | Becomes | Message |
|---|---|---|---|---|
| normal | yes | F = 1 | firing | `[FIRING]` |
| normal | yes | F > 1 | pending, count 1 | none |
| pending | yes | count + 1 < F | pending, count + 1 | none |
| pending | yes | count + 1 = F | firing | `[FIRING]`, with "Breaching for F evaluations since …" |
| pending | no | – | normal | none |
| firing | no | R = 1 | normal | `[RESOLVED]` |
| firing | no | R > 1 | recovering, count 1 | none |
| recovering | no | count + 1 < R | recovering, count + 1 | none |
| recovering | no | count + 1 = R | normal | `[RESOLVED]`, "Clear for R evaluations; fired for Nh; …" |
| recovering | yes | – | firing | none: same episode, same thread, acknowledgement kept |

- **Pending** is not part of an episode: nobody has been told, so nobody is told when it clears. The bell does
  not count it and it can't be acknowledged. The page shows it as "Pending n/F" with its latest summary and
  values.
- **Recovering** is part of the episode: the bell counts it, its thread stays open, it can be acknowledged, and
  an acknowledgement given while firing still holds. It sends no reminders: its check no longer returns it, so a
  reminder would repeat stale numbers. The page shows it as "Recovering n/R" with the last breaching summary.
- **Only scheduled refreshes count.** An evaluation after "Refresh now" or the start-up refresh, and the first
  evaluation of a new alert at start-up, neither advance nor reset a count: they don't start pending or
  recovering, don't move a count on, and don't send a pending instance back to normal or a recovering one back
  to firing. With `fire_after: 1` such an evaluation still fires, and with `resolve_after: 1` it still
  resolves, as any evaluation does. So `fire_after: 3` means three scheduled refreshes in a row, whoever
  clicks "Refresh now" in between.
- **An error advances nothing and resets nothing.** The counts stay where they were and the next successful
  scheduled evaluation continues them; `[ERROR]` and `[ERROR CLEARED]` go out as usual. A long error does not
  resolve a recovering instance.
- A lowered `fire_after` or `resolve_after` applies to the counts already reached: the next scheduled evaluation
  in that direction completes the transition.

### A lower threshold to resolve

A value that hovers around the threshold would fire, resolve and fire again. Declare `firing` and use a lower
bar for the keys already firing:

```python
def check(budget, *, now, firing):
    """`firing`: the keys firing or recovering now."""
    items = []
    for r in budget:
        over = r["projected"] / r["budget"] - 1
        limit = 0.08 if r["provider"] in firing else 0.10  # fire above 10%, stay firing until under 8%
        if over > limit:
            items.append({"key": r["provider"], "summary": f"{r['provider']} +{over:.0%}"})
    return items
```

`firing` holds the keys of firing and recovering instances; a pending key is not in it, so a pending instance
must cross the full threshold every time. `dashsmith validate --run` passes an empty `firing`.

When the condition is about the data's own time axis ("three days in a row in the data"), keep it in the data:
have a transform keep one row per day and let `check` look at the last rows. That does not depend on how often
the data refreshes.

## Acknowledge

`/d/<folder>/alerts/` lists each alert of the dashboard: its description, where it notifies, its owners and reminder cadence,
when it last evaluated and its error, if any. Under each alert are its instances, firing and recovering ones
first, then pending ones, then those back to normal in the last 30 days, with their summary, values and
acknowledgement; below, the dashboard's last 50 messages. The bell in the dashboard's top bar opens it and shows
how many instances are firing or recovering.

With `repo_url` set in `dashsmith.yml`, each alert also has a **Source** link to the code of its `check`; see
[Source links](#source-links).

The description is plain text: no markdown, no HTML; a blank line starts a new paragraph.

A firing or recovering instance that is not acknowledged has a form: write why, then **Acknowledge**. That posts
`[ACKED] <title> — <key>` in the thread, with the last summary and a line
`Acknowledged <date> <time> UTC by <who>: <reason>`, rewrites the thread's first message to it, and stops reminders until the instance is back to normal; `[FIRING]` and
`[RESOLVED]` always go out. The acknowledgement belongs to that episode only: the next time the instance fires it
starts unacknowledged.

- The page has the dashboard's access: someone who can't open the dashboard gets "Dashboard not found".
- The acknowledgement is recorded with the viewer's email from [auth](auth.md); with `auth.mode: none` it is
  `anonymous`.
- It applies to the episode firing when the form is sent. An instance that is no longer firing answers "Nothing
  to acknowledge".
- The form is accepted only from the app's own page (same `Origin` or `Referer`), or through an API gateway as
  a write (see [auth](auth.md#through-an-api-gateway)). Through the gateway, send JSON:
  `POST /d/<folder>/alerts/<alert>/ack` with `{"key": "AWS", "reason": "..."}`. A JSON request gets JSON back:
  200 with `{"acknowledged": true, "dashboard", "alert", "key", "by"}`, or the error's status (400, 403, 404,
  409, 413) with `{"detail"}`.

### Source links

The link opens the file that defines `check`, at the line its definition starts:

```
<repo_url>/blob/<repo_ref>/<repo_dir>/<path>#L<line>
```

- `<path>` is the file's path from the folder holding `dashsmith.yml`. `repo_dir` says where that folder is in
  the repository: for a project in `analytics/` of its repository, set `repo_dir: analytics`. Without it,
  `dashsmith.yml` is taken to be at the repository's root.
- `repo_ref` is the branch, tag or commit to open, `main` by default. The link shows the code on that ref, which
  can differ from the code the app runs.
- A `check` imported from a helper (`from ._rules import check`) links to the helper. A `check` with no source
  lines of its own, such as a `functools.partial`, links to `alerts/<name>.py` without a line. A `check` defined
  outside the project folder has no link.
- The URL has GitHub's shape; GitHub Enterprise, Gitea and Forgejo use the same one. On another host, leave
  `repo_url` unset or point it at a GitHub mirror.

```yaml
# dashsmith.yml
repo_url: https://github.com/acme/data
repo_ref: main          # optional; default main
repo_dir: analytics     # optional; dashsmith.yml is analytics/dashsmith.yml in the repository
```

`GET /api/dashboards/<folder>/alerts` returns the same as JSON: per alert its `name`, `title`, `description`, `firing` count
(firing and recovering instances), `error` and `instances`. Each instance has its `state` (`normal`, `pending`,
`firing` or `recovering`) and `streak`, the count of a pending or recovering instance (0 otherwise), with
`pending_since` while pending.

## Errors

An evaluation that can't decide is an **error**: an input, or a dataset it is built from, failed on its last run
or has no rows yet; `check` raised; or it returned something other than a list of items with a `key` and a
`summary`. Then:

- instance states stay as they are: nothing resolves because data is missing, the counts of pending and
  recovering instances neither advance nor reset, and reminders of firing instances continue;
- one `[ERROR]` message goes out when the alert enters error, and one `[ERROR CLEARED]` when an evaluation
  succeeds again; repeated errors send nothing more;
- the alerts page shows the error under the alert, and the log has the traceback.

A message a notifier does not accept (Slack down, a revoked token) is logged and leaves the instance where it
was: the next scheduler tick sends it again, only to the notifiers that have not accepted it yet. Until it is
delivered, the alerts page marks the alert **Delivery failing** and shows, on the instance, the message kind and
each failing notifier with its last error; an undelivered `[FIRING]` counts as firing for the bell. Once a
notifier can't be reached (a network error, HTTP 429 or 5xx), it is not called again for the rest of that
evaluation or tick, so an outage costs one failed call per alert, not one per instance; any other failure
affects only that message. A notifier that could not be built at start-up is logged and skipped.

## Health check

A quiet channel means either that nothing breached or that the alert never ran. `GET /health/alerts` tells the
two apart, for a scheduler (Airflow, cron, a monitor) to poll: it answers **200** when every alert ran when it
should have, and **503** when one did not, with the same JSON body.

An alert runs after a refresh of its inputs, so it is due after the last scheduled fire of the crons of its
inputs and of every dataset they are built from, read in the dashboard's `timezone`. The grace `late_after`
(minutes, default 30) is the time a fire has to lead to an evaluation: the due fire is the latest one at or
before now minus `late_after`, and an evaluation at or after it counts.

| Status | Meaning | Answers |
|---|---|---|
| `ok` | evaluated at or after the due fire, with no error and every message delivered | 200 |
| `unscheduled` | the scheduler is off (`scheduler: false` or `serve --no-scheduler`), so no run is expected | 200 |
| `late` | last evaluated before the due fire | 503 |
| `never` | never evaluated, although a fire is due | 503 |
| `delivery_failing` | a message is still waiting for a notifier that does not accept it | 503 |
| `error` | the last evaluation is an [error](#errors) | 503 |

When several apply, the first of `error`, `delivery_failing`, then `late` or `never` wins; an error or a failing
delivery shows even when the scheduler is off. A refresh whose query or transform fails still leads to an
evaluation, and that evaluation is an error, so the alert shows `error`. A refresh pass that stops on an
unexpected failure (in the log as `refresh of <folder> stopped`) evaluates nothing, and the alert shows `late`.
An alert that has never been evaluated is evaluated at start-up, once the start-up refresh is done, so a new
alert shows `never` only until then.

| Parameter | Value | Bad or unknown value |
|---|---|---|
| `dashboard` | a dashboard folder: only its alerts | 404 |
| `alert` | an alert name: only alerts with that name | 404 |
| `late_after` | whole minutes, from 0 to 527040 (366 days) | 400 |

```json
{
  "ok": false,
  "checked_at": "2026-12-09T07:00:00+00:00",
  "late_after_minutes": 30,
  "alerts": [
    {"dashboard": "cloud-costs", "alert": "over_budget", "status": "late",
     "expected_by": "2026-12-09T06:00:00+00:00", "last_evaluated_at": "2026-12-08T06:04:12+00:00"}
  ]
}
```

`expected_by` is the due fire, `null` when `unscheduled`. With no alerts the list is empty and the answer is 200.
The route is under `/health`, which needs no sign-in under any [auth](auth.md) mode, so it returns names, statuses
and times only: no values, summaries or error text. Reach it over the private network; the alerts page has the
details.

A scheduler task that fails when an alert did not run, with `curl`:

```sh
curl --fail --silent --show-error "http://dashsmith:8000/health/alerts?late_after=45"
```

or with Airflow's `HttpOperator`, which fails the task on any answer other than 2xx:

```python
from airflow.providers.http.operators.http import HttpOperator

check_alerts = HttpOperator(
    task_id="dashsmith_alerts_ran",
    http_conn_id="dashsmith",  # the app's base URL on the private network
    endpoint="health/alerts",
    method="GET",
    data={"late_after": "45"},
)
```

## Notifiers

| Type | Options | Needs |
|---|---|---|
| `log` | none | nothing: writes each message to the application log, for local runs |
| `slack` | `token`, `channel` (id or name), `members` (email → Slack member id), `timeout` (seconds, default 5) | nothing beyond dashsmith |

The Slack token is a bot token with `chat:write`, and the bot must be in the channel. Each message is an
attachment whose color bar says what it is: red for `[FIRING]` and `[STILL FIRING]`, grey for `[ACKED]`, amber
for `[ERROR]`, green for `[RESOLVED]` and `[ERROR CLEARED]`.

Owners are mentioned by their Slack member id. `members` gives it for each email:

```yaml
notifiers:
  data-alerts:
    type: slack
    token: ${SLACK_BOT_TOKEN}
    channel: C0123456789
    members:
      someone@example.com: U0123ABCD
```

An owner missing from `members` is looked up by email, which needs the `users:read.email` scope; an email Slack
does not know, or a token without that scope, writes the email out as text.

A notifier that can't be built (a missing extra or option, such as an unset token) is logged at start-up, and
the alerts that name it skip it. `dashsmith validate` reports an unknown type or a missing extra; it reads no
credentials, so it does not check tokens.

### Write a notifier

A notifier is a class in any package, registered under the `dashsmith.notifiers` entry point:

```python
# my_package/teams.py
import httpx

from dashsmith.notifiers import Message, Notifier, NotifierConfigError, NotifyError


class TeamsNotifier(Notifier):
    type = "teams"  # `type:` in dashsmith.yml
    requires = None  # or (module, extra) when it needs a dashsmith extra

    def __init__(self, name, webhook_url):
        super().__init__(name)
        self.webhook_url = webhook_url

    @classmethod
    def from_config(cls, name, options):
        if not options.get("webhook_url"):
            raise NotifierConfigError(f"notifier '{name}' needs webhook_url")
        return cls(name, options["webhook_url"])

    def send(self, message: Message) -> dict:
        response = httpx.post(self.webhook_url, json={"text": message.text()}, timeout=5)
        if response.status_code >= 300:
            raise NotifyError(f"Teams: HTTP {response.status_code}")
        return {}  # a JSON-able reference, passed back to reply and update
```

```toml
# my_package's pyproject.toml
[project.entry-points."dashsmith.notifiers"]
teams = "my_package.teams:TeamsNotifier"
```

- `send` delivers a new message and returns a reference to it. `reply(parent, message)` posts in its thread
  (default: `send`) and `update(parent, message)` rewrites it (default: nothing). Where the service has threads,
  override them and set `threads = True`: the first message of an episode is then also posted as its first
  reply.
- Raise `NotifyError` when a delivery fails; dashsmith keeps the state and retries. Raise its subclass
  `TransientError` (from `dashsmith.notifiers`) when the service can't be reached or is overloaded (a network
  error, HTTP 429 or 5xx): dashsmith then stops calling the notifier for the rest of that evaluation or tick.
- A `Message` has `kind` (`fire`, `reminder`, `resolved`, `acked`, `error`, `error_cleared`), `headline`,
  `lines`, `links` (label, URL) and `mentions` (emails); `message.text()` is the plain-text form.

## Try it: validate --run

```bash
dashsmith validate                    # alerts load, their notifiers are defined and installed, public_url is set
dashsmith validate --run cloud-costs  # also runs the queries and transforms, then evaluates each alert
```

`--run` evaluates each alert on the rows it just computed, as a first evaluation, and prints how many instances
fire and the messages it would send. With `fire_after` above 1 it prints each breaching instance as
`pending (1 of F)`, then evaluates the same rows until they fire and prints the `[FIRING]` messages that would
go out on the Fth scheduled refresh in a row. It sends nothing, writes nothing and needs no notifier credentials.

## The contract

Three modules make up the alert contract, the part another alerting system can take as it is. They import only
the standard library and each other, and know nothing about dashboards, datasets or files:

| Module | What it holds |
|---|---|
| `dashsmith.alerting.lifecycle` | instance keys, states, the transition table, reminders, acknowledgements, per-notifier delivery, the `StateStore` interface |
| `dashsmith.notifiers.base` | `Message`, `Notifier`, the delivery errors, and `deliver_in_thread`, the thread rule |
| `dashsmith.notifiers.slack` | the Slack notifier: threads, colors by kind, mentions |

A system that uses them supplies its own checks, its own `StateStore` and its own message text; the rules for
when to send what, and how an episode reads in Slack, are the same everywhere.

## Where state lives

Alert state is kept in files next to the cached results, under `<cache_dir>/_alerts/<folder>/`:

- `<alert>.json`: each instance's state, its pending or recovering count, when it started firing, its last
  summary and values, the message
  references of its thread, its acknowledgement and any message still to deliver; and the alert's last
  evaluation and error.
- `events.jsonl`: every message sent and every acknowledgement, the page's history.

Mount `cache_dir` on a volume (the image's `/data`) so state survives a restart. Losing it loses the open
episodes: each instance still firing sends a fresh `[FIRING]` in a new thread on its next evaluation, and the
acknowledgements and history are gone. Counts of pending and recovering instances are lost too: an instance
still breaching starts again from pending. A state file written by a dashsmith without `fire_after` loads as it
is, every instance with a count of 0.

An alert removed from the project leaves its file in place; `serve` logs a warning at start-up naming its open
episodes and sends nothing for them.
