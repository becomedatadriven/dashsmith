# Static export

`dashsmith export` writes a static copy of a project: the home page, every dashboard page, each dataset as a JSON
file and the assets. Any static host serves it: GitHub Pages, an S3 bucket, a CDN, `python -m http.server`.

```bash
dashsmith export site                      # served at the root of a domain
dashsmith export site --base /dashboards/  # served under a path, e.g. a GitHub Pages project site
dashsmith export site --only revenue,costs # some dashboards only
```

- **Data.** Datasets that are outdated run first, as when `dashsmith serve` starts: no result yet, SQL that
  changed, or a scheduled run missed since the last one. The others come from the cache (`cache_dir`). A copy is
  a snapshot; run the export again, e.g. on a schedule in CI, to refresh it.
- **Open spaces only.** A static host has no login, so dashboards in a space that `access.yml` restricts are left
  out, and the command says which. `auth` in `dashsmith.yml` does not apply to the copy.
- **No row filters.** A row filter needs a signed-in person, so dashboards holding a dataset that `row_filters`
  in `access.yml` lists are left out, and the command says which. A row filter on a `serve: browser` dataset
  stops the export, as it stops `dashsmith serve`.
- **No views, no filters.** A static host cannot run SQL, so dashboards with views or filters are left out,
  and the command says which. The copy holds `serve: browser` datasets only.
- **No alerts, no refresh.** Alerts are not evaluated and nothing is sent; the pages have no "Refresh now"
  button and no alerts bell.
- **Exit code.** 1 when a dataset carries an error (its page would show it), so a scheduled job can skip
  publishing that copy. The copy is written either way.

The pages are the same as on the server: `dash.data`, `dash.draw` and the rest work unchanged. A page that builds
URLs of its own uses `dash.api(path)`, and `dash.isStatic` tells it it is a copy.

## GitHub Pages

The dashsmith demo is published this way, from [`examples/demo`](../examples/demo), by
[`.github/workflows/demo.yml`](../.github/workflows/demo.yml): every day and on each change, it exports the project
with `--base /<repository>/` and deploys the folder with `actions/deploy-pages`. In the repository's settings,
Pages takes its source from GitHub Actions.
