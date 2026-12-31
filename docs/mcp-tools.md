# MCP Tools

Conductor supports [Model Context Protocol (MCP)](https://modelcontextprotocol.io/) servers, enabling agents to use external tools such as web search, code execution, file operations, and custom API integrations.

MCP servers are configured at the workflow level and made available to all agents. Each agent can optionally filter which tools it uses.

> **This page is about Conductor *calling* MCP tools.** For the mirror
> image — Conductor *being* an MCP server, exposing your workflows as
> tools to Claude Code, VS Code, Cursor, or any other MCP host — see
> [MCP Server](mcp-server.md).

## Quick Start

Add an MCP server to your workflow's `runtime` section:

```yaml
workflow:
  name: research-workflow
  entry_point: researcher
  runtime:
    provider: copilot
    mcp_servers:
      web-search:
        command: npx
        args: ["-y", "open-websearch@latest"]
        tools: ["*"]
```

The agent can now use tools provided by the `web-search` MCP server.

## Server Types

Conductor supports three MCP server transport types:

### stdio (default)

Spawns a local process and communicates over stdin/stdout. This is the most common type.

```yaml
mcp_servers:
  web-search:
    type: stdio          # default, can be omitted
    command: npx
    args: ["-y", "open-websearch@latest"]
    env:
      MODE: stdio
    tools: ["*"]
```

| Field | Required | Description |
|---|---|---|
| `type` | No | `"stdio"` (default) |
| `command` | **Yes** | Command to run (e.g., `npx`, `node`, `python`) |
| `args` | No | Command-line arguments (list of strings) |
| `env` | No | Environment variables for the subprocess |
| `tools` | No | Tool filter list; `["*"]` = all tools (default) |
| `timeout` | No | Timeout in milliseconds |

### http

Connects to a remote MCP server over HTTP with streamable transport.

```yaml
mcp_servers:
  remote-tools:
    type: http
    url: https://mcp.example.com/tools
    headers:
      X-Api-Key: ${API_KEY}
    tools: ["*"]
```

| Field | Required | Description |
|---|---|---|
| `type` | **Yes** | `"http"` |
| `url` | **Yes** | Server URL |
| `headers` | No | HTTP headers (e.g., API keys) |
| `tools` | No | Tool filter list; `["*"]` = all tools (default) |
| `timeout` | No | Timeout in milliseconds |

### sse

Connects to a remote MCP server over Server-Sent Events (SSE).

```yaml
mcp_servers:
  streaming-tools:
    type: sse
    url: https://mcp.example.com/sse
    headers:
      Authorization: Bearer ${TOKEN}
    tools: ["*"]
```

The configuration fields are the same as `http`.

> **Provider note:** The Claude and OpenAI providers support only `stdio` servers. The `http` and `sse` types are supported by the Copilot, Claude Agent SDK and [Apple](#apple-provider) providers.

## Direct MCP Steps

Conductor supports two distinct ways to execute MCP tools:

1. **LLM-driven tool calling:** An AI agent receives tool definitions from configured `mcp_servers` and autonomously chooses which tools to call and what arguments to supply.
2. **Direct MCP steps (`type: mcp`):** A deterministic workflow step invokes an MCP tool directly with authored arguments, without involving an LLM.

Direct MCP steps run deterministically, spend zero LLM tokens, and capture structured result envelopes (`content`, `structured`, `is_error`) directly into the workflow context. This enables explicit routing on tool outputs and errors.

```yaml
agents:
  - name: fetch_file
    type: mcp
    server: filesystem
    tool: read_file
    arguments:
      path: "config.json"
    routes:
      - to: handle_error
        when: "{{ output.is_error }}"
      - to: parse_config
```

Direct MCP steps are provider-independent (they work with any provider or even without an LLM provider configured) and execute on `stdio` MCP servers. See [Workflow Syntax: MCP Steps](workflow-syntax.md#mcp-steps) for the complete reference on arguments, envelope merging, and routing semantics.

## Configuration Reference

### Full Schema

```yaml
workflow:
  runtime:
    mcp_servers:
      <server-name>:           # Unique name (used as tool prefix)
        type: stdio | http | sse   # Transport type (default: stdio)
        
        # stdio fields
        command: <string>      # Command to run (required for stdio)
        args: [<string>, ...]  # Command arguments
        env:                   # Environment variables
          KEY: value
        
        # http/sse fields
        url: <string>          # Server URL (required for http/sse)
        headers:               # HTTP headers
          Header-Name: value
        
        # Common fields
        tools: ["*"]           # Tool filter (default: all)
        timeout: <int>         # Timeout in milliseconds (enforcement depends on the provider)
```

How `timeout` is applied depends on who owns the MCP connection:

- Conductor-managed stdio connections (Claude and OpenAI agents, and `type: mcp`
  steps) enforce it on server startup (initialization and tool discovery) and on
  each tool call.
- Apple enforces the same startup and call timeout for all three transports.
- Copilot delegates timeout handling to its SDK.
- Claude Agent SDK ignores this setting and logs a warning.

### Tool Naming

Tools from MCP servers are prefixed with the server name to avoid collisions:

```
{server-name}__{tool-name}
```

For example, a server named `web-search` providing a tool called `search` becomes `web-search__search`.

### Tool Filtering

You can control which tools are available at two levels:

**Per-server filtering** — limit which tools from a server are exposed:

```yaml
mcp_servers:
  web-search:
    command: npx
    args: ["-y", "open-websearch@latest"]
    tools: ["search"]  # Only expose the "search" tool, not all tools
```

**Per-agent filtering** — limit which tools a specific agent can use:

```yaml
tools: [web-search__search]  # top-level grant, alongside agents

agents:
  - name: researcher
    tools:
      - web-search__search      # Only this MCP tool
    prompt: "Research the topic..."
```

An explicit agent list must be a subset of the top-level workflow `tools`.
If omitted or `null`, the agent inherits the workflow list, or the provider
default when that list is empty. See [workflow tools](workflow-syntax.md#tools).

## Environment Variables

MCP server environment variables support `${VAR}` and `${VAR:-default}` syntax for runtime resolution:

```yaml
mcp_servers:
  my-server:
    command: node
    args: ["server.js"]
    env:
      API_KEY: ${MY_API_KEY}              # Required — fails if not set
      DEBUG: ${DEBUG_MODE:-false}          # Optional — defaults to "false"
      REGION: ${AWS_REGION:-us-east-1}    # Optional — defaults to "us-east-1"
```

Environment variables are resolved at runtime from the current process environment, not at YAML load time. This allows sensitive values like API keys to remain outside the workflow file.

### Passing values from the command line

You can pass configuration to MCP servers at runtime by setting environment variables before running the workflow:

```bash
# Pass an API key to the MCP server
MY_API_KEY=sk-abc123 uv run conductor run workflow.yaml --input.question="test"

# Or export first
export MY_API_KEY=sk-abc123
uv run conductor run workflow.yaml --input.question="test"
```

```yaml
# workflow.yaml
workflow:
  runtime:
    mcp_servers:
      my-server:
        command: node
        args: ["server.js"]
        env:
          API_KEY: ${MY_API_KEY}            # Resolved from OS environment at runtime
          ENDPOINT: ${API_ENDPOINT:-https://api.example.com}
```

On Windows (PowerShell):

```powershell
$env:MY_API_KEY = "sk-abc123"
uv run conductor run workflow.yaml --input.question="test"
```

> **Note:** Workflow inputs (`--input.*`) and MCP server environment variables are separate systems. `--input.*` values are available in Jinja2 templates (agent prompts, routes) as `{{ workflow.input.name }}`, while MCP server `env` values come from OS environment variables via `${VAR}` syntax.

> **Known issue (Copilot provider):** The Copilot SDK has a bug where `env` variables in MCP server configs are not passed to MCP server subprocesses. As a workaround, you can inline env vars into the command using shell syntax:
> ```yaml
> mcp_servers:
>   web-search:
>     command: sh
>     args: ["-c", "MODE=stdio exec npx -y open-websearch@latest"]
> ```
> See [copilot-sdk#163](https://github.com/github/copilot-sdk/issues/163) for status.

## Working Directory

You can specify a default directory where stdio-based MCP servers and agent sessions execute. This is useful for workflows interacting with local repositories or specific folders.

The working directory is configured in the workflow `runtime` block or on individual agents:

```yaml
workflow:
  runtime:
    working_dir: "/path/to/default/workspace" # Global default
```

Or on a specific agent:

```yaml
agents:
  - name: code_expert
    working_dir: "/path/to/specific/repo"
```

### Precedence and Resolution

An agent that supports `working_dir` uses its step setting before the current
workflow's `workflow.runtime.working_dir`. A **direct stdio MCP step**
(`type: mcp`) uses only the current workflow's runtime setting; a step-level
`working_dir` is not allowed. The selected setting can be a Jinja2 template.

An omitted setting and relative paths use the
[run base](workflow-syntax.md#working-directory): the captured launch
directory on ordinary Local, or the root bundle directory in the retained
Local, local standalone OCI, or Docker workspace. Child workflows share the
base in their execution filesystem, but not the parent's runtime setting.
To start a direct server in the directory containing its own workflow YAML,
set `working_dir: "{{ workflow.dir }}"` under `workflow.runtime`. For managed
execution this selects the staged YAML directory, not a host source path.

Agent-attached MCP is distinct from a direct MCP step: where the provider
starts stdio servers from the agent session, they use the agent's effective
directory. With `claude-agent-sdk`, MCP Roots follow that cwd.

> ⚠️ **Warning: Working directory is NOT a sandbox**
> Setting the working directory doesn't restrict filesystem access. It only sets the default path where the agent session and stdio MCP subprocesses run. The model can still read or write files outside this directory if it uses absolute paths or parent directory traversals (e.g., `../`). Avoid relying on this setting to sandbox untrusted model execution.

## OAuth Authentication (HTTP/SSE)

For HTTP and SSE servers that require OAuth, Conductor can automatically discover OAuth requirements and fetch Azure AD tokens.

**How it works:**

1. Conductor checks `{server-url}/.well-known/oauth-protected-resource/` for OAuth metadata
2. If the server requires OAuth and no `Authorization` header is configured, Conductor extracts the required scope
3. An Azure AD token is fetched using the Azure CLI (`az account get-access-token`)
4. The token is added as a `Bearer` token in the `Authorization` header

**Prerequisites:**
- Azure CLI installed and authenticated (`az login`)
- The MCP server must expose a `.well-known/oauth-protected-resource/` endpoint

**Manual auth:** If you prefer to manage tokens yourself, set the `Authorization` header directly:

```yaml
mcp_servers:
  secure-server:
    type: http
    url: https://mcp.example.com
    headers:
      Authorization: Bearer ${MY_TOKEN}
```

## Tool Output Limits

To prevent large tool outputs from consuming the entire context window or causing API errors, Conductor supports limiting the size of individual MCP tool results. This behavior is configured globally under the `workflow.runtime.tool_output` block:

```yaml
workflow:
  runtime:
    tool_output:
      enabled: true          # Default: true
      max_chars: 50000       # Default: 50000 (minimum: 1000)
      spill_to_file: true    # Default: true
      spill_dir: null        # Default: null (resolves to OS temp dir /conductor/tool-output)
```

### Configuration Fields

* **`enabled`** (boolean): Controls whether per-result MCP tool output size limiting is active. Defaults to `true`.
* **`max_chars`** (integer): The maximum number of characters to retain from each individual tool result. Defaults to `50000`. Must be at least `1000`.
* **`spill_to_file`** (boolean): When enabled, the full, raw tool output is saved to disk and a marker containing the file path is appended to the truncated prefix delivered to the model. Defaults to `true`. When disabled, **Claude, OpenAI and Apple** truncate without saving a copy, while **Copilot** disables SDK large-output handling entirely (the SDK has no truncate-without-spill mode) and logs a warning that tool output will not be capped.
* **`spill_dir`** (string or null): Custom directory for spill files. If `null`, it defaults to the process's temporary directory (`<tempfile.gettempdir()>/conductor/tool-output`). Relative paths are resolved against the current working directory of the process. Parent directories are created automatically.

### Important Notes and Constraints

* **Per-Result Cap:** The limit is a **per-result** cap applied to each tool result independently, not a cumulative context window budget. Multiple truncated tool results, combined with the agent's prompt and conversation history, can still exceed the model's context window. Tuning should be done via `max_chars` or `max_agent_iterations` to keep context consumption in check; cumulative context budgeting is out of scope.
* **Spill File Security and Lifecycle:** Spill files contain the **raw** tool output, which may include secrets, API keys, or sensitive data. Conductor doesn't delete these files after execution. They are left in the operating system's temporary directory (or the custom `spill_dir`) and are cleaned up only by ambient OS temp cleanup processes or manual operator action.
* **Multibyte Truncation (Copilot):** For the Copilot provider, `max_chars` is forwarded to the native SDK as bytes. This means multibyte UTF-8 characters (such as CJK characters or emojis) may be truncated earlier than `max_chars` characters.
* **Truncation Event:** Claude, OpenAI and Apple emit `agent_tool_output_truncated`. The Copilot SDK doesn't expose a hook for tool output truncation.

### Provider-Specific Behavior

* **Claude Provider:** Truncation is handled conductor-side. If a tool result exceeds `max_chars`, Conductor truncates it and, if `spill_to_file` is true, writes the raw output to a spill file. For standard file-system tools (like `file_reader` or `grep`), Conductor appends a hint instructing the model that it can access the full contents using file-system tools directly.
* **Copilot Provider:** Execution is delegated to the native Copilot SDK's `large_output` capability. If not configured, the SDK uses its default limit of `51200` bytes. The Conductor-configured `max_chars` is mapped to this byte limit.
* **Claude Agent SDK Provider:** Handles tool execution via the native `claude` CLI. Configuration in `runtime.tool_output` is ignored. Truncation and token budgets for tool results are managed by the CLI's native `MAX_MCP_OUTPUT_TOKENS` environment variable.
* **Hermes Provider:** Doesn't support MCP tools. The `runtime.tool_output` configuration is not applicable.
* **Apple Provider:** Conductor applies the cap and spill policy before checking the remaining model window. A result that still does not fit fails the execution, even if the tool already ran.

## Provider Support

| Feature | Copilot | OpenAI | Claude | Claude Agent SDK | Hermes | Apple |
|---|---|---|---|---|---|---|
| stdio servers | ✅ | ✅ | ✅ | ✅ | ❌ | ✅ |
| http servers | ✅ | ❌ | ❌ | ✅ | ❌ | ✅ |
| sse servers | ✅ | ❌ | ❌ | ✅ | ❌ | ✅ |
| Tool filtering | ✅ | ✅ | ✅ | ❌ (refused) | ❌ | ✅ |
| OAuth auto-auth | ✅ | N/A | N/A | ✅ | ❌ | ✅ |
| env var passing | ⚠️ Bug ([#163](https://github.com/github/copilot-sdk/issues/163)) | ✅ | ✅ | ✅ | ❌ | ✅ (stdio only) |
| Tool output limits | ✅ (native SDK) | ✅ (conductor-side) | ✅ (conductor-side) | ✅ (native CLI env var) | N/A | ✅ (conductor-side) |

### Apple Provider

The [Apple provider](providers/apple.md) runs the model locally. Python owns
MCP discovery, authorization and execution, including remote tool calls. The
helper receives tool descriptions, schemas and results, not launch settings
or authentication headers. Do not put credentials in tool descriptions or
results. Use `env` for stdio and `headers` for HTTP/SSE, not the reverse.
For example, assuming each server offers a `lookup` tool:

```yaml
workflow:
  runtime:
    provider: apple
    mcp_servers:
      catalog:
        type: http
        url: https://catalog.example.org/mcp
        headers:
          Authorization: Bearer ${CATALOG_TOKEN}
        tools: [lookup]
      archive:
        type: sse
        url: https://archive.example.org/sse
        tools: [lookup]  # existing OAuth discovery if required

tools: [catalog__lookup, archive__lookup]
```

`tools: [catalog__lookup]` on an agent selects only that server and tool.
The server filter always applies, even with a workflow grant. With neither
workflow nor agent list, all tools allowed by server filters are available
(`["*"]` means all). Agent `tools: []` disables provider discovery and calls,
but [workflow authentication](#oauth-authentication-httpsse) can occur earlier.
Missing grants, ambiguous names, unsupported schemas and failed selected
servers stop the agent. Conductor rechecks authorization and arguments on
each callback. See the [stdio example](../examples/apple-mcp.yaml) and
[report-only validator and replay rules](providers/apple.md#tools-and-replay).

### Copilot Provider

The Copilot provider passes MCP server configurations directly to the Copilot SDK, which handles server lifecycle, tool discovery, and tool execution internally. All three transport types (`stdio`, `http`, `sse`) are supported.

### Claude Provider

The `claude` and `openai` providers and direct `type: mcp` steps use the MCP
Python SDK v2. Existing stdio servers can keep their own SDK versions. See
[MCP tool spans](telemetry.md#mcp-tool-spans) for tracing across processes.

The Claude provider uses Conductor's built-in `MCPManager` to spawn and manage MCP server connections. It:

- Connects to `stdio` servers only
- Converts MCP tools to Claude's native tool format
- Routes tool calls through the MCP session
- Runs an agentic loop: Claude decides when to call tools, Conductor executes them and returns results

HTTP and SSE servers are not supported by the Claude or OpenAI providers. A remote server with either provider as an effective consumer is rejected before run rather than skipped.

### Claude Agent SDK Provider

The Claude Agent SDK provider translates each server into the SDK's own MCP config shape and passes it to the `claude` CLI, which owns server lifecycle and tool execution. All three transport types are supported. Whether MCP tools are an agent's *only* tools or attach alongside the built-in Claude Code tools depends on `runtime.provider.native_tools`: under the default `none` an agent that omits `tools:` has MCP tools and nothing else — see [`examples/claude-agent-sdk-mcp.yaml`](../examples/claude-agent-sdk-mcp.yaml) — while `native_tools: claude_code` adds the full built-in preset (filesystem, shell, web, editing) with automatic approval.

Behaviors specific to this provider:

- **Per-server `tools:` filters are refused.** The SDK's MCP config has no equivalent field, so a narrowing filter cannot be enforced. Rather than forward the server unfiltered — granting more tools than the workflow declared — Conductor raises a `ProviderError` the first time an agent on this provider runs. Note `conductor validate` does not catch this today. Keep the default `tools: ["*"]`.
- **Only declared servers are reachable.** Conductor sets `strict_mcp_config`, so a project `.mcp.json` or user-global MCP setting cannot add servers the workflow never declared.
- **Declared servers are pre-approved by name under `native_tools: none`.** With no built-in tools the session runs in the CLI's `dontAsk` permission mode, which denies anything not pre-approved, so each declared server — from `runtime.mcp_servers` or from a plugin — gets exactly one rule, `mcp__<server>__*`. Nothing broader (`*`, `mcp__*`) is ever granted. Two consequences:
  - Server names must use only letters, digits, `-` and single `_` characters, not starting or ending with `_`. A `.` is rejected because the CLI rewrites any character outside `[A-Za-z0-9_-]` to `_` when it builds tool names, so a server configured as `fs.tools-2` exposes `mcp__fs_tools-2__…` and a `mcp__fs.tools-2__*` rule would never match. A name is embedded in a `__`-delimited, comma-joined permission rule, so anything else could split into a rule naming a different server or granting undeclared tools; it is refused at `conductor validate` and at run time rather than rewritten.
  - An MCP tool that itself requires interactive user approval may be **denied**, since a workflow run has nobody to answer a prompt. Conductor does not fall back to `bypassPermissions` to avoid this.
- **An explicit `tools: []` on an agent that would get MCP servers is refused** — by `conductor validate`, and again by `conductor run` before any server config is written or the session starts — because the servers would still attach while the agent claims to have no tools. This covers servers from `runtime.mcp_servers` and from the agent's plugins, under either `native_tools` value. For an MCP-only agent, omit `tools:` and leave `native_tools` at `none`.

The generated config is written to a `0600` temp file and passed to the CLI by path, so resolved `env` values and `Authorization` headers stay out of the process command line. A fresh file is written and deleted per agent execution.

A per-server `timeout` has no SDK equivalent and is dropped with a warning.

## Examples

### Web Search

```yaml
workflow:
  name: web-research
  entry_point: researcher
  runtime:
    provider: copilot
    mcp_servers:
      web-search:
        command: sh
        args: ["-c", "MODE=stdio DEFAULT_SEARCH_ENGINE=bing exec npx -y open-websearch@latest"]
        tools: ["search"]

agents:
  - name: researcher
    prompt: "Search the web for: {{ workflow.input.query }}"
    routes:
      - to: $end
```

### Multiple MCP Servers

```yaml
workflow:
  name: multi-tool
  entry_point: assistant
  runtime:
    provider: copilot
    mcp_servers:
      web-search:
        command: npx
        args: ["-y", "open-websearch@latest"]
        tools: ["*"]
      context7:
        command: npx
        args: ["-y", "@upstash/context7-mcp@latest"]
        tools: ["*"]

agents:
  - name: assistant
    prompt: "Help the user with their request: {{ workflow.input.question }}"
    routes:
      - to: $end
```

### Claude with MCP Tools

```yaml
workflow:
  name: claude-with-tools
  entry_point: researcher
  runtime:
    provider: claude
    default_model: claude-sonnet-4-5
    mcp_servers:
      web-search:
        command: npx
        args: ["-y", "open-websearch@latest"]
        env:
          MODE: stdio

agents:
  - name: researcher
    prompt: "Research the following topic: {{ workflow.input.topic }}"
    routes:
      - to: $end
```

## See Also

- [MCP Server](mcp-server.md) — the mirror image: exposing Conductor
  workflows as MCP tools via `conductor mcp serve`
- [Workflow Syntax Reference](workflow-syntax.md) — agent `tools` field
- [Configuration Guide](configuration.md) — runtime configuration
- [Provider Comparison](providers/comparison.md) — feature comparison
