"""The docs, the README and the scaffold's agent guide say what the code does."""

import argparse
import re
from pathlib import Path

import yaml

from dashsmith.cli import cmd_init

ROOT = Path(__file__).resolve().parent.parent
DOCS = ROOT / "docs"
SCAFFOLD = ROOT / "src" / "dashsmith" / "scaffold"
SKILLS = SCAFFOLD / ".claude" / "skills"
RESULTS_AS_JSON = re.compile(r"JSON file|\.json\b.*cache_dir")


def _frontmatter(path: Path) -> dict:
    text = path.read_text()
    assert text.startswith("---\n"), path
    head, _, _ = text[4:].partition("\n---\n")
    return yaml.safe_load(head)


def test_scaffold_skills_exist_and_have_frontmatter():
    names = sorted(p.name for p in SKILLS.iterdir() if p.is_dir())
    assert names == ["dashboards-access", "dashboards-alerts", "dashboards-filters"]
    for name in names:
        meta = _frontmatter(SKILLS / name / "SKILL.md")
        assert meta["name"] == name
        assert meta["description"].startswith("Use when")
    assert _frontmatter(SKILLS / "dashboards-filters" / "SKILL.md")["description"] == (
        "Use when a dashboard needs filters, a dataset too large for the browser, serve: query, views, "
        "or per-person row access in access.yml."
    )


def _paragraphs_outside_the_import(text: str) -> str:
    """query-datasets.md without its paragraph on importing the JSON cache files."""
    return "\n\n".join(p for p in text.split("\n\n") if "_imported" not in p)


def test_no_doc_says_results_are_json_files():
    files = [*sorted(DOCS.glob("*.md")), ROOT / "README.md", *sorted(p for p in SCAFFOLD.rglob("*") if p.is_file())]
    for path in files:
        if path == DOCS / "alerts.md":
            continue
        text = path.read_text()
        if path == DOCS / "query-datasets.md":
            text = _paragraphs_outside_the_import(text)
        assert not RESULTS_AS_JSON.search(text), f"{path.relative_to(ROOT)}: {RESULTS_AS_JSON.search(text)[0]!r}"


def test_configuration_names_the_store_file_and_the_store_keys():
    text = (DOCS / "configuration.md").read_text()
    assert "dashsmith.duckdb" in text
    assert "_alerts/" in text
    for key in ("`stores`", "`store`", "`views`", "`serve`", "query-datasets.md"):
        assert key in text, key


def test_query_datasets_page_has_its_sections_in_order():
    text = (DOCS / "query-datasets.md").read_text()
    headings = [line[3:] for line in text.splitlines() if line.startswith("## ")]
    assert headings == [
        "When to use serve: query",
        "The cube pattern",
        "Stores",
        "Views",
        "Filters",
        "Row access",
        "Raw-row views",
        "What validate checks",
    ]


def test_query_datasets_page_states_the_operator_facts():
    text = " ".join((DOCS / "query-datasets.md").read_text().split())
    for fact in (
        "readonly_user",
        "Atomic",
        "EXCHANGE TABLES",
        "MergeTree",
        "load balancer",
        "readonly=2",
        "`URL`, `REMOTE`, `FILE`",
        "Date32",
        "1900",
        "63 bytes",
        "numeric",
        "dashsmith:store/<name>",
        "idle_in_transaction_session_timeout=0",
        "60 s",
        "_imported",
        "IN :",
        ":period_from",
        "max_per_minute",
        "dashsmith.stores",
    ):
        assert fact in text, fact


def test_spaces_page_draws_the_row_access_trust_boundary():
    text = " ".join((DOCS / "spaces.md").read_text().split())
    for fact in ("row_filters", "__staging", "merge()", 'U&"', "query_table", "403", "Views do not"):
        assert fact in text, fact


def test_other_pages_cover_their_part():
    runtime = (DOCS / "runtime.md").read_text()
    assert "dash.view" in runtime and "filter bar" in runtime.lower()
    sources = (DOCS / "sources.md").read_text()
    assert "run_view" in sources and "dashsmith.stores" in sources
    assert "views or filters" in (DOCS / "export.md").read_text()
    assert "serve: browser" in (DOCS / "alerts.md").read_text()
    assert "docs/query-datasets.md" in (ROOT / "README.md").read_text()


