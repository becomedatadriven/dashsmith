"""A scripted agent harness for tests: it yields the events it is given and runs the tools it is told to call."""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path

from dashsmith.agents.base import Agent, Event, ToolFinished, ToolResult, ToolStarted, Turn


class FakeAgent(Agent):
    """Replays `script`: an Event is yielded as is; `("call", tool_name, input)` runs that tool's handler from the
    turn and yields ToolStarted, then ToolFinished. Every Turn is kept in `turns`, every tool result in `results`."""

    type = "fake"

    def __init__(self, script: list[Event | tuple[str, str, dict]]):
        self.script = list(script)
        self.turns: list[Turn] = []
        self.results: list[ToolResult] = []

    @classmethod
    def from_config(cls, options: dict, *, root: Path, docs) -> FakeAgent:
        return cls([])

    async def run(self, turn: Turn) -> AsyncIterator[Event]:
        self.turns.append(turn)
        for item in self.script:
            if isinstance(item, tuple):
                _, name, args = item
                tool = next((t for t in turn.tools if t.name == name), None)
                if tool is None:
                    raise KeyError(f"the turn has no tool named '{name}'")
                yield ToolStarted(name, args)
                result = await tool.handler(args)
                self.results.append(result)
                yield ToolFinished(name, result.is_error)
            else:
                yield item
