"""The page runtime in static/dash.js, run under node with the stub browser of tests/js/harness.js."""

import json
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).parent.parent
DASH_JS = ROOT / "src" / "dashsmith" / "static" / "dash.js"
HARNESS = ROOT / "tests" / "js" / "harness.js"

pytestmark = pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")

TREND = (
    "setManifest({slug: 'x', datasets: [], views: ['trend'],"
    " filters: [{name: 'state', type: 'select', multiple: true}, {name: 'year', type: 'select', multiple: false},"
    " {name: 'period', type: 'date-range', multiple: false}]});"
)


def run(body: str):
    """Run `body` (an async function body) after the harness set up the stub browser; return its JSON value."""
    done = subprocess.run(
        ["node", str(HARNESS), str(DASH_JS), body], capture_output=True, text=True, timeout=30, check=False
    )
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)


def test_view_fetches_with_filter_values():
    out = run(
        TREND
        + """
      location.search = '?state=A&state=B'; load(); fireDOMContentLoaded();
      return fetches.map(f => f.url);
    """
    )
    assert out == ["/api/dashboards/x/views/trend?state=A&state=B"]


def test_view_query_carries_only_declared_filters():
    out = run(
        TREND
        + """
      location.search = '?tab=2&year=2026&state=A'; load(); fireDOMContentLoaded();
      return fetches.map(f => f.url);
    """
    )
    assert out == ["/api/dashboards/x/views/trend?year=2026&state=A"]


def test_view_is_loading_until_its_response_lands():
    out = run(
        TREND
        + """
      load(); fireDOMContentLoaded();
      const before = dash.view('trend').status;
      resolve(0, {status: 'ok', rows: [{n: 1}], truncated: false}); await tick();
      return [before, dash.view('trend')];
    """
    )
    assert out == ["loading", {"status": "ok", "data": [{"n": 1}], "error": None, "truncated": False}]


def test_newer_change_aborts_the_older_request():
    out = run(
        TREND
        + """
      load(); fireDOMContentLoaded(); dash.setParams({state: ['C']});
      resolve(1, {status: 'ok', rows: [{n: 2}], truncated: false});
      resolve(0, {status: 'ok', rows: [{n: 1}], truncated: false});
      await tick();
      return [fetches[0].signal.aborted, fetches[1].url, dash.view('trend').data];
    """
    )
    assert out == [True, "/api/dashboards/x/views/trend?state=C", [{"n": 2}]]


def test_params_returns_a_list_for_a_multiple_filter():
    out = run(
        TREND
        + """
      location.search = '?state=A&state=B&year=2026&tab=t'; load();
      const all = dash.params();
      location.search = ''; const none = dash.params();
      return [all, none.state];
    """
    )
    assert out == [{"state": ["A", "B"], "year": "2026", "tab": "t"}, []]


def test_set_params_writes_repeated_keys_and_drops_empty_lists():
    out = run(
        TREND
        + """
      location.search = '?tab=t'; load();
      dash.setParams({state: ['A', 'B'], year: '2025'});
      const written = location.search;
      dash.setParams({state: [], year: null});
      return [written, location.search];
    """
    )
    assert out == ["?tab=t&state=A&state=B&year=2025", "?tab=t"]


def test_a_change_outside_the_filters_does_not_refetch_views():
    out = run(
        TREND
        + """
      load(); fireDOMContentLoaded();
      dash.setParams({tab: 'b'});
      dash.setParams({year: '2025'});
      return fetches.map(f => f.url);
    """
    )
    assert out == ["/api/dashboards/x/views/trend", "/api/dashboards/x/views/trend?year=2025"]


def test_view_error_body_becomes_error_status():
    out = run(
        TREND
        + """
      setManifest({slug: 'x', datasets: [], views: ['trend', 'gone'], filters: []});
      load(); fireDOMContentLoaded();
      resolve(0, {name: 'trend', status: 'error', rows: [], truncated: false, error: 'view failed (id 7)'});
      resolve(1, {detail: 'x has no view named gone'}, 404);
      await tick();
      return [dash.view('trend'), dash.view('gone').status, dash.view('gone').error, dash.view('nope').status];
    """
    )
    assert out == [
        {"status": "error", "data": None, "error": "view failed (id 7)", "truncated": False},
        "error",
        "x has no view named gone",
        "error",
    ]


def test_truncated_flag_reaches_the_page():
    out = run(
        TREND
        + """
      load(); fireDOMContentLoaded();
      resolve(0, {status: 'ok', rows: [{n: 1}], truncated: true, max_rows: 1}); await tick();
      return dash.view('trend').truncated;
    """
    )
    assert out is True


def test_draw_runs_again_when_a_view_lands():
    out = run(
        TREND
        + """
      load(); const seen = [];
      dash.onData(() => seen.push(dash.view('trend').status));
      fireDOMContentLoaded(); dash.setParams({year: '2025'}); await tick();
      resolve(1, {status: 'ok', rows: [], truncated: false}); await tick();
      return seen;
    """
    )
    assert out == ["loading", "ok"]


def test_reload_fetches_datasets_and_views_again():
    out = run(
        TREND
        + """
      setManifest({slug: 'x', datasets: ['rows'], views: ['trend'], filters: []});
      load(); fireDOMContentLoaded(); dash.reload(); dash.reloadViews();
      return [fetches.map(f => f.url), fetches.filter(f => f.signal && f.signal.aborted).length];
    """
    )
    assert out == [
        [
            "/api/dashboards/x/datasets/rows",
            "/api/dashboards/x/views/trend",
            "/api/dashboards/x/datasets/rows",
            "/api/dashboards/x/views/trend",
            "/api/dashboards/x/views/trend",
        ],
        2,
    ]


def test_a_filter_change_is_announced_to_the_page():
    out = run(
        TREND
        + """
      load(); const seen = [];
      addEventListener('dashsmith:params', () => seen.push(location.search));
      dash.setParams({tab: 'b'}); dash.setParams({state: ['A']});
      return seen;
    """
    )
    assert out == ["?tab=b", "?tab=b&state=A"]
