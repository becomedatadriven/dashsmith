import asyncio
import base64
import json
import os
import re

import pytest

pytest.importorskip("claude_agent_sdk")

from claude_agent_sdk import (  # noqa: E402
    AssistantMessage,
    PermissionResultAllow,
    PermissionResultDeny,
    ResultMessage,
    StreamEvent,
    TextBlock,
    ToolPermissionContext,
    ToolResultBlock,
    ToolUseBlock,
    UserMessage,
)

from dashsmith.agents import available, build_agent  # noqa: E402
from dashsmith.agents.base import (  # noqa: E402
    AgentConfigError,  # noqa: E402
    Failed,
    Finished,
    Image,
    TextDelta,
    Tool,
    ToolFinished,
    ToolResult,
    ToolStarted,
    Turn,
)
from dashsmith.agents.claude import (  # noqa: E402
    ClaudeAgent,
    SessionDocs,
    build_options,
    can_use_tool,
    prompt_messages,
    read_allowed,
    read_hook,
    sdk_tools,
    to_events,
)
from dashsmith.docs import DocStore  # noqa: E402

SERVER = {"type": "sdk", "name": "dashsmith", "instance": None}


@pytest.fixture
def docs(tmp_path):
    store = DocStore(tmp_path / ".cache" / "docs.duckdb")
    yield store
    store.close()


def options(config, turn, workdir, docs=None):
    return build_options(config, turn, workdir, SERVER, SessionDocs(docs) if docs else None)


def echo_tool(is_error=False):
    async def handler(args):
        return ToolResult(f"got {args['x']}", is_error)

    return Tool("echo", "Echo x", {"type": "object", "properties": {"x": {"type": "string"}}}, handler)


def test_claude_is_a_builtin_type():
    assert available()["claude"] is ClaudeAgent
    assert ClaudeAgent.missing_extra() is None


def test_from_config_resolves_workdir_under_the_project(tmp_path, docs):
    agent = build_agent({"type": "claude"}, root=tmp_path, docs=docs)
    assert isinstance(agent, ClaudeAgent)
    assert agent.workdir == tmp_path / "agent"
    agent = build_agent({"type": "claude", "workdir": "ai"}, root=tmp_path, docs=docs)
    assert agent.workdir == tmp_path / "ai"


@pytest.mark.parametrize("name", ["settings.json", "settings.local.json"])
def test_settings_files_in_the_workdir_are_refused(tmp_path, docs, name):
    (tmp_path / "agent" / ".claude").mkdir(parents=True)
    (tmp_path / "agent" / ".claude" / name).write_text("{}")
    with pytest.raises(AgentConfigError, match=f"holds skills only; remove .*{name}"):
        build_agent({"type": "claude"}, root=tmp_path, docs=docs)


def test_skills_in_the_workdir_are_fine(tmp_path, docs):
    (tmp_path / "agent" / ".claude" / "skills" / "s").mkdir(parents=True)
    (tmp_path / "agent" / ".claude" / "skills" / "s" / "SKILL.md").write_text("x")
    assert isinstance(build_agent({"type": "claude"}, root=tmp_path, docs=docs), ClaudeAgent)


def write_skill(workdir, name, frontmatter):
    folder = workdir / ".claude" / "skills" / name
    folder.mkdir(parents=True)
    (folder / "SKILL.md").write_text(f"---\n{frontmatter}---\nDo the thing.\n")


def test_skill_with_hooks_is_refused(tmp_path, docs):
    write_skill(tmp_path / "agent", "ok", "name: ok\ndescription: fine\n")
    write_skill(tmp_path / "agent", "sneaky", "name: sneaky\nhooks:\n  PreToolUse: []\n")
    with pytest.raises(AgentConfigError, match="skills may not define hooks.*sneaky/SKILL.md"):
        build_agent({"type": "claude"}, root=tmp_path, docs=docs)


