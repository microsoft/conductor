# OpenAI Provider Documentation

The OpenAI provider enables Conductor workflows to execute agents using OpenAI's models via Pydantic AI (`pydantic-ai` package, `OpenAIChatModel`).

## Table of Contents

- [Quick Start](#quick-start)
- [Architecture & Internal Design](#architecture--internal-design)
- [API Key Setup & Precedence](#api-key-setup--precedence)
- [Custom Endpoints and Gateways](#custom-endpoints-and-gateways)
- [Disambiguation: `provider: openai` vs Copilot `type: openai`](#disambiguation-provider-openai-vs-copilots-type-openai)
- [Model Selection & Runtime Configuration](#model-selection--runtime-configuration)
- [Reasoning Effort Matrix](#reasoning-effort-matrix)
- [MCP Tools Support](#mcp-tools-support)
- [Context Compaction](#context-compaction)
- [Troubleshooting](#troubleshooting)

## Quick Start

### 1. Set up your API key

```bash
export OPENAI_API_KEY=sk-...
```

### 2. Update your workflow

```yaml
workflow:
  name: my-openai-workflow
  runtime:
    provider: openai
    default_model: gpt-5.6-terra

agents:
  - name: assistant
    model: gpt-5.6-terra
    prompt: |
      Answer the following question: {{ workflow.input.question }}
    output:
      answer:
        type: string
    routes:
      - to: $end
```

### 3. Run your workflow

```bash
conductor run my-openai-workflow.yaml --input question="What is Python?"
```

## Architecture & Internal Design

The OpenAI provider uses the shared Pydantic AI execution loop (`src/conductor/providers/_pydantic_ai/runner.py`). `OpenAIProvider` in `src/conductor/providers/openai.py` implements the `AgentProvider` interface and delegates agent execution to `run_agent_pipeline()`.

Key architectural properties:
- **Chat Completions API Only**: Speaks Chat Completions endpoint. There is no support for the OpenAI Responses API.
- **Shared Runner**: Utilizes the shared Pydantic AI runner pipeline (`run_agent_pipeline`), sharing toolset bridges, event callbacks, interrupts, and retry contracts with `ClaudeProvider`.
- **Eager Skill Injection**: OpenAI's API has no native skill-directory surface; skill files (`SKILL.md` and references) are eagerly injected into the prompt envelope by `AgentExecutor`.
- **No Native Plugins**: `plugins: False` capability. Subagents and plugin MCP surfaces are not natively supported.

## API Key Setup & Precedence

### Setting the API Key

You can supply the API key via environment variable or YAML:

```bash
export OPENAI_API_KEY=sk-...
```

Or in YAML:

```yaml
workflow:
  runtime:
    provider:
      name: openai
      api_key: "${OPENAI_API_KEY}"
```

### Precedence Rules

1. **YAML over Environment**: Values explicitly configured in YAML (`api_key`, `base_url`) override environment variables (`OPENAI_API_KEY`, `OPENAI_BASE_URL`).
2. **Environment Fallback**: When omitted in YAML, `OPENAI_BASE_URL` is read from the environment, and `OPENAI_API_KEY` is read from the environment *only when no custom `base_url` is in effect*.
3. **A Custom `base_url` Requires an Explicit `api_key`**: Once a custom endpoint is in effect — from YAML **or** from `OPENAI_BASE_URL` — the ambient `OPENAI_API_KEY` is never forwarded to it, and construction fails with a `ValidationError` unless `api_key` is set in YAML. This keeps a personal OpenAI credential from reaching a third-party endpoint that the workflow author did not explicitly pair it with. Use `api_key: "${OPENAI_API_KEY}"` to opt in deliberately, as the recipes below do.
4. **No Ambient Rerouting**: Ambient environment variables (`OPENAI_API_KEY`, `OPENAI_BASE_URL`) never divert an unconfigured provider. If a workflow specifies `provider: copilot` (or omits provider), ambient `OPENAI_*` variables have zero effect and will not reroute execution.

## Custom Endpoints and Gateways

The OpenAI provider can route requests to any OpenAI-compatible API gateway, local model server, or proxy.

### Provider Configuration Schema

```yaml
workflow:
  runtime:
    provider:
      name: openai
      base_url: "http://localhost:11434/v1"
      api_key: "ollama"
```

| Field | Description | Env Fallback |
|-------|-------------|--------------|
| `base_url` | Custom OpenAI-compatible base URL (typically ending in `/v1`) | `OPENAI_BASE_URL` |
| `api_key` | API key for authentication | `OPENAI_API_KEY`, but only when no custom `base_url` is in effect (see [Precedence Rules](#precedence-rules)) |
| `headers` | Extra HTTP headers sent with every request (requires `base_url` or `api_key`) | None |

> Setting `OPENAI_BASE_URL` and `OPENAI_API_KEY` together in the environment is **not** a
> working configuration: the custom endpoint activates, the ambient key is refused, and
> construction raises `ValidationError`. Put the key in YAML — `api_key: "${OPENAI_API_KEY}"`
> interpolates it at load time, so the literal value still never lands in checkpoints or
> dashboard events.

### Recipe: Omniroute-style Proxy

```yaml
workflow:
  name: omniroute-workflow
  runtime:
    provider:
      name: openai
      base_url: "https://omniroute.example.com/v1"
      api_key: "${OMNIROUTE_API_KEY}"
    default_model: gpt-4o
```

### Recipe: Tag Requests for a Gateway

`headers` are sent on every request the provider makes, so a gateway can group
one run's requests, for example for per-run cost or tracing. Values support
`${VAR}` interpolation. Header values are plain strings, not secrets: keep
credentials in `api_key`.

```yaml
workflow:
  runtime:
    provider:
      name: openai
      base_url: "https://gateway.example.com/v1"
      api_key: "${GATEWAY_API_KEY}"
      headers:
        x-run-id: "${BUILD_ID}"
```

### Recipe: OpenRouter

```yaml
workflow:
  name: openrouter-workflow
  runtime:
    provider:
      name: openai
      base_url: "https://openrouter.ai/api/v1"
      api_key: "${OPENROUTER_API_KEY}"
    default_model: meta-llama/llama-3.3-70b-instruct
```

### Recipe: Ollama

```yaml
workflow:
  name: ollama-workflow
  runtime:
    provider:
      name: openai
      base_url: "http://localhost:11434/v1"
      api_key: "ollama"  # Required string; Ollama ignores value but SDK expects one
    default_model: llama3.1
```

### Recipe: vLLM or LM Studio

```yaml
workflow:
  name: local-llm-workflow
  runtime:
    provider:
      name: openai
      # vLLM default: http://localhost:8000/v1
      # LM Studio default: http://localhost:1234/v1
      base_url: "http://localhost:8000/v1"
      api_key: "vllm"
    default_model: mistralai/Mistral-7B-Instruct-v0.3
```

## Disambiguation: `provider: openai` vs Copilot `type: openai`

Conductor offers two ways to use OpenAI-compatible models. They target different runtime engines:

> **Important Difference:**
>
> 1. **Native OpenAI Provider (`provider: openai` or `name: openai`)**:
>    Executes directly against the OpenAI Chat Completions API using Pydantic AI and Python's `openai` SDK. Supports full temperature range (0.0 to 2.0) and uses Conductor's shared Pydantic AI runner.
>
> 2. **Copilot Custom Routing (`provider: { name: copilot, type: openai, ... }`)**:
>    Routes the GitHub Copilot SDK to an OpenAI-compatible wire endpoint. Uses GitHub Copilot as the underlying agentic engine.

## Model Selection & Runtime Configuration

### Chat Completions Only

The OpenAI provider strictly uses the OpenAI Chat Completions endpoint. The OpenAI Responses API is not supported.

### Temperature Range (0.0 – 2.0)

Unlike the Claude and Copilot providers which cap temperature at `1.0`, the OpenAI provider accepts temperatures from `0.0` to `2.0`.

```yaml
workflow:
  runtime:
    provider: openai
    default_model: gpt-5.6-terra
    temperature: 1.5  # Valid for OpenAI (0.0 to 2.0 range)
```

`conductor validate` enforces provider-aware temperature bounds: values > 1.0 raise validation errors for Claude/Copilot but are permitted for OpenAI.

## Reasoning Effort Matrix

OpenAI reasoning models (such as `o1`, `o3-mini`) support the `reasoning.effort` setting.

| Effort Level | Supported by OpenAI | Note |
|--------------|----------------------|------|
| `low` | Yes (reasoning models) | Fast reasoning |
| `medium` | Yes (reasoning models) | Balanced reasoning |
| `high` | Yes (reasoning models) | Deep reasoning |
| `xhigh` | **No (Rejected)** | `o1`, `o3-mini` and `o4-mini` accept only `low`/`medium`/`high`; `xhigh` arrived with a later model generation and is not offered by this provider. |
| `max` | **No (Rejected)** | Raises `ValidationError` |

Only reasoning models accept `reasoning.effort`; on a non-reasoning model such as `gpt-4o` the setting is validated against the model and also raises `ValidationError`.

```yaml
workflow:
  runtime:
    provider: openai
    default_model: o3-mini
    default_reasoning_effort: medium  # low, medium, high
```

Attempting to set `reasoning.effort: max` with the OpenAI provider will be rejected during validation or execution.

## MCP Tools Support

The OpenAI provider supports stdio MCP servers via Conductor's `MCPManager`.

```yaml
workflow:
  runtime:
    provider: openai
    default_model: gpt-5.6-terra
    mcp_servers:
      fetch:
        command: uvx
        args: ["mcp-server-fetch"]
```

HTTP and SSE MCP server types are not supported by the OpenAI provider (`stdio` only).

## Context Compaction

The OpenAI provider supports automatic, client-side context compaction. When the estimated history size crosses a calculated threshold, Conductor condenses the conversation.

### How Compaction Resolves on OpenAI

*   **Context Window:** Conductor first checks for vendor-advertised token limits returned by the endpoint's model listing (`models.list()`). When available, it extracts the context window using a prioritized list of fields: `max_input_tokens`, `context_length`, `max_model_len`, and `max_context_length`. This works with endpoints that advertise token metadata in their models listing (such as OpenRouter, vLLM, or LM Studio). Model matching uses exact and alias matching (`match_model_id`) for suffixes like `-latest` or dates, with no prefix stripping. If the endpoint does not advertise token limits (such as official OpenAI endpoints), or if model listing is unavailable (such as Ollama), Conductor falls back to the `genai-prices` registry for first-party endpoints, or to the conservative 128,000 tokens fallback for custom `base_url` endpoints.
*   **Output Limit:** The provider resolves the limit from the effective `max_tokens` sent to the API (source `settings` if configured, or source `default` for the unified 16384 default). This value is capped at runtime by vendor-advertised limits from the models listing using `max_output_tokens` or `top_provider.max_completion_tokens` (source `provider-cap`). To ensure consistent output limits and predictable compaction thresholds, Conductor always sends the `max_tokens` parameter (defaulting to 16384) to the OpenAI Chat Completions API.
*   **Trigger Threshold:** Calculated using the formula:
    $$\text{Trigger} = \text{Context Window} - (\text{Output Limit} + \text{Buffer})$$
    where the tool buffer is resolved dynamically from configured tool limits (defaulting to 40,000 tokens).

For more details on the compaction tiers, hysteresis gap, and usage limits, see the [Workflow Syntax Guide](../workflow-syntax.md#context-compaction).

## Troubleshooting

### Missing API Key

If no API key is found in environment or YAML:

```text
ValidationError: OPENAI_API_KEY environment variable is not set and no api_key was provided
```
