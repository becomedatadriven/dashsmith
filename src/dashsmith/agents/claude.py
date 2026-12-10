"""The built-in `claude` harness, on the Claude Agent SDK (the `agent` extra).

The agent gets no built-in tool but Read and Skill, and only when skills are on; a PreToolUse hook confines Read
to the agent's working folder, and `can_use_tool` denies every other built-in tool the CLI asks about.
Everything else it reaches goes through dashsmith's tools, served in-process as the `dashsmith` MCP server, and
through the MCP servers the `agent:` block or the turn names."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import logging
import os
import secrets
from collections.abc import AsyncIterator
from pathlib import Path
from typing import TYPE_CHECKING, Any

import yaml

from dashsmith.agents.base import (
    Agent,
    AgentConfigError,
    Event,
    Failed,
    Finished,
    TextDelta,
    Tool,
    ToolFinished,
    ToolStarted,
    Turn,
)

try:
    import claude_agent_sdk as sdk
    from claude_agent_sdk import query
except ImportError:  # the `agent` extra is not installed; missing_extra() says so
    sdk = None
    query = None

if TYPE_CHECKING:
    from dashsmith.docs import DocStore

log = logging.getLogger("dashsmith.agents.claude")

DEFAULT_MODEL = "claude-opus-5-5"
DEFAULT_WORKDIR = "agent"
DEFAULT_MAX_TURNS = 30
SERVER_NAME = "dashsmith"
SESSION_KIND = "agent-session"
DISALLOWED_TOOLS = ["Bash", "Write", "Edit", "WebFetch", "WebSearch", "NotebookEdit"]
# Flag-level settings for the SDK process: skills and commands run no inline shell blocks.
SDK_SETTINGS = {"disableSkillShellExecution": True}
_MCP_PREFIX = f"mcp__{SERVER_NAME}__"
_MAX_ERROR = 300


class SessionDocs:
    """The SDK's session store on a DocStore: each transcript is one document of kind `agent-session` holding its
    entries in append order.

    The DocStore file belongs to one project, so the document key is the session id, plus `/<subpath>` for a
    subagent transcript; the SDK's `project_key` (derived from the working folder) is left out, so a session
    still resumes after the project moves to another path. An append reads, extends and writes the
    document; one turn per conversation at a time keeps appends to a session from interleaving."""

    def __init__(self, docs: DocStore):
        self.docs = docs

    @staticmethod
    def _key(key: dict[str, Any]) -> str:
        subpath = key.get("subpath")
        return f"{key['session_id']}/{subpath}" if subpath else key["session_id"]

    def _append(self, doc_key: str, entries: list[dict[str, Any]]) -> None:
        body = self.docs.get(SESSION_KIND, doc_key) or {"entries": []}
        seen = {e["uuid"] for e in body["entries"] if "uuid" in e}
        for entry in entries:
            uuid = entry.get("uuid")
            if uuid is not None:
                if uuid in seen:
                    continue
                seen.add(uuid)
            body["entries"].append(entry)
        self.docs.put(SESSION_KIND, doc_key, body)

    async def append(self, key: dict[str, Any], entries: list[dict[str, Any]]) -> None:
        """Add entries after the stored ones; an entry whose `uuid` is already stored is skipped."""
        await asyncio.to_thread(self._append, self._key(key), entries)

    async def load(self, key: dict[str, Any]) -> list[dict[str, Any]] | None:
        """Every entry of the transcript in append order, or None when it was never written."""
        body = await asyncio.to_thread(self.docs.get, SESSION_KIND, self._key(key))
        return None if body is None else body["entries"]

    async def list_subkeys(self, key: dict[str, Any]) -> list[str]:
        """The subpaths of the session's subagent transcripts."""
        prefix = f"{key['session_id']}/"
        rows = await asyncio.to_thread(self.docs.list, SESSION_KIND, prefix)
        return [k[len(prefix) :] for k, _ in rows]

    async def delete(self, key: dict[str, Any]) -> None:
        """Remove the transcript; removing a main transcript removes its subagent transcripts too."""
        doc_key = self._key(key)
        await asyncio.to_thread(self.docs.delete, SESSION_KIND, doc_key)
        if not key.get("subpath"):
            for subpath in await self.list_subkeys(key):
                await asyncio.to_thread(self.docs.delete, SESSION_KIND, f"{doc_key}/{subpath}")