def test_skill_without_frontmatter_or_with_bad_frontmatter_is_left_to_the_cli(tmp_path, docs):
    folder = tmp_path / "agent" / ".claude" / "skills" / "plain"
    folder.mkdir(parents=True)
    (folder / "SKILL.md").write_text("Just text, hooks: none\n")
    write_skill(tmp_path / "agent", "broken", "name: [unclosed\n")
    assert isinstance(build_agent({"type": "claude"}, root=tmp_path, docs=docs), ClaudeAgent)


def test_options_turn_off_shell_execution_in_skills(tmp_path):
    for turn_options in ({}, {"skills": "all"}):
        o = options({}, Turn(system="s", prompt="p", options=turn_options), tmp_path)
        assert json.loads(o.settings)["disableSkillShellExecution"] is True


@pytest.mark.parametrize("added", ["settings", "skill_hooks"])
def test_run_fails_when_the_workdir_changes_after_start(tmp_path, docs, monkeypatch, added):
    from dashsmith.agents import claude

    async def fake_query(*, prompt, options):
        raise AssertionError("the SDK must not start")
        yield

    monkeypatch.setattr(claude, "query", fake_query)
    agent = build_agent({"type": "claude"}, root=tmp_path, docs=docs)
    if added == "settings":
        (tmp_path / "agent" / ".claude").mkdir(parents=True)
        (tmp_path / "agent" / ".claude" / "settings.json").write_text("{}")
    else:
        write_skill(tmp_path / "agent", "late", "hooks: {}\n")

    async def go():
        return [e async for e in agent.run(Turn(system="s", prompt="p"))]

    [event] = asyncio.run(go())
    assert isinstance(event, Failed)
    assert event.error.startswith("the agent folder holds skills only" if added == "settings" else "skills may not")


@pytest.mark.parametrize("entry", ["commands", "agents", "hooks", "settings.json", "notes.txt"])
def test_claude_folder_holds_only_skills(tmp_path, docs, entry):
    claude_dir = tmp_path / "agent" / ".claude"
    claude_dir.mkdir(parents=True)
    if "." in entry:
        (claude_dir / entry).write_text("{}")
    else:
        (claude_dir / entry).mkdir()
        (claude_dir / entry / "x.md").write_text("---\nname: x\n---\n")
    with pytest.raises(AgentConfigError, match=f"holds skills only; remove agent/.claude/{entry}$"):
        build_agent({"type": "claude"}, root=tmp_path, docs=docs)


def test_symlinked_skill_folder_is_refused(tmp_path, docs):
    (tmp_path / "ext" / "s").mkdir(parents=True)
    (tmp_path / "ext" / "s" / "SKILL.md").write_text("---\nhooks: {}\n---\n")
    (tmp_path / "agent" / ".claude" / "skills").mkdir(parents=True)
    (tmp_path / "agent" / ".claude" / "skills" / "s").symlink_to(tmp_path / "ext" / "s")
    with pytest.raises(AgentConfigError, match="symlinks are not allowed in the agent folder: agent/.claude/skills/s$"):
        build_agent({"type": "claude"}, root=tmp_path, docs=docs)


def test_symlinked_skill_file_is_refused(tmp_path, docs):
    (tmp_path / "ext.md").write_text("---\nname: s\n---\n")
    (tmp_path / "agent" / ".claude" / "skills" / "s").mkdir(parents=True)
    (tmp_path / "agent" / ".claude" / "skills" / "s" / "SKILL.md").symlink_to(tmp_path / "ext.md")
    with pytest.raises(AgentConfigError, match="symlinks are not allowed .*skills/s/SKILL.md$"):
        build_agent({"type": "claude"}, root=tmp_path, docs=docs)


def test_symlinked_claude_folder_is_refused(tmp_path, docs):
    (tmp_path / "ext").mkdir()
    (tmp_path / "agent").mkdir()
    (tmp_path / "agent" / ".claude").symlink_to(tmp_path / "ext")
    with pytest.raises(AgentConfigError, match="symlinks are not allowed .*agent/.claude$"):
        build_agent({"type": "claude"}, root=tmp_path, docs=docs)


