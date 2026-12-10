import asyncio

import pytest

from dashsmith.agents.base import (
    Agent,
    Failed,
    Finished,
    TextDelta,
    Tool,
    ToolResult,
    Turn,
)
from dashsmith.agents.conversations import Conversation, Conversations, Message
from dashsmith.docs import DocStore
from tests.fake_agent import FakeAgent


@pytest.fixture
def convs(tmp_path):
    store = DocStore(tmp_path / "docs.duckdb")
    yield Conversations(store)
    store.close()


def new_conversation(id="c1"):
    return Conversation(id=id, owner="o", created_at="t0", updated_at="t0", messages=[])


def drain(convs, agent, conv, **kwargs):
    async def run():
        return [e async for e in convs.run_turn(agent, conv, system="s", prompt="hi", **kwargs)]

    return asyncio.run(run())


def test_save_get_list_delete_round_trip(convs):
    conv = new_conversation("a:1")
    conv.messages.append(Message("user", "hi", "t1", []))
    conv.state = {"k": 1}
    conv.meta = {"title": "T"}
    convs.save(conv)
    assert convs.get("a:1") == conv
    assert [key for key, _ in convs.list("a:")] == ["a:1"]
    assert convs.list("b:") == []
    convs.delete("a:1")
    assert convs.get("a:1") is None


def test_turn_saves_both_messages_and_state(convs):
    agent = FakeAgent([TextDelta("Hel"), TextDelta("lo"), Finished("Hello", {"session": "s1"})])
    conv = new_conversation()
    events = drain(convs, agent, conv)
    assert [type(e) for e in events] == [TextDelta, TextDelta, Finished]
    saved = convs.get(conv.id)
    assert [m.role for m in saved.messages] == ["user", "assistant"]
    assert saved.messages[0].text == "hi"
    assert saved.messages[1].text == "Hello" and saved.state == {"session": "s1"}


def test_next_turn_passes_state(convs):
    agent = FakeAgent([Finished("a", {"session": "s1"})])
    conv = new_conversation()
    drain(convs, agent, conv)
    drain(convs, agent, convs.get(conv.id))
    assert agent.turns[0].state is None
    assert agent.turns[1].state == {"session": "s1"}
    assert len(convs.get(conv.id).messages) == 4


def test_failed_turn_keeps_user_message_only(convs):
    agent = FakeAgent([TextDelta("partial"), Failed("boom")])
    conv = new_conversation()
    events = drain(convs, agent, conv)
    assert isinstance(events[-1], Failed)
    saved = convs.get(conv.id)
    assert [m.role for m in saved.messages] == ["user"]
    assert saved.state is None


def test_harness_exception_becomes_failed(convs):
    class Broken(Agent):
        type = "broken"

        @classmethod
        def from_config(cls, options, *, root, docs):
            return cls()

        async def run(self, turn):
            yield TextDelta("x")
            raise RuntimeError("kaput")

    conv = new_conversation()
    events = drain(convs, Broken(), conv)
    assert isinstance(events[-1], Failed) and "kaput" in events[-1].error
    assert [m.role for m in convs.get(conv.id).messages] == ["user"]


def test_tools_run_by_the_agent_are_recorded(convs):
    async def handler(args):
        return ToolResult("ok")

    async def bad(args):
        return ToolResult("no", is_error=True)

    tools = (Tool("echo", "d", {"type": "object"}, handler), Tool("bad", "d", {"type": "object"}, bad))
    agent = FakeAgent([("call", "echo", {"x": 1}), ("call", "bad", {}), Finished("ok", {})])
    conv = new_conversation()
    drain(convs, agent, conv, tools=tools)
    assistant = convs.get(conv.id).messages[1]
    assert assistant.tools == [
        {"name": "echo", "input": {"x": 1}, "is_error": False},
        {"name": "bad", "input": {}, "is_error": True},
    ]
    assert agent.turns[0].tools == tools


def test_images_and_options_reach_the_agent(convs):
    agent = FakeAgent([Finished("ok", {})])
    drain(convs, agent, new_conversation(), options={"model": "m"})
    assert agent.turns[0].system == "s" and agent.turns[0].prompt == "hi"
    assert agent.turns[0].options == {"model": "m"}