def _frontmatter(text: str) -> dict[str, Any] | None:
    """The YAML mapping of a leading `---` block, or None when there is none or it does not parse to one."""
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return None
    for i, line in enumerate(lines[1:], start=1):
        if line.strip() == "---":
            try:
                data = yaml.safe_load("\n".join(lines[1:i]))
            except yaml.YAMLError:
                return None
            return data if isinstance(data, dict) else None
    return None


def check_workdir(workdir: Path, label: str) -> None:
    """AgentConfigError unless the agent folder's `.claude/` holds nothing but a `skills/` directory with no
    symlink anywhere in it, and no SKILL.md whose frontmatter defines `hooks`. `label` is the folder as the
    `agent:` block names it, used in the messages."""
    claude_dir = workdir / ".claude"
    if claude_dir.is_symlink():
        raise AgentConfigError(f"symlinks are not allowed in the agent folder: {label}/.claude")
    if not claude_dir.exists():
        return
    for entry in sorted(claude_dir.iterdir()):
        if entry.is_symlink():
            raise AgentConfigError(f"symlinks are not allowed in the agent folder: {label}/.claude/{entry.name}")
        if entry.name != "skills" or not entry.is_dir():
            raise AgentConfigError(f"the agent folder holds skills only; remove {label}/.claude/{entry.name}")
    skills = claude_dir / "skills"
    if not skills.exists():
        return
    found: list[Path] = []
    for folder, dirs, files in os.walk(skills, followlinks=False):
        for name in sorted(dirs) + sorted(files):
            path = Path(folder) / name
            if path.is_symlink():
                rel = path.relative_to(workdir).as_posix()
                raise AgentConfigError(f"symlinks are not allowed in the agent folder: {label}/{rel}")
            if name.lower() == "skill.md" and name in files:
                found.append(path)
    for skill in sorted(found):
        try:
            meta = _frontmatter(skill.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError):
            continue
        if meta and "hooks" in meta:
            rel = skill.relative_to(workdir).as_posix()
            raise AgentConfigError(f"skills may not define hooks; remove `hooks` from {label}/{rel}")


def read_allowed(path: str, workdir: Path) -> bool:
    """True when `path` (absolute, or relative to `workdir`), with symlinks and `..` resolved, is inside
    `workdir`."""
    if not path:
        return False
    root = workdir.resolve()
    target = Path(path)
    if not target.is_absolute():
        target = root / target
    try:
        return target.resolve().is_relative_to(root)
    except (OSError, RuntimeError):
        return False


def read_hook(workdir: Path, private_dir: Path | None = None):
    """The PreToolUse hook for Read: it denies a read whose `file_path` is missing, not a string, outside
    `workdir` or inside `private_dir` (dashsmith's cache folder), and gives no opinion otherwise. Hooks run on
    every call, whatever the permission rules allow."""

    async def hook(payload: dict[str, Any], tool_use_id: str | None, context: Any) -> dict[str, Any]:
        path = (payload.get("tool_input") or {}).get("file_path")
        if (
            isinstance(path, str)
            and read_allowed(path, workdir)
            and not (private_dir is not None and read_allowed(path, private_dir))
        ):
            return {}
        return {
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "permissionDecision": "deny",
                "permissionDecisionReason": "Read is limited to the agent's working folder.",
            }
        }

    return hook


def can_use_tool(workdir: Path):
    """The SDK permission callback, for the calls the CLI's rules leave to it: Read inside `workdir`, the Skill
    tool and MCP tools are allowed; every other built-in tool is denied."""

    async def check(name: str, args: dict[str, Any], context: Any):
        if name.startswith("mcp__") or name == "Skill":
            return sdk.PermissionResultAllow()
        if name == "Read":
            if read_allowed(str(args.get("file_path", "")), workdir):
                return sdk.PermissionResultAllow()
            return sdk.PermissionResultDeny(message="Read is limited to the agent's working folder.")
        return sdk.PermissionResultDeny(message=f"The {name} tool is not available.")

    return check