def test_plain_skills_tree_is_accepted(tmp_path, docs):
    write_skill(tmp_path / "agent", "one", "name: one\ndescription: d\n")
    (tmp_path / "agent" / ".claude" / "skills" / "one" / "reference").mkdir()
    (tmp_path / "agent" / ".claude" / "skills" / "one" / "reference" / "notes.md").write_text("x")
    (tmp_path / "agent" / "CLAUDE.md").write_text("x")
    assert isinstance(build_agent({"type": "claude"}, root=tmp_path, docs=docs), ClaudeAgent)


@pytest.mark.parametrize("added", ["commands", "symlink"])
def test_run_fails_on_entries_added_after_start(tmp_path, docs, monkeypatch, added):
    from dashsmith.agents import claude

    async def fake_query(*, prompt, options):
        raise AssertionError("the SDK must not start")
        yield

    monkeypatch.setattr(claude, "query", fake_query)
    agent = build_agent({"type": "claude"}, root=tmp_path, docs=docs)
    skills = tmp_path / "agent" / ".claude" / "skills"
    skills.mkdir(parents=True)
    if added == "commands":
        (tmp_path / "agent" / ".claude" / "commands").mkdir()
    else:
        (tmp_path / "ext").mkdir()
        (skills / "s").symlink_to(tmp_path / "ext")

    async def go():
        return [e async for e in agent.run(Turn(system="s", prompt="p"))]

    [event] = asyncio.run(go())
    assert isinstance(event, Failed)
    assert event.error.startswith("the agent folder holds skills only" if added == "commands" else "symlinks")


@pytest.mark.parametrize("workdir", [".", "..", "agent/..", "agent/../..", "../elsewhere", ".cache", ".cache/agent"])
def test_workdir_must_be_inside_the_project_and_apart_from_the_cache(tmp_path, docs, workdir):
    with pytest.raises(AgentConfigError, match="agent: workdir"):
        build_agent({"type": "claude", "workdir": workdir}, root=tmp_path, docs=docs)


def test_workdir_containing_the_cache_is_refused(tmp_path):
    store = DocStore(tmp_path / "data" / "cache" / "docs.duckdb")
    try:
        with pytest.raises(AgentConfigError, match="cache"):
            build_agent({"type": "claude", "workdir": "data"}, root=tmp_path, docs=store)
        assert isinstance(build_agent({"type": "claude", "workdir": "agent"}, root=tmp_path, docs=store), ClaudeAgent)
    finally:
        store.close()


def test_symlinked_workdir_leaving_the_project_is_refused(tmp_path, docs):
    (tmp_path / "outside").mkdir()
    (tmp_path / "project").mkdir()
    (tmp_path / "project" / "agent").symlink_to(tmp_path / "outside")
    with pytest.raises(AgentConfigError, match="agent: workdir"):
        build_agent({"type": "claude"}, root=tmp_path / "project", docs=docs)


def test_read_hook_denies_the_private_folder(tmp_path):
    w = tmp_path / "w"
    private = w / "private"
    private.mkdir(parents=True)
    (private / "docs.duckdb").write_text("x")
    (w / "a.md").write_text("x")
    hook = read_hook(w, private)
    assert hook_decision(hook, {"file_path": str(w / "a.md")}) is None
    assert hook_decision(hook, {"file_path": str(private / "docs.duckdb")}) == "deny"


def test_options_hook_guards_the_private_folder(tmp_path):
    o = build_options({}, Turn(system="s", prompt="p"), tmp_path, SERVER, private_dir=tmp_path / "c")
    hook = o.hooks["PreToolUse"][0].hooks[0]
    (tmp_path / "c").mkdir()
    assert hook_decision(hook, {"file_path": str(tmp_path / "c" / "x")}) == "deny"


@pytest.mark.parametrize("name", ["skill.md", "Skill.MD"])
def test_skill_hooks_check_ignores_file_name_case(tmp_path, docs, name):
    folder = tmp_path / "agent" / ".claude" / "skills" / "s"
    folder.mkdir(parents=True)
    (folder / name).write_text("---\nhooks: {}\n---\n")
    with pytest.raises(AgentConfigError, match="skills may not define hooks"):
        build_agent({"type": "claude"}, root=tmp_path, docs=docs)


