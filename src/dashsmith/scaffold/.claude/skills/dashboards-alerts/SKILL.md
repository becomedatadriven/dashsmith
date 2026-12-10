---
name: dashboards-alerts
description: Use when someone wants to be told when a dashboard's numbers cross a line (over budget, a drop, a stale feed), adds or changes an alert, its routing, owners or reminders, sets up a notifier (Slack, log, a plugin), tests an alert, or asks why an alert fired, didn't fire, flaps, or keeps reminding.
---

# Alerts on dashboard data

An alert is `dashboards/<…>/<folder>/alerts/<name>.py`: a Python check over the dashboard's datasets that runs
after each refresh of its inputs. docs/alerts.md in the dashsmith repo is the reference; this is how to work
with it.

## Decide where the logic goes

- **The numbers go in a transform, the comparison in the alert.** If the alert needs a projection, a rate, a
  join or a budget, build it as a dataset (`transforms/<name>.py`) so the dashboard shows the same figure the
  alert fires on. The alert reads that dataset and only decides what crosses the line.
- An alert reads datasets by name in `INPUTS`, like a transform; it does not import `transforms/`. Code shared
  by several alerts goes in `alerts/_helpers.py` (files starting with `_` are helpers):
  `from ._helpers import over`.
- An alert has no schedule. It runs when its inputs refresh, so its cadence is the dashboard's `refresh:`
  cron. Need it checked more often? Refresh the data more often.

## Write it

```python
# alerts/over_budget.py
"""Posts when a cloud provider's projected spend for the current month is more than 10% over its budget, one
message per provider. For the people who own the cloud budget."""

INPUTS = ["budget"]
TITLE = "Spend over budget"  # optional


def check(budget, *, now):  # `now`: optional keyword, an aware UTC datetime
    month = now.strftime("%Y-%m")
    items = []
    for r in budget:
        if r["month"] != month or not r["projected"] or not r["budget"]:
            continue
        over = r["projected"] / r["budget"] - 1
        if over > 0.10:
            items.append(
                {
                    "key": r["provider"],  # one instance per key, its own episode
                    "summary": f"{r['provider']} projected ${r['projected']:,.0f} vs ${r['budget']:,.0f} (+{over:.0%})",
                    "values": {"projected": r["projected"], "budget": r["budget"]},  # optional, shown on the page
                    "as_of": r["through"],  # optional: "data through" in messages
                }
            )
    return items  # [] = all clear
```

- **Always start the file with a plain-language module docstring**: what the alert watches, the threshold, and
  who it is for. The alerts page shows it under the title, as the alert's description, to people who don't
  read Python, so write it for them: no function names, no code. `check`'s docstring is for developers and is
  not shown. `description:` on the entry in `dashboard.yml` replaces the docstring when set.
- Return what is firing **now**. A key seen before and missing now resolves. Never return a key for "ok".
- **Keys** are short, stable and readable: they appear in headlines and in the acknowledge link
  (`#<alert>/<key>`). Use `AWS`, `GCP`, not `bigquery-gcp` or a row id. Changing a key's spelling ends the old
  episode and starts a new one.
- Skip rows the check can't judge (missing projection, zero budget) rather than firing on them.
- Every alert file needs an entry in `dashboard.yml`, and every entry a file, or neither loads:

```yaml
alerts:
  over_budget:
    notify: [data-alerts]          # notifier names from dashsmith.yml; at least one
    owners: [someone@example.com]  # mentioned in FIRING and reminders
    remind_every: 24h              # 30m, 4h, 1d, never; default 24h
    fire_after: 2                  # optional; default 1, see below
    resolve_after: 2               # optional; default 1, see below
```

`remind_every` is per alert. A reminder repeats the last evaluation's summary, so shorter than the refresh
cron repeats the same numbers.

## Noisy data: fire after, resolve after

Both default to 1: fire on the first breaching evaluation, resolve on the first clear one. Raise them when the
data is noisy:

- **Noisy partial data** (an early-month projection, a partial day, a source that loads late):
  `fire_after: 2`. The instance is *pending* until the second scheduled refresh in a row also breaches; no
  message goes out while pending, and it is dropped silently if it clears.
- **A row that may vanish for one refresh**: `resolve_after: 2`. A firing instance missing once is
  *recovering*, not resolved: same thread, acknowledgement kept, no reminders, back to firing if it returns.
