---
name: dashboards-access
description: Use when someone asks who can see a space or dashboard, wants to give or take away access, add a group, restrict or open a space, let an outside client or a service token in, or edits access.yml in a dashsmith project.
---

# Access to spaces

Who sees what is decided in one file, `access.yml` at the project root, and nowhere else. Never put access
in `space.yml`, `dashboard.yml` or the page, and never hide a dashboard by leaving it out of the sidebar.

## The rules

- **Access is per space.** A dashboard straight under `dashboards/` is in the `default` space. A dashboard
  needing a narrower audience than its space moves to its own space folder; its link `/d/<slug>/` stays.
- **No rule = everyone.** A space not listed under `spaces:` is open to everyone who passes the project-wide
  sign-in rule (`auth.allowed_domains` / `auth.allowed_emails` in `dashsmith.yml`).
- **A rule** is a list (short for `allow`) or `{allow: [...], deny: [...]}`, each a non-empty list.
  A person opens the space when they match `allow` (or there is no `allow`) and do not match `deny`.
- **Deny beats allow, admins beat both.** `admins:` see every space.
- **Entries:** a group name, an email, `"@domain"` (exact domain, no subdomains; quote it), or a service token
  `<client-id>.access`. Matching ignores case. Groups can contain groups; a person can be in many groups.
- **Spaces narrow, never widen.** An outside person must also be in `auth.allowed_domains` or
  `auth.allowed_emails`, or they get the project's Forbidden page.
- `default` takes a rule like any space. When outside people are let in, put a `deny` on `default` and on
  every internal space, or they see the internal dashboards.
- Keys starting with `x-` are ignored, so they hold YAML anchors for a rule reused by many spaces.
- `export: false` in a rule hides Download data on the space's dashboards (admins keep it). It is not a
  boundary: anyone who opens the dashboard can read its datasets.
- Rows per person (`row_filters`) are in `access.yml` too; for those, use the `dashboards-filters` skill
  (`.claude/skills/dashboards-filters/SKILL.md`).

```yaml
admins: [data-engineers]
groups:
  everyone: ["@acme.com"]
  data-engineers: [ann@acme.com, bob@acme.com]
  data: [data-engineers, cy@acme.com]
  client-x: ["@client-x.com"]
x-internal: &internal {deny: [client-x]}
spaces:
  default: *internal
  growth: *internal
  finance: [data, cfo@acme.com]
  client-x: {allow: [client-x, data]}
```

## Changing access

1. Read `access.yml` and the space folders under `dashboards/`. A space key must match a folder name.
2. Make the smallest change that does what was asked. Prefer adding a person to an existing group over
   listing them on a space; prefer a group over repeating emails.
3. Run `dashsmith validate`. It fails on a misspelt group or space, an empty rule, a repeated key or a group
   cycle, and prints who can open each space.
4. Compare the `spaces:` block before and after the change, and state in the pull request who gains and who
   loses each space. A change that opens a space to more people than asked is wrong even if validate passes.
5. When outside people are involved, check `auth.allowed_*` in `dashsmith.yml` and the `deny` on `default`.

The change reaches the running app with a deploy. A refused dashboard answers like a missing one (404), and
a space you cannot open is absent from the sidebar, home page, search and API.