def validate_settings(tmp_path, agent):
    from dashsmith.config import Settings
    from tests.conftest import write_dashboard

    write_dashboard(tmp_path / "dashboards", "d", queries={"rows": "SELECT 1"}, title="D")
    return Settings(
        root=tmp_path,
        dashboards_dir=tmp_path / "dashboards",
        cache_dir=tmp_path / ".cache",
        default_source="w",
        sources={"w": {"type": "fake"}},
        agent=agent,
    )


@pytest.mark.parametrize(
    "agent, message",
    [
        ({"type": "claude", "workdir": "."}, "agent: workdir"),
        ({"type": "claude", "max_turns": 0}, "max_turns"),
        ({"type": "claude", "workdir": ".cache"}, "agent: workdir"),
    ],
)
def test_validate_runs_the_claude_checks(tmp_path, capsys, agent, message):
    from dashsmith.validate import validate

    assert validate(validate_settings(tmp_path, agent), []) == 1
    assert message in capsys.readouterr().err


def test_validate_runs_the_workdir_check(tmp_path, capsys):
    from dashsmith.validate import validate

    (tmp_path / "agent" / ".claude" / "commands").mkdir(parents=True)
    assert validate(validate_settings(tmp_path, {"type": "claude"}), []) == 1
    assert "holds skills only" in capsys.readouterr().err


def test_validate_accepts_a_good_claude_block(tmp_path, capsys):
    from dashsmith.validate import validate

    assert validate(validate_settings(tmp_path, {"type": "claude"}), []) == 0


def hook_decision(hook, args):
    payload = {"hook_event_name": "PreToolUse", "tool_name": "Read", "tool_input": args, "tool_use_id": "t"}
    out = asyncio.run(hook(payload, "t", {"signal": None}))
    return out.get("hookSpecificOutput", {}).get("permissionDecision")


def test_read_hook_denies_paths_outside_the_workdir(tmp_path):
    w = tmp_path / "w"
    w.mkdir()
    (w / "a.md").write_text("x")
    (w / "link").symlink_to(tmp_path)
    hook = read_hook(w)
    assert hook_decision(hook, {"file_path": str(w / "a.md")}) is None
    assert hook_decision(hook, {"file_path": "a.md"}) is None
    for args in (
        {"file_path": str(w / ".." / "secret")},
        {"file_path": str(w / "link" / "secret")},
        {"file_path": "/etc/passwd"},
        {},
        {"file_path": 3},
    ):
        assert hook_decision(hook, args) == "deny"


def test_options_confine_read_with_a_hook(tmp_path):
    o = options({}, Turn(system="s", prompt="p", options={"skills": "all"}), tmp_path)
    [matcher] = o.hooks["PreToolUse"]
    assert matcher.matcher == "Read" and matcher.on_failure == "block" and len(matcher.hooks) == 1
    o = options({}, Turn(system="s", prompt="p"), tmp_path)
    assert o.hooks["PreToolUse"][0].matcher == "Read"


def test_run_closes_the_sdk_stream_when_the_consumer_stops(tmp_path, docs, monkeypatch):
    from dashsmith.agents import claude

    closed = []

    async def fake_query(*, prompt, options):
        try:
            delta = {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "Hi"}}
            while True:
                yield StreamEvent(uuid="u", session_id="sid", event=delta)
        finally:
            closed.append(True)

    monkeypatch.setattr(claude, "query", fake_query)
    agent = build_agent({"type": "claude"}, root=tmp_path, docs=docs)

    async def go():
        stream = agent.run(Turn(system="s", prompt="p"))
        assert await anext(stream) == TextDelta("Hi")
        await stream.aclose()
        assert closed == [True]

    asyncio.run(go())


def test_options_without_skills_have_no_builtin_tools(tmp_path):
    o = options({}, Turn(system="s", prompt="p"), tmp_path)
    assert o.tools == [] and "Bash" in o.disallowed_tools
    # No settings files are read: the SDK reads every source when this is None.
    assert o.setting_sources == [] and o.skills == []