- They count **scheduled refreshes in a row**, not time: `fire_after: 30m` is an error, and `dashsmith validate`
  prints what the counts mean for the crons ("about 1 day of breaching"). "Refresh now", the start-up refresh
  and the start-up evaluation of a new alert move no count; with a count of 1 they still fire and resolve.
- An evaluation in error moves no count either way.

**A value hovering around the threshold** fires, resolves and fires again. Declare the optional keyword
`firing` (a frozenset of the keys firing or recovering now) and use a lower bar for them:

```python
def check(budget, *, now, firing):
    ...
    limit = 0.08 if r["provider"] in firing else 0.10  # fire above 10%, stay firing until under 8%
```

**A condition about the data's own time axis** ("three days in a row in the data") belongs in the data, not in
`fire_after`: have a transform keep one row per day and let `check` read the last rows, so the condition does
not depend on how often the data refreshes.

## Notifiers

In `dashsmith.yml`, with `public_url` (the links in messages; required once any alert exists):

```yaml
public_url: https://dashboards.example.com
notifiers:
  data-alerts:
    type: slack
    token: ${SLACK_BOT_TOKEN:-}
    channel: ${ALERTS_SLACK_CHANNEL:-C0123456789}
    members:                       # email -> Slack member id, to mention owners
      someone@example.com: U0123ABCD
```

- The bot needs `chat:write` and must be in the channel. Owners not in `members` are looked up by email, which
  needs `users:read.email`; without it they are written as plain text.
- An unset token leaves the notifier unbuilt: the app logs it at start-up and the alert only shows on its page.
  Never write a token into a file; it comes from the environment.
- `type: log` writes messages to the application log, for local runs.

## Test it without posting anywhere real

1. `dashsmith validate`: the alert loads, `notify` names a defined notifier, the file and entry match.
2. `dashsmith validate --run <folder>`: runs the queries, the transforms and every alert's first evaluation and
   prints the messages it would send; with `fire_after` above 1 it prints the pending instances, then the
   `[FIRING]` they would send on the last refresh. It sends nothing and needs no notifier credentials.
3. For a real-looking run in Slack, point the notifier at a test channel (`ALERTS_SLACK_CHANNEL=<test channel>`).
   **Before any local `dashsmith serve`, unset the token or redirect the channel**: a local serve evaluates
   alerts at start-up and posts for real, including `[ERROR]` when the warehouse is unreachable from a laptop.

## What people see

- Each episode is one thread. `[FIRING]` opens it and is its first reply; `[STILL FIRING Nh]`, `[ACKED]` and
  `[RESOLVED]` are replies; the first message is rewritten to the latest status. In Slack the color bar is red
  while firing, grey once acknowledged, green when resolved, amber for `[ERROR]`.
- `/d/<folder>/alerts/` (the bell in the dashboard's top bar) lists the dashboard's alerts, their instances,
  messages not delivered yet and the last 50 messages. Pending instances show "Pending n/F", recovering ones
  "Recovering n/R". With `repo_url` in `dashsmith.yml`, each alert links to the code
  of its `check` on GitHub (`repo_ref` and `repo_dir` say which branch and where the project sits). A firing
  or recovering instance is acknowledged there, with a reason; that stops reminders until it resolves.
- A failed input (or a dataset it is built from), `check` raising, or a malformed result is an **error**: one
  `[ERROR]`, states frozen, one `[ERROR CLEARED]` when it evaluates again.

## Why did it (not) fire?

- Open `/d/<folder>/alerts/`: last evaluation time, error, each instance's last summary and values, and any
  delivery still failing.
- Didn't fire: did an input refresh since the data changed? Is `check` filtering the row out (month, missing
  value)? Is it pending, waiting for `fire_after` scheduled refreshes in a row (a "Refresh now" does not count)?
  Run `dashsmith validate --run <folder>` to see what it returns now.
- Keeps reminding: nobody acknowledged it, and it still fires on each refresh. Acknowledge it, fix the cause,
  or raise `remind_every`.
- "Delivery failing" on the page: the notifier refused (bot not in channel, revoked token) or Slack was down; it
  retries on the next scheduler tick.
- Did it run at all? `GET /health/alerts` gives each alert's status (`ok`, `late`, `never`, `error`,
  `delivery_failing`, `unscheduled`) against its inputs' crons, 200 when all ran and 503 otherwise; a scheduler
  can poll it (`?late_after=<minutes>`, default 30). It shows no values or error text: the alerts page has those.
