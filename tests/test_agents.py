import asyncio
from importlib.metadata import EntryPoint

import pytest

from dashsmith import agents
from dashsmith.agents import ENTRY_POINT_GROUP, available, build_agent
from dashsmith.agents.base import (
    Agent,
    AgentConfigError,
    Failed,
    Finished,
    TextDelta,
    Tool,
    ToolFinished,
    ToolResult,
    ToolStarted,
    Turn,
)
from dashsmith.config import Settings, load_settings
from dashsmith.docs import DocStore
from dashsmith.validate import validate
from tests.conftest import write_dashboard
from tests.fake_agent import FakeAgent


@pytest.fixture
def docs(tmp_path):
    store = DocStore(tmp_path / "docs.sqlite")
    yield store
    store.close()


def collect(agent, turn):
    async def run():
        return [event async for event in agent.run(turn)]

    return asyncio.run(run())


def test_no_agent_config_builds_nothing(tmp_path, docs):
    assert build_agent(None, root=tmp_path, docs=docs) is None


def test_unknown_type_is_an_error(tmp_path, docs):
    with pytest.raises(AgentConfigError, match="unknown agent type 'nope'"):
        build_agent({"type": "nope"}, root=tmp_path, docs=docs)


def test_config_without_a_type_is_an_error(tmp_path, docs):
    with pytest.raises(AgentConfigError, match="needs a 'type'"):
        build_agent({"model": "m"}, root=tmp_path, docs=docs)


def fake_entry_points(monkeypatch, cls):
    ep = EntryPoint(name="fake", value="tests.fake_agent:FakeAgent", group=ENTRY_POINT_GROUP)
    monkeypatch.setattr(agents, "entry_points", lambda group: [ep] if group == ENTRY_POINT_GROUP else [])
    monkeypatch.setattr(EntryPoint, "load", lambda self: cls)


def test_plugin_entry_point_is_loaded(monkeypatch):
    fake_entry_points(monkeypatch, FakeAgent)
    assert available()["fake"] is FakeAgent


def test_entry_point_that_is_not_an_agent_is_an_error(monkeypatch):
    fake_entry_points(monkeypatch, dict)
    with pytest.raises(AgentConfigError, match="not a dashsmith Agent subclass"):
        available()


def test_builtin_types_load_lazily(monkeypatch):
    monkeypatch.setitem(agents._BUILTIN, "fake", "tests.fake_agent:FakeAgent")
    monkeypatch.setattr(agents, "entry_points", lambda group: [])
    assert available()["fake"] is FakeAgent


def test_plugin_replaces_a_builtin_of_the_same_type(monkeypatch):
    class Replacement(FakeAgent):
        type = "fake"

    monkeypatch.setitem(agents._BUILTIN, "fake", "tests.fake_agent:FakeAgent")
    fake_entry_points(monkeypatch, Replacement)
    assert available()["fake"] is Replacement


@pytest.mark.parametrize("kind", [["a"], {"a": "b"}, 3])
def test_non_string_type_is_an_error(tmp_path, docs, kind):
    with pytest.raises(AgentConfigError, match="agent: type must be a string"):
        build_agent({"type": kind}, root=tmp_path, docs=docs)


def test_validate_reports_non_string_type(tmp_path, capsys):
    write_dashboard(tmp_path / "dashboards", "d", queries={"rows": "SELECT 1"}, title="D")
    settings = Settings(
        root=tmp_path,
        dashboards_dir=tmp_path / "dashboards",
        cache_dir=tmp_path / "c",
        default_source="w",
        sources={"w": {"type": "fake"}},
        agent={"type": ["a"]},
    )
    assert validate(settings, []) == 1
    assert "agent: type must be a string" in capsys.readouterr().err


def test_fake_agent_names_an_unknown_tool():
    with pytest.raises(KeyError, match="no_such_tool"):
        collect(FakeAgent([("call", "no_such_tool", {})]), Turn(system="", prompt=""))