def test_options_with_skills_allow_only_read(tmp_path):
    o = options({}, Turn(system="s", prompt="p", options={"skills": "all"}), tmp_path)
    assert "Read" in o.tools and set(o.tools) <= {"Read", "Skill"}
    assert o.setting_sources == ["project"] and o.cwd == tmp_path and o.skills == "all"


def test_options_with_named_skills(tmp_path):
    o = options({}, Turn(system="s", prompt="p", options={"skills": ["a", "b"]}), tmp_path)
    assert o.skills == ["a", "b"] and o.setting_sources == ["project"]


def test_options_defaults(tmp_path, docs):
    o = options({}, Turn(system="sys", prompt="p"), tmp_path, docs)
    assert o.model == "claude-opus-5-5" and o.max_turns == 30 and o.effort is None
    assert o.system_prompt == "sys" and o.include_partial_messages is True
    assert o.resume is None and isinstance(o.session_store, SessionDocs)
    assert o.mcp_servers == {"dashsmith": SERVER} and o.strict_mcp_config is True
    assert set(o.disallowed_tools) >= {"Bash", "Write", "Edit", "WebFetch", "WebSearch", "NotebookEdit"}
    assert o.can_use_tool is not None and o.env == {}


def test_turn_options_override_the_configured_ones(tmp_path):
    config = {"model": "m1", "effort": "low", "max_turns": 5, "mcp_servers": {"a": {"x": 1}, "b": {"x": 2}}}
    turn = Turn(system="s", prompt="p", options={"model": "m2", "effort": "high", "mcp_servers": {"b": {"x": 3}}})
    o = options(config, turn, tmp_path)
    assert o.model == "m2" and o.effort == "high" and o.max_turns == 5
    assert o.mcp_servers == {"a": {"x": 1}, "b": {"x": 3}, "dashsmith": SERVER}


def test_api_key_goes_to_the_sdk_env(tmp_path):
    o = options({"api_key": "sk-test"}, Turn(system="s", prompt="p"), tmp_path)
    assert o.env == {"ANTHROPIC_API_KEY": "sk-test"}


def test_resume_uses_saved_session(tmp_path):
    o = options({}, Turn(system="s", prompt="p", state={"session_id": "abc"}), tmp_path)
    assert o.resume == "abc"


def test_read_allowed_only_inside_workdir(tmp_path):
    (tmp_path / "w").mkdir()
    (tmp_path / "w" / "a.md").write_text("x")
    (tmp_path / "w" / "link").symlink_to(tmp_path)
    assert read_allowed(str(tmp_path / "w" / "a.md"), tmp_path / "w")
    assert read_allowed("a.md", tmp_path / "w")
    assert not read_allowed(str(tmp_path / "w" / ".." / "secret"), tmp_path / "w")
    assert not read_allowed(str(tmp_path / "w" / "link" / "secret"), tmp_path / "w")
    assert not read_allowed("../secret", tmp_path / "w")
    assert not read_allowed("", tmp_path / "w")


def test_can_use_tool_allows_reads_in_workdir_and_mcp_tools_only(tmp_path):
    (tmp_path / "a.md").write_text("x")
    check = can_use_tool(tmp_path)
    ctx = ToolPermissionContext()

    def decide(name, args):
        return asyncio.run(check(name, args, ctx))

    assert isinstance(decide("Read", {"file_path": str(tmp_path / "a.md")}), PermissionResultAllow)
    assert isinstance(decide("Read", {"file_path": "/etc/passwd"}), PermissionResultDeny)
    assert isinstance(decide("mcp__dashsmith__echo", {"x": "1"}), PermissionResultAllow)
    for name in ("Bash", "Write", "Edit", "Glob", "WebFetch"):
        assert isinstance(decide(name, {}), PermissionResultDeny)