def sdk_tools(tools: tuple[Tool, ...]) -> list[Any]:
    """Each dashsmith Tool as an SDK MCP tool. An exception in a handler becomes an error result, so the agent
    can carry on."""

    def wrap(t: Tool):
        async def handler(args: dict[str, Any]) -> dict[str, Any]:
            try:
                r = await t.handler(args)
            except Exception:  # a failing tool is the agent's to handle, not the turn's end
                error_id = secrets.token_hex(4)
                log.exception("agent tool %s failed (error %s)", t.name, error_id)
                return {"content": [{"type": "text", "text": f"{t.name} failed (error {error_id})"}], "is_error": True}
            return {"content": [{"type": "text", "text": r.text}], "is_error": r.is_error}

        # The SDK reads a schema with no `properties` as a mapping of parameter names to types.
        schema = {"properties": {}, **t.input_schema}
        return sdk.tool(t.name, t.description, schema)(handler)

    return [wrap(t) for t in tools]


def tool_server(tools: tuple[Tool, ...]) -> Any:
    """The in-process MCP server that serves the turn's tools."""
    return sdk.create_sdk_mcp_server(name=SERVER_NAME, tools=sdk_tools(tools))


def build_options(
    config: dict[str, Any],
    turn: Turn,
    workdir: Path,
    server: Any,
    session_store: SessionDocs | None = None,
    *,
    private_dir: Path | None = None,
) -> Any:
    """The SDK options for one turn: the `agent:` block's options with the turn's `model`, `effort`,
    `mcp_servers` (merged over the configured ones) and `skills` on top."""
    per_call = turn.options
    skills = per_call.get("skills")
    mcp_servers = {**(config.get("mcp_servers") or {}), **(per_call.get("mcp_servers") or {}), SERVER_NAME: server}
    api_key = config.get("api_key")
    return sdk.ClaudeAgentOptions(
        system_prompt=turn.system,
        model=per_call.get("model") or config.get("model") or DEFAULT_MODEL,
        effort=per_call.get("effort") or config.get("effort"),
        max_turns=config.get("max_turns") or DEFAULT_MAX_TURNS,
        tools=["Read", "Skill"] if skills else [],
        disallowed_tools=list(DISALLOWED_TOOLS),
        # With no skills no settings file is read; an empty `skills` also hides skills that ship with the SDK.
        skills=skills if skills else [],
        setting_sources=["project"] if skills else [],
        mcp_servers=mcp_servers,
        strict_mcp_config=True,
        cwd=workdir,
        resume=(turn.state or {}).get("session_id"),
        session_store=session_store,
        include_partial_messages=True,
        can_use_tool=can_use_tool(workdir),
        hooks={
            "PreToolUse": [sdk.HookMatcher(matcher="Read", hooks=[read_hook(workdir, private_dir)], on_failure="block")]
        },
        env={"ANTHROPIC_API_KEY": api_key} if api_key else {},
        settings=json.dumps(SDK_SETTINGS),
    )


async def prompt_messages(turn: Turn) -> AsyncIterator[dict[str, Any]]:
    """The turn's prompt as the SDK's streamed input: one user message, its images first, then the text."""
    content: list[dict[str, Any]] = [
        {
            "type": "image",
            "source": {"type": "base64", "media_type": i.media_type, "data": base64.b64encode(i.data).decode()},
        }
        for i in turn.images
    ]
    content.append({"type": "text", "text": turn.prompt})
    yield {"type": "user", "message": {"role": "user", "content": content}, "parent_tool_use_id": None}


def _tool_name(name: str) -> str:
    return name[len(_MCP_PREFIX) :] if name.startswith(_MCP_PREFIX) else name


def to_events(message: Any, tool_names: dict[str, str]) -> list[Event]:
    """The dashsmith events of one SDK message. `tool_names` maps tool-use ids to tool names across the messages
    of a turn, so a tool result is reported under the name of its call; dashsmith's tools lose their MCP prefix."""
    if isinstance(message, sdk.StreamEvent):
        event = message.event
        delta = event.get("delta") or {}
        if (
            event.get("type") == "content_block_delta"
            and delta.get("type") == "text_delta"
            and message.parent_tool_use_id is None
        ):
            return [TextDelta(delta.get("text", ""))]
        return []
    if isinstance(message, sdk.AssistantMessage):
        events: list[Event] = []
        for block in message.content:
            if isinstance(block, sdk.ToolUseBlock):
                tool_names[block.id] = _tool_name(block.name)
                events.append(ToolStarted(tool_names[block.id], dict(block.input)))
        return events
    if isinstance(message, sdk.UserMessage) and isinstance(message.content, list):
        return [
            ToolFinished(tool_names.get(block.tool_use_id, "unknown"), bool(block.is_error))
            for block in message.content
            if isinstance(block, sdk.ToolResultBlock)
        ]
    if isinstance(message, sdk.ResultMessage):
        if message.is_error:
            detail = f": {message.errors[0]}" if message.errors else ""
            return [Failed(f"the agent stopped with {message.subtype}{detail}"[:_MAX_ERROR])]
        return [Finished(message.result or "", {"session_id": message.session_id})]
    return []


