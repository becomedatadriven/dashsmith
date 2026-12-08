# dashsmith, Streamlit, Evidence, Lightdash, Tableau, Looker

Good tools that answer different questions. This page says where dashsmith fits and where another one is the
better choice.

| | dashsmith | Streamlit | Evidence | Lightdash |
|---|---|---|---|---|
| A dashboard is | a folder: SQL files, one HTML page, optional Python | a Python script | Markdown pages with SQL blocks | charts built in a UI on a dbt project |
| Queries run | on a schedule, as a service account | when someone opens or interacts with the app | at build time | when someone opens or explores |
| The page | any HTML, d3 and a small runtime | Streamlit's widgets and components | Evidence's components | Lightdash's chart types |
| Viewers need | your login (proxy or OIDC), or none | access to the app | access to the built site | a Lightdash account |
| Served by | one Python app (or a static copy) | a Python server per app | any static host | the Lightdash server and its database |
| Ad hoc exploration | no | if you build it | no | yes, the main use |
| Needs dbt | no | no | no | yes |

## Pick dashsmith when

- **A coding agent writes your dashboards.** A dashboard is SQL, HTML and optional Python, which every model
  writes fluently, so the agent learns no modelling language, chart configuration or tool API first.
  `dashsmith init` writes the guide and skills that teach it the rest. A claude.ai artifact moves over with its
  page unchanged ([porting](porting-artifacts.md)).
- **The chart you need is not in the tool's list.** The page is HTML and d3: any chart a browser can draw, in the
  layout you want, without waiting for a vendor to ship it.
- **Pages must load at once for everyone, whatever the query costs.** The queries run on their cron, not on a
  page view, so one heavy query serves everyone and nobody needs warehouse access.
- **Python belongs between the SQL and the page** (a forecast, a model, rules over several result sets), or
  **alerts belong next to the dashboard** they watch.

## Pick another tool when

- **People explore the data themselves**, slicing by any dimension and saving their own charts: Lightdash, on a
  dbt project, is built for that. dashsmith shows the views someone designed.
- **The app is interactive Python**: forms, a model run per input, file uploads. Streamlit is the better fit;
  dashsmith's Python runs on a schedule, not per click.
- **You want reports written as prose with charts**, built once and hosted anywhere with no server: Evidence. (A
  dashsmith project can also be exported as a static site with [`dashsmith export`](export.md), but its pages are
  HTML, not Markdown.)
- **The data must be current to the second.** dashsmith serves the last scheduled run; a monitoring tool such as
  Grafana suits per-second metrics.

## Tableau, Looker, Power BI

The BI suites sit further from dashsmith than the tools above, but they are what most teams already run.

| | dashsmith | Tableau | Looker | Power BI |
|---|---|---|---|---|
| A dashboard is | a folder of SQL, HTML and optional Python | a workbook built by drag and drop | tiles on LookML explores | a report built by drag and drop, measures in DAX |
| What an agent must learn | nothing beyond SQL, HTML and Python | calculated fields, workbook XML or the REST API | LookML and the Looker API | DAX, Power Query M and the report format |
| Charts | anything a browser can draw | Tableau's marks, extensions for more | Looker's visualizations, custom ones in JavaScript | Power BI's visuals, custom ones in TypeScript |
| Lives in | git, reviewed as a pull request | the Tableau server, versioned there | LookML in git, dashboards in the Looker instance | the Power BI service, `.pbip` files in git |
| Cost | free, one Python app | per seat | per instance and seat | per seat |

Pick one of them when many people who do not write code build their own reports, when a governed semantic
layer shared by every report matters more than any one page, or when the company already pays for it and its
dashboards are good enough. dashsmith fits next to them for the pages an agent should write and change in a pull
request, and for the charts and Python their catalogue does not cover.

## Running them side by side

They do not exclude each other. A common split: Lightdash for exploration on the dbt models, dashsmith for the
curated dashboards and alerts everyone opens every day, Streamlit for the odd interactive tool.