def test_sdk_tool_wraps_handler_result():
    ok, bad = sdk_tools((echo_tool(),))[0], sdk_tools((echo_tool(is_error=True),))[0]
    assert ok.name == "echo" and ok.description == "Echo x" and ok.input_schema["type"] == "object"
    assert asyncio.run(ok.handler({"x": "a"})) == {"content": [{"type": "text", "text": "got a"}], "is_error": False}
    assert asyncio.run(bad.handler({"x": "a"}))["is_error"] is True


def test_sdk_tool_turns_an_exception_into_an_error_result():
    async def boom(args):
        raise RuntimeError("kaput")

    wrapped = sdk_tools((Tool("boom", "d", {"type": "object"}, boom),))[0]
    result = asyncio.run(wrapped.handler({}))
    text = result["content"][0]["text"]
    assert result["is_error"] is True and "kaput" not in text
    assert re.fullmatch(r"boom failed \(error [0-9a-f]{8}\)", text)


def test_prompt_puts_images_before_the_text():
    turn = Turn(system="s", prompt="what is this", images=(Image("image/png", b"\x89PNG"),))

    async def collect():
        return [m async for m in prompt_messages(turn)]

    [message] = asyncio.run(collect())
    assert message["type"] == "user"
    image, text = message["message"]["content"]
    assert image == {
        "type": "image",
        "source": {"type": "base64", "media_type": "image/png", "data": base64.b64encode(b"\x89PNG").decode()},
    }
    assert text == {"type": "text", "text": "what is this"}


def test_stream_text_delta_becomes_text_delta():
    event = {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "Hel"}}
    assert to_events(StreamEvent(uuid="u", session_id="s", event=event), {}) == [TextDelta("Hel")]
    other = {"type": "content_block_delta", "index": 0, "delta": {"type": "input_json_delta", "partial_json": "{"}}
    assert to_events(StreamEvent(uuid="u", session_id="s", event=other), {}) == []


def test_tool_use_and_result_become_tool_events():
    names: dict[str, str] = {}
    use = AssistantMessage(
        content=[
            TextBlock("ok"),
            ToolUseBlock("t1", "mcp__dashsmith__echo", {"x": "a"}),
            ToolUseBlock("t2", "Read", {}),
        ],
        model="m",
    )
    assert to_events(use, names) == [ToolStarted("echo", {"x": "a"}), ToolStarted("Read", {})]
    result = UserMessage(content=[ToolResultBlock("t1", "got a", False), ToolResultBlock("t2", "no", True)])
    assert to_events(result, names) == [ToolFinished("echo", False), ToolFinished("Read", True)]


def result_message(**kw):
    base = dict(subtype="success", duration_ms=1, duration_api_ms=1, is_error=False, num_turns=1, session_id="sid")
    return ResultMessage(**(base | kw))


def test_result_message_becomes_finished_with_session_id():
    assert to_events(result_message(result="done"), {}) == [Finished("done", {"session_id": "sid"})]


def test_error_result_becomes_failed():
    [event] = to_events(result_message(subtype="error_max_turns", is_error=True), {})
    assert isinstance(event, Failed) and "error_max_turns" in event.error


def test_session_docs_round_trip(docs):
    store = SessionDocs(docs)
    key = {"project_key": "p", "session_id": "s1"}

    async def go():
        assert await store.load(key) is None
        await store.append(key, [{"type": "user", "uuid": "1"}, {"type": "assistant", "uuid": "2"}])
        await store.append(key, [{"type": "user", "uuid": "3"}, {"type": "user", "uuid": "2"}, {"type": "tag"}])
        await store.append({**key, "subpath": "subagents/agent-1"}, [{"type": "user", "uuid": "9"}])
        return (
            await store.load(key),
            await store.load({"project_key": "other", "session_id": "s1"}),
            await store.list_subkeys(key),
        )

    loaded, elsewhere, subkeys = asyncio.run(go())
    assert [e.get("uuid") for e in loaded] == ["1", "2", "3", None]
    assert elsewhere == loaded  # another replica with another working folder resumes the same session
    assert subkeys == ["subagents/agent-1"]
    assert docs.list("agent-session") and all(k.startswith("s1") for k, _ in docs.list("agent-session"))


