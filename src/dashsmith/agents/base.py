"""The harness-neutral agent interface: a Turn goes in, a stream of Events comes out."""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, ClassVar

if TYPE_CHECKING:
    from dashsmith.docs import DocStore


class AgentConfigError(ValueError):
    """The `agent:` block names an unknown type, lacks an option or needs a package that is not installed."""


@dataclass(frozen=True)
class Image:
    media_type: str  # e.g. "image/png"
    data: bytes


@dataclass(frozen=True)
class ToolResult:
    text: str
    is_error: bool = False


@dataclass(frozen=True)
class Tool:
    """A capability dashsmith gives the agent. `name` matches [a-z_]+; `input_schema` is the JSON Schema of an
    object; the handler gets the parsed input."""

    name: str
    description: str
    input_schema: dict[str, Any]
    handler: Callable[[dict[str, Any]], Awaitable[ToolResult]]


@dataclass(frozen=True)
class Turn:
    """One user message to the agent and everything it may use to answer.

    `state` is what the harness returned in Finished for this conversation last time; None starts a conversation.
    `options` are per-call harness options (skills, mcp_servers, model) applied on top of dashsmith.yml."""

    system: str
    prompt: str
    images: tuple[Image, ...] = ()
    tools: tuple[Tool, ...] = ()
    state: dict[str, Any] | None = None
    options: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class TextDelta:
    text: str


@dataclass(frozen=True)
class ToolStarted:
    name: str
    input: dict[str, Any]


@dataclass(frozen=True)
class ToolFinished:
    name: str
    is_error: bool


@dataclass(frozen=True)
class Finished:
    text: str
    state: dict[str, Any]


@dataclass(frozen=True)
class Failed:
    error: str


Event = TextDelta | ToolStarted | ToolFinished | Finished | Failed


class Agent(ABC):
    """An agent harness. A run yields any number of TextDelta, ToolStarted and ToolFinished events, then exactly
    one Finished or Failed."""

    type: ClassVar[str]

    @classmethod
    def missing_extra(cls) -> str | None:
        """The pip extra to install when this harness's package is missing, else None."""
        return None

    @classmethod
    @abstractmethod
    def from_config(cls, options: dict[str, Any], *, root: Path, docs: DocStore) -> Agent:
        """Build the harness from the `agent:` options (without `type`); `root` is the project folder."""

    @abstractmethod
    def run(self, turn: Turn) -> AsyncIterator[Event]:
        """Stream the events of one turn."""
