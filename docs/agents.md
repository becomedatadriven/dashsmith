# Agents

An agent harness is the piece that talks to a language model for dashsmith. dashsmith hands it one `Turn` (a system prompt, the user's message, optional images, the tools it may call, and the conversation state) and reads back a stream of events. The interface does not depend on any model vendor or SDK, so a harness can be built on whichever agent runtime you prefer.

## The `agent:` block

```yaml
agent:
  type: claude          # the harness type
  model: some-model     # the remaining keys are that harness's options
  api_key: ${API_KEY}   # ${VAR} and ${VAR:-default} are expanded like in `sources`
```

Without an `agent:` block the project has no agent. `dashsmith validate` reports an unknown `type`, and a harness whose package is not installed, with the install command: `pip install 'dashsmith[agent]'`.

## Data reaches an agent only through tools

An agent sees nothing of the project, its stores or its sources on its own. Everything it can read or do is a `Tool` that dashsmith puts in the `Turn`: a name (`[a-z_]+`), a description, the JSON Schema of its input and an async handler that returns a `ToolResult` (`text`, `is_error`). A tool that fails returns `is_error=True`; the agent decides what to do next.

The platform tools (`describe_dashboard`, `sample_rows`, `try_view`, `filter_values`) read data only as views, so row filters apply to every row an agent sees. A person a row filter covers can run SQL the agent writes with `try_view` only on DuckDB stores; on other stores they get the dashboard's views and `sample_rows`.

## The turn and its events

`Turn` fields: `system`, `prompt`, `images` (media type and bytes), `tools`, `state` and `options`. `state` is what the harness returned in its last `Finished` for the conversation, and `None` starts a new one; the harness keeps nothing between turns beyond it. `options` are per-call harness options (such as `model`, `skills` or `mcp_servers`) applied on top of the `agent:` block.

A run yields, in order, any number of events and then exactly one final event:

| Event | Meaning |
|---|---|
| `TextDelta(text)` | A piece of the answer as it is written |
| `ToolStarted(name, input)` | The agent called a tool |
| `ToolFinished(name, is_error)` | The tool returned |
| `Finished(text, state)` | The turn ended; `state` goes in the next `Turn` |
| `Failed(error)` | The turn ended in an error |

## The built-in `claude` harness

`type: claude` runs the agent on the Claude Agent SDK. Install it with `pip install 'dashsmith[agent]'`.

```yaml
agent:
  type: claude
  model: claude-opus-5-5        # the default
  effort: high                  # optional
  workdir: agent                # relative to the project; the default
  max_turns: 30                 # the default
  api_key: ${ANTHROPIC_API_KEY} # optional; otherwise the SDK's usual credentials
  mcp_servers:                  # optional, passed to the SDK as is
    docs:
      type: http
      url: https://mcp.example.com/mcp
```

| Option | Meaning |
|---|---|
| `model` | The model; default `claude-opus-5-5` |
| `effort` | The SDK's effort level (`low`, `medium`, `high`, `xhigh`, `max`); unset leaves the model's default |
| `workdir` | The agent's working folder, relative to the project (default `agent`, created on the first turn). It must be a folder inside the project, not the project itself, and must neither contain nor sit inside `cache_dir`. Skills live in its `.claude/skills/` |
| `mcp_servers` | More MCP servers for the agent, by name, in the SDK's format |
| `max_turns` | The most model round trips in one turn (default 30) |
| `api_key` | The API key, handed to the SDK process only; without it the SDK finds credentials the usual way |

A turn's `options` may set `model`, `effort`, `mcp_servers` (merged over the configured ones) and `skills`: a
list of skill names, or `"all"`.

What the agent can use:

- dashsmith's tools, served in-process as the MCP server `dashsmith`, and the MCP servers named above.
- With skills on, the `Skill` tool and `Read`. A PreToolUse hook confines `Read` to files inside `workdir`
  and outside `cache_dir` (symlinks and `..` are resolved before the check) on every call, whatever the permission rules say. With
  skills off, no built-in tool.
- Never `Bash`, `Write`, `Edit`, `WebFetch`, `WebSearch` or `NotebookEdit`; any other built-in tool is denied.

`workdir` holds skills only: its `.claude/` may contain nothing but `skills/`, with no symlinks anywhere in it.
Anything else there (settings files, `commands/`, `agents/`) keeps the agent from starting, because those can run
hooks and change permissions. Skills are instructions only: their inline shell blocks
are turned off, and a skill whose `SKILL.md` frontmatter defines `hooks` is refused. These checks run at start-up
and again before every turn, which then ends in `Failed`.

The agent process inherits the dashsmith server's environment, which is where the SDK's usual credentials come
from when `api_key` is unset. With skills on, `CLAUDE.md` files in `workdir` and in the folders above it can
reach the agent's context, so keep them free of secrets.

`Finished.text` is the agent's final answer. `TextDelta` events carry everything it writes during the turn,
including what it says between tool calls.

The state a turn returns is `{"session_id": ...}`. The SDK's transcript of the session is kept in dashsmith's
document store (kind `agent-session`, one document per session), a local DuckDB file in `cache_dir`, separate from the dataset store, so the next
turn resumes it after a restart, and after the project moves to another path.

## Writing a harness

Subclass `dashsmith.agents.base.Agent`: set `type`, implement `from_config(options, *, root, docs)` (`options` is the block without `type`, `root` the project folder, `docs` the `DocStore` for stored documents) and `run(turn)`, an async generator of events. Override `missing_extra()` to return the pip extra a missing package needs.

Register the class under the `dashsmith.agents` entry-point group in the plugin package:

```toml
[project.entry-points."dashsmith.agents"]
myagent = "my_package.harness:MyAgent"
```

A plugin may replace a built-in type of the same name.
