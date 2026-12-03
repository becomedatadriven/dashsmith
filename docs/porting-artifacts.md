# Moving a claude.ai artifact to dashsmith

A claude.ai Dashboard artifact queries the warehouse with the viewer's own connection each time it opens. On
dashsmith the same page reads results that a service account computed on a schedule, so anyone can open it and
nobody needs warehouse access.

1. **Queries.** Each query the artifact runs becomes `queries/<dataset>.sql`, named as the page reads it in
   `dash.data('<dataset>')`. Replace hard-coded dates with expressions (`today() - 1`), since the query runs
   unattended every day.
2. **Processing outside the page.** Scripts that post-process results (a model, a forecast, rules over several
   result sets) become `transforms/<name>.py` with `INPUTS` and `build()`.
3. **The page.** Copy the artifact's HTML body, styles and scripts into `index.html`. `dash.data`, `dash.draw`,
   `dash.calc`, `dash.params`, `dash.setParams` and `dash.setLink` work as in the artifact. Drop `<html>`,
   `<head>` and any script tag that loads d3.
4. **Styles.** Scope the artifact's CSS under one root element; never style `body` or bare tags.
5. **Schedule.** Set `refresh` in `dashboard.yml` to run after the pipelines that load the data.
6. **Prove it.** `dashsmith validate --run <folder>` runs every query and transform; compare the numbers with
   the artifact's. `dashsmith serve --only <folder>` and open the page with the browser console open.
