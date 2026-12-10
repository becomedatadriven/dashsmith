"""Agent harnesses: the built-in types, then plugins under the `dashsmith.agents` group."""

from __future__ import annotations

from importlib import import_module
from importlib.metadata import entry_points
from pathlib import Path
from typing import TYPE_CHECKING, Any

from dashsmith.agents.base import (
    Agent,
    AgentConfigError,
    Event,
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

if TYPE_CHECKING:
    from dashsmith.docs import DocStore

ENTRY_POINT_GROUP = "dashsmith.agents"

# Built-in harness types as "module:Class", imported only when types are listed.
_BUILTIN: dict[str, str] = {"claude": "dashsmith.agents.claude:ClaudeAgent"}

__all__ = [
    "ENTRY_POINT_GROUP",
    "Agent",
    "AgentConfigError",
    "Event",
    "Failed",
    "Finished",
    "Image",
    "TextDelta",
    "Tool",
    "ToolFinished",
    "ToolResult",
    "ToolStarted",
    "Turn",
    "available",
    "build_agent",
]


def available() -> dict[str, type[Agent]]:
    """Agent classes by `type`: the built-ins, then plugins, which may replace a built-in of the same type."""
    types: dict[str, type[Agent]] = {}
    for name, path in _BUILTIN.items():
        module, _, attr = path.partition(":")
        types[name] = getattr(import_module(module), attr)
    for ep in entry_points(group=ENTRY_POINT_GROUP):
        cls = ep.load()
        if not (isinstance(cls, type) and issubclass(cls, Agent)):
            raise AgentConfigError(f"entry point {ep.name} = {ep.value} is not a dashsmith Agent subclass")
        types[getattr(cls, "type", ep.name)] = cls
    return types


def agent_type(config: dict[str, Any], types: dict[str, type[Agent]] | None = None) -> type[Agent]:
    """The class `config`'s `type` names; AgentConfigError for a missing or unknown type or a missing extra."""
    types = available() if types is None else types
    kind = config.get("type")
    if not kind:
        raise AgentConfigError("agent: needs a 'type'")
    if not isinstance(kind, str):
        raise AgentConfigError("agent: type must be a string")
    if kind not in types:
        raise AgentConfigError(
            f"agent: unknown agent type '{kind}'; installed types are {sorted(types)}. "
            f"A plugin package registers more under the '{ENTRY_POINT_GROUP}' entry points."
        )
    cls = types[kind]
    extra = cls.missing_extra()
    if extra:
        raise AgentConfigError(f"agent needs the {extra} extra: pip install 'dashsmith[{extra}]'")
    return cls


def build_agent(config: dict[str, Any] | None, *, root: Path, docs: DocStore) -> Agent | None:
    """The Agent for dashsmith.yml's `agent:` block, or None when the project has none."""
    if config is None:
        return None
    cls = agent_type(config)
    return cls.from_config({k: v for k, v in config.items() if k != "type"}, root=root, docs=docs)