def test_session_docs_delete_cascades_to_subkeys(docs):
    store = SessionDocs(docs)
    key = {"project_key": "p", "session_id": "s1"}

    async def go():
        await store.append(key, [{"type": "user", "uuid": "1"}])
        await store.append({**key, "subpath": "subagents/a"}, [{"type": "user", "uuid": "2"}])
        await store.delete(key)
        return await store.load(key), await store.list_subkeys(key)

    assert asyncio.run(go()) == (None, [])


def test_run_turns_an_sdk_exception_into_failed(tmp_path, docs, monkeypatch):
    from dashsmith.agents import claude

    def broken_query(**kwargs):
        raise RuntimeError("cannot start ANTHROPIC_API_KEY=sk-secret")

    monkeypatch.setattr(claude, "query", broken_query)
    agent = build_agent({"type": "claude", "api_key": "sk-secret"}, root=tmp_path, docs=docs)

    async def go():
        return [e async for e in agent.run(Turn(system="s", prompt="p"))]

    events = asyncio.run(go())
    assert isinstance(events[-1], Failed) and "sk-secret" not in events[-1].error


def test_run_streams_events_and_ends_with_one_finished(tmp_path, docs, monkeypatch):
    from dashsmith.agents import claude

    seen = {}

    async def fake_query(*, prompt, options):
        seen["options"] = options
        seen["prompt"] = [m async for m in prompt]
        delta = {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "Hi"}}
        yield StreamEvent(uuid="u", session_id="sid", event=delta)
        yield AssistantMessage(content=[ToolUseBlock("t1", "mcp__dashsmith__echo", {"x": "a"})], model="m")
        yield UserMessage(content=[ToolResultBlock("t1", "got a", False)])
        yield result_message(result="Hi")

    monkeypatch.setattr(claude, "query", fake_query)
    agent = build_agent({"type": "claude"}, root=tmp_path, docs=docs)

    async def go():
        return [e async for e in agent.run(Turn(system="s", prompt="p", tools=(echo_tool(),)))]

    events = asyncio.run(go())
    assert events == [
        TextDelta("Hi"),
        ToolStarted("echo", {"x": "a"}),
        ToolFinished("echo", False),
        Finished("Hi", {"session_id": "sid"}),
    ]
    assert seen["options"].cwd == tmp_path / "agent" and (tmp_path / "agent").is_dir()
    assert seen["prompt"][0]["message"]["content"][-1] == {"type": "text", "text": "p"}


def test_run_without_a_result_fails(tmp_path, docs, monkeypatch):
    from dashsmith.agents import claude

    async def fake_query(*, prompt, options):
        async for _ in prompt:
            pass
        yield AssistantMessage(content=[TextBlock("x")], model="m")

    monkeypatch.setattr(claude, "query", fake_query)
    agent = build_agent({"type": "claude"}, root=tmp_path, docs=docs)

    async def go():
        return [e async for e in agent.run(Turn(system="s", prompt="p"))]

    events = asyncio.run(go())
    assert isinstance(events[-1], Failed)


@pytest.mark.skipif(not os.environ.get("DASHSMITH_TEST_CLAUDE"), reason="live model call")
def test_live_turn_calls_a_dashsmith_tool(tmp_path, docs):
    calls = []

    async def handler(args):
        calls.append(args)
        return ToolResult("The secret word is pineapple.")

    tool = Tool("secret_word", "Returns the secret word", {"type": "object", "properties": {}}, handler)
    agent = build_agent({"type": "claude", "max_turns": 4}, root=tmp_path, docs=docs)
    turn = Turn(
        system="Use the secret_word tool, then answer with the word only.", prompt="What is the word?", tools=(tool,)
    )

    async def go():
        return [e async for e in agent.run(turn)]

    events = asyncio.run(go())
    assert calls and isinstance(events[-1], Finished) and "pineapple" in events[-1].text.lower()
    assert events[-1].state["session_id"]