class Gated(Agent):
    type = "gated"

    def __init__(self):
        self.release = asyncio.Event()

    @classmethod
    def from_config(cls, options, *, root, docs):
        return cls()

    async def run(self, turn: Turn):
        yield TextDelta("a")
        await self.release.wait()
        yield Finished("done", {})


def test_concurrent_turn_on_same_conversation_is_refused(convs):
    async def run():
        agent = Gated()
        first = convs.run_turn(agent, new_conversation(), system="s", prompt="hi")
        assert isinstance(await anext(first), TextDelta)
        second = [e async for e in convs.run_turn(agent, new_conversation(), system="s", prompt="x")]
        assert second == [Failed("a reply is already being written")]
        other = [
            e
            async for e in convs.run_turn(
                FakeAgent([Finished("o", {})]), new_conversation("c2"), system="s", prompt="x"
            )
        ]
        assert isinstance(other[-1], Finished)
        agent.release.set()
        rest = [e async for e in first]
        assert isinstance(rest[-1], Finished)

    asyncio.run(run())
    assert [m.role for m in convs.get("c1").messages] == ["user", "assistant"]


def test_closing_the_stream_early_releases_the_lock_and_saves_only_the_user_message(convs):
    async def run():
        agent = Gated()
        conv = new_conversation()
        first = convs.run_turn(agent, conv, system="s", prompt="hi")
        await anext(first)
        await first.aclose()
        events = [
            e
            async for e in convs.run_turn(
                FakeAgent([Finished("ok", {})]), convs.get(conv.id), system="s", prompt="again"
            )
        ]
        assert isinstance(events[-1], Finished)

    asyncio.run(run())
    roles = [m.role for m in convs.get("c1").messages]
    assert roles == ["user", "user", "assistant"]


class Scripted(Agent):
    type = "scripted"

    def __init__(self, *items):
        self.items = items

    @classmethod
    def from_config(cls, options, *, root, docs):
        return cls()

    async def run(self, turn: Turn):
        for item in self.items:
            if isinstance(item, Exception):
                raise item
            yield item


def test_stream_without_a_terminal_event_ends_with_failed(convs):
    conv = new_conversation()
    events = drain(convs, Scripted(TextDelta("x")), conv)
    assert events[-1] == Failed("the agent ended without a reply")
    assert [m.role for m in convs.get(conv.id).messages] == ["user"]


def test_exception_after_finished_adds_no_second_terminal_event(convs):
    conv = new_conversation()
    events = drain(convs, Scripted(Finished("ok", {"s": 1}), RuntimeError("late")), conv)
    assert [type(e) for e in events] == [Finished]
    assert [m.role for m in convs.get(conv.id).messages] == ["user", "assistant"]


def test_events_after_a_terminal_event_are_ignored(convs):
    conv = new_conversation()
    events = drain(convs, Scripted(Finished("a", {}), TextDelta("x"), Failed("y")), conv)
    assert [type(e) for e in events] == [Finished]


def test_failing_first_save_yields_failed_and_releases_the_lock(convs, monkeypatch):
    conv = new_conversation()
    agent = FakeAgent([Finished("ok", {})])
    real_put = convs.store.put

    def broken(*args):
        raise RuntimeError("disk full")

    monkeypatch.setattr(convs.store, "put", broken)
    events = drain(convs, agent, conv)
    assert len(events) == 1 and isinstance(events[0], Failed) and "disk full" in events[0].error
    assert agent.turns == [] and conv.messages == []
    monkeypatch.setattr(convs.store, "put", real_put)
    assert isinstance(drain(convs, agent, conv)[-1], Finished)


def test_failing_save_after_finished_yields_failed_and_keeps_the_user_message_only(convs, monkeypatch):
    conv = new_conversation()
    real_put = convs.store.put
    calls = []

    def flaky(*args):
        calls.append(1)
        if len(calls) == 2:
            raise RuntimeError("disk full")
        real_put(*args)

    monkeypatch.setattr(convs.store, "put", flaky)
    events = drain(convs, FakeAgent([Finished("ok", {"s": 1})]), conv)
    assert [type(e) for e in events] == [Failed]
    assert [m.role for m in conv.messages] == ["user"] and conv.state is None
    assert [m.role for m in convs.get(conv.id).messages] == ["user"]