def test_scaffold_asks_for_a_plain_language_alert_docstring():
    guide = " ".join((SCAFFOLD / "CLAUDE.md.tmpl").read_text().split())
    skill = " ".join((SKILLS / "dashboards-alerts" / "SKILL.md").read_text().split())
    alerts = " ".join((DOCS / "alerts.md").read_text().split())
    assert "plain-language module docstring" in guide
    assert "Always start the file with a plain-language module docstring" in skill
    for text in (guide, skill, alerts):
        assert "who it is for" in text
    assert "description:" in skill and "description:" in alerts


def test_agent_guide_covers_large_data():
    guide = (SCAFFOLD / "CLAUDE.md.tmpl").read_text()
    assert "## Filters and large data: in the browser or on the server" in guide
    assert ".claude/skills/dashboards-filters/SKILL.md" in guide
    assert "dashboards-filters" in (SKILLS / "dashboards-access" / "SKILL.md").read_text()


def test_scaffold_init_writes_the_new_skill(tmp_path):
    assert cmd_init(argparse.Namespace(directory=str(tmp_path / "p"))) == 0
    written = tmp_path / "p" / ".claude" / "skills" / "dashboards-filters" / "SKILL.md"
    assert written.read_text() == (SKILLS / "dashboards-filters" / "SKILL.md").read_text()
    assert "## Filters and large data" in (tmp_path / "p" / "CLAUDE.md").read_text()


def test_guide_says_filters_alone_stay_in_the_browser():
    guide = (SCAFFOLD / "CLAUDE.md.tmpl").read_text()
    skill = (SKILLS / "dashboards-filters" / "SKILL.md").read_text()
    doc = (DOCS / "query-datasets.md").read_text()
    assert "Filters do not need the server." in guide
    assert "Filters alone never call for `serve: query`." in skill
    assert "Filters on their own do not call for `serve: query`." in doc
    for text in (guide, skill, doc):
        assert "30,000 rows" in text and "100,000" in text


def test_alerts_page_documents_the_health_check():
    text = (DOCS / "alerts.md").read_text()
    section = text.split("## Health check", 1)[1].split("\n## ", 1)[0]
    for fact in ("/health/alerts", "late_after", "200", "503", "curl --fail", "HttpOperator"):
        assert fact in section, fact
    for status in ("ok", "unscheduled", "late", "never", "delivery_failing", "error"):
        assert f"| `{status}` |" in section, status


def _yaml_blocks(text: str) -> list[dict]:
    return [yaml.safe_load(block) for block in re.findall(r"```yaml\n(.*?)```", text, re.S)]


def test_alerts_doc_yaml_example_with_fire_after_and_resolve_after_loads(tmp_path):
    from tests.conftest import load_root, write_alert, write_dashboard

    for path in (DOCS / "alerts.md", SKILLS / "dashboards-alerts" / "SKILL.md"):
        [entry] = [
            b["alerts"]["over_budget"]
            for b in _yaml_blocks(path.read_text())
            if isinstance(b, dict) and "fire_after" in b.get("alerts", {}).get("over_budget", {})
        ]
        root = tmp_path / path.stem / "dashboards"
        folder = write_dashboard(root, "cloud-costs", queries={"budget": "SELECT 1"}, alerts={"over_budget": entry})
        write_alert(folder, "over_budget", 'INPUTS = ["budget"]\n\ndef check(budget, *, now, firing):\n    return []\n')
        alert = load_root(root)["cloud-costs"].alerts["over_budget"]
        assert (alert.fire_after, alert.resolve_after, alert.takes_firing) == (2, 2, True)


def test_alerts_docs_explain_fire_after_and_resolve_after():
    alerts = " ".join((DOCS / "alerts.md").read_text().split())
    skill = " ".join((SKILLS / "dashboards-alerts" / "SKILL.md").read_text().split())
    guide = " ".join((SCAFFOLD / "CLAUDE.md.tmpl").read_text().split())
    assert "## Fire after, resolve after" in (DOCS / "alerts.md").read_text()
    for text in (alerts, skill):
        for fact in ("fire_after", "resolve_after", "firing", "pending", "recovering", "Refresh now", "30m"):
            assert fact in text, fact
    assert "fire_after" in guide and "resolve_after" in guide
