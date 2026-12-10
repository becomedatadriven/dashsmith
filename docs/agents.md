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

## Writing a harness

Subclass `dashsmith.agents.base.Agent`: set `type`, implement `from_config(options, *, root, docs)` (`options` is the block without `type`, `root` the project folder, `docs` the `DocStore` for stored documents) and `run(turn)`, an async generator of events. Override `missing_extra()` to return the pip extra a missing package needs.

Register the class under the `dashsmith.agents` entry-point group in the plugin package:

```toml
[project.entry-points."dashsmith.agents"]
myagent = "my_package.harness:MyAgent"
```

A plugin may replace a built-in type of the same name.