def test_build_agent_passes_options_without_the_type(monkeypatch, tmp_path, docs):
    seen = {}

    class Recorder(FakeAgent):
        type = "recorder"

        @classmethod
        def from_config(cls, options, *, root, docs):
            seen.update(options=options, root=root, docs=docs)
            return cls([])

    fake_entry_points(monkeypatch, Recorder)
    agent = build_agent({"type": "recorder", "model": "m"}, root=tmp_path, docs=docs)
    assert isinstance(agent, Recorder)
    assert seen == {"options": {"model": "m"}, "root": tmp_path, "docs": docs}


def test_missing_extra_names_the_install_command(monkeypatch, tmp_path, docs):
    class NeedsExtra(FakeAgent):
        type = "needs_extra"

        @classmethod
        def missing_extra(cls):
            return "agent"

    fake_entry_points(monkeypatch, NeedsExtra)
    with pytest.raises(AgentConfigError, match=r"pip install 'dashsmith\[agent\]'"):
        build_agent({"type": "needs_extra"}, root=tmp_path, docs=docs)


def test_settings_read_agent_block(tmp_path, monkeypatch):
    monkeypatch.setenv("KEY", "k")
    (tmp_path / "dashsmith.yml").write_text("agent:\n  type: claude\n  model: m\n  api_key: ${KEY}\n")
    assert load_settings(tmp_path / "dashsmith.yml").agent == {"type": "claude", "model": "m", "api_key": "k"}


def test_settings_without_agent_block(tmp_path):
    (tmp_path / "dashsmith.yml").write_text("title: T\n")
    assert load_settings(tmp_path / "dashsmith.yml").agent is None


def test_validate_reports_bad_agent_type(tmp_path, capsys):
    write_dashboard(tmp_path / "dashboards", "d", queries={"rows": "SELECT 1"}, title="D")
    settings = Settings(
        root=tmp_path,
        dashboards_dir=tmp_path / "dashboards",
        cache_dir=tmp_path / "c",
        default_source="w",
        sources={"w": {"type": "fake"}},
        agent={"type": "nope"},
    )
    assert validate(settings, []) == 1
    assert "agent: unknown agent type 'nope'" in capsys.readouterr().err


def test_validate_reports_missing_extra(tmp_path, capsys, monkeypatch):
    class NeedsExtra(FakeAgent):
        type = "needs_extra"

        @classmethod
        def missing_extra(cls):
            return "agent"

    fake_entry_points(monkeypatch, NeedsExtra)
    write_dashboard(tmp_path / "dashboards", "d", queries={"rows": "SELECT 1"}, title="D")
    settings = Settings(
        root=tmp_path,
        dashboards_dir=tmp_path / "dashboards",
        cache_dir=tmp_path / "c",
        default_source="w",
        sources={"w": {"type": "fake"}},
        agent={"type": "needs_extra"},
    )
    assert validate(settings, []) == 1
    assert "agent needs the agent extra" in capsys.readouterr().err


def test_fake_agent_yields_events_runs_tools_and_records_turns():
    async def handler(args):
        return ToolResult(f"got {args['x']}")

    tool = Tool("echo", "Echo", {"type": "object"}, handler)
    agent = FakeAgent([TextDelta("hi"), ("call", "echo", {"x": 1}), Finished("done", {"n": 1})])
    turn = Turn(system="s", prompt="p", tools=(tool,))
    events = collect(agent, turn)
    assert events == [
        TextDelta("hi"),
        ToolStarted("echo", {"x": 1}),
        ToolFinished("echo", False),
        Finished("done", {"n": 1}),
    ]
    assert agent.turns == [turn]
    assert agent.results == [ToolResult("got 1")]


def test_fake_agent_reports_a_failed_tool_and_can_fail():
    async def handler(args):
        return ToolResult("bad", is_error=True)

    tool = Tool("t", "T", {"type": "object"}, handler)
    events = collect(FakeAgent([("call", "t", {}), Failed("boom")]), Turn(system="", prompt="", tools=(tool,)))
    assert events == [ToolStarted("t", {}), ToolFinished("t", True), Failed("boom")]


def test_agent_is_abstract():
    with pytest.raises(TypeError):
        Agent()