class ClaudeAgent(Agent):
    """The `claude` harness. Options: `model`, `effort`, `workdir` (relative to the project, holding
    `.claude/skills/`), `mcp_servers`, `max_turns` and `api_key`."""

    type = "claude"

    def __init__(self, options: dict[str, Any], workdir: Path, docs: DocStore, label: str | None = None):
        self.options = options
        self.workdir = workdir
        self.private_dir = docs.path.parent
        self.label = label or str(workdir)
        self.sessions = SessionDocs(docs)

    @classmethod
    def missing_extra(cls) -> str | None:
        return "agent" if sdk is None else None

    @classmethod
    def from_config(cls, options: dict[str, Any], *, root: Path, docs: DocStore) -> ClaudeAgent:
        workdir = cls.check_options(options, root=root, cache_dir=docs.path.parent)
        return cls(options, root / workdir, docs, label=workdir)

    @classmethod
    def check_options(cls, options: dict[str, Any], *, root: Path, cache_dir: Path) -> str:
        """AgentConfigError for a bad option or agent folder; else `workdir` as the block names it. The folder
        must sit strictly inside the project and apart from the cache folder, which holds the stores and the
        conversations, and pass `check_workdir`."""
        workdir = options.get("workdir", DEFAULT_WORKDIR)
        if not isinstance(workdir, str) or Path(workdir).is_absolute():
            raise AgentConfigError("agent: workdir must be a folder relative to the project")
        folder, project, cache = (root / workdir).resolve(), root.resolve(), cache_dir.resolve()
        if folder == project or not folder.is_relative_to(project):
            raise AgentConfigError(f"agent: workdir '{workdir}' must be a folder inside the project, not the project")
        if folder.is_relative_to(cache) or cache.is_relative_to(folder):
            raise AgentConfigError(
                f"agent: workdir '{workdir}' must not contain or sit inside the cache folder, which holds the "
                "stores and the conversations"
            )
        servers = options.get("mcp_servers")
        if servers is not None and not isinstance(servers, dict):
            raise AgentConfigError("agent: mcp_servers must be a mapping of server names to their settings")
        max_turns = options.get("max_turns", DEFAULT_MAX_TURNS)
        if not isinstance(max_turns, int) or isinstance(max_turns, bool) or max_turns < 1:
            raise AgentConfigError("agent: max_turns must be a positive whole number")
        check_workdir(root / workdir, workdir)
        return workdir

    def _error(self, exc: BaseException) -> str:
        text = str(exc).splitlines()[0] if str(exc) else ""
        key = self.options.get("api_key")
        if key:
            text = text.replace(str(key), "***")
        return f"{type(exc).__name__}: {text}"[:_MAX_ERROR] if text else type(exc).__name__

    async def run(self, turn: Turn) -> AsyncIterator[Event]:
        try:
            check_workdir(self.workdir, self.label)
        except AgentConfigError as exc:
            yield Failed(str(exc))
            return
        final: Event | None = None
        try:
            self.workdir.mkdir(parents=True, exist_ok=True)
            opts = build_options(
                self.options,
                turn,
                self.workdir,
                tool_server(turn.tools),
                self.sessions,
                private_dir=self.private_dir,
            )
            tool_names: dict[str, str] = {}
            async with contextlib.aclosing(query(prompt=prompt_messages(turn), options=opts)) as messages:
                async for message in messages:
                    for event in to_events(message, tool_names):
                        if final is not None:
                            continue
                        if isinstance(event, Finished | Failed):
                            final = event
                        else:
                            yield event
        except Exception as exc:
            if final is None:
                final = Failed(self._error(exc))
        yield final if final is not None else Failed("the agent ended without a result")
