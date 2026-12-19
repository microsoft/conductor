# OpenTelemetry Tracing

Conductor supports OpenTelemetry (OTel) tracing to help you monitor, debug, and optimize multi-agent workflows. When tracing is enabled, Conductor tracks execution flow and performance across workflows, agents, parallel groups, for-each loops, and tools.

## Overview

Tracing runs on an event-driven system. As steps execute, Conductor emits telemetry spans representing the active phase of the run. This includes:

* Workflow runs (`invoke_workflow`)
* Agent execution loops (`invoke_agent`)
* Dynamic or static parallel group execution
* Sub-workflow invocations
* Tool calls (`execute_tool`)
* Human-in-the-loop gates

For local agents, Conductor can activate native instrumentation for `copilot`,
`claude`, and `openai`. Docker agents have a separate, explicit configuration:
`claude` and `openai` can export native spans from the runner, while `copilot`
uses Conductor's tool-event spans.

## Quickstart

Follow these steps to trace a workflow execution using a local Jaeger collector.

### 1. Install Tracing Dependencies

Tracing is optional. Install the `telemetry` extra to add OpenTelemetry SDK and exporters to your environment:

```bash
uv sync --extra telemetry
```

### 2. Start a Collector

Run Jaeger in a Docker container to collect and visualize your traces:

```bash
docker run --rm -d \
  -p 4317:4317 \
  -p 4318:4318 \
  -p 16686:16686 \
  jaegertracing/all-in-one:latest
```

This starts the OTLP receiver (gRPC on port 4317, HTTP on port 4318) and the Jaeger Web UI on port 16686.

### 3. Configure Tracing

Set the endpoint environment variable to enable tracing. You can set `OTEL_SERVICE_NAME`
to name the service in your tracing backend:

```bash
export OTEL_EXPORTER_OTLP_ENDPOINT=http://localhost:4317
export OTEL_SERVICE_NAME=greeting-workflow
```

### 4. Run the Workflow

```bash
conductor run workflow.yaml
```

Open `http://localhost:16686` in your browser, select your service name, and click "Find Traces" to inspect the workflow execution.

## Configuration

Host telemetry is configured with OTel environment variables. Set
`OTEL_EXPORTER_OTLP_ENDPOINT` or `OTEL_EXPORTER_OTLP_TRACES_ENDPOINT` to enable
tracing; leave both unset to run without host tracing. Docker runners require
their own explicit configuration, described below.

| Variable | Description |
|---|---|
| `OTEL_EXPORTER_OTLP_ENDPOINT` | The OTLP collector base URL (e.g. `http://localhost:4317`). Setting this enables tracing. |
| `OTEL_EXPORTER_OTLP_TRACES_ENDPOINT` | Trace-specific endpoint. It takes precedence over the general endpoint and is used as given. |
| `OTEL_EXPORTER_OTLP_PROTOCOL` | The export protocol to use. Accepts `grpc` (default), `http/protobuf`, or `http/json` (supported by Copilot CLI). |
| `OTEL_EXPORTER_OTLP_TRACES_PROTOCOL` | Trace-specific protocol, taking precedence over the general protocol. |
| `OTEL_SERVICE_NAME` | The service name reported to the collector. |
| `OTEL_RESOURCE_ATTRIBUTES` | Key-value pairs for resource attributes (e.g. `deployment.environment=testing`). |
| `OTEL_SDK_DISABLED` | Set to `true` to disable all tracing in the process. |
| `OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT` | Controls prompt and response content capture. Set to `true`, `SPAN_ONLY`, or `SPAN_AND_EVENT` to capture content. |

> **Warning on Profile-Level Configuration:**
> Setting `OTEL_EXPORTER_OTLP_ENDPOINT` in your shell profile (such as `~/.bashrc` or `~/.zshrc`) enables tracing on every single Conductor run in that environment. This can add unnecessary execution overhead and send unwanted traces to your collector. It's usually better to set this variable only for active sessions or individual command runs.

### Service Name Precedence

Conductor uses `OTEL_SERVICE_NAME` when it is set; otherwise, the service name
is `"conductor"`.

### Docker Agent Tracing

The host and the agent runner are separate processes. Host `OTEL_*` variables
aren't automatically forwarded to the runner. Build a runner image from an
available published ref containing this implementation, as described in
[Building / Extending the Runner Image](providers/aca.md#building--extending-the-runner-image).
The Dockerfile's default pinned ref predates this implementation.

For example, after building and tagging that image as
`conductor-agent-runner:otel`, save the following as `environment.yaml`:

```yaml
default: docker-traced
profiles:
  docker-traced:
    backend: docker
    inherit_control_environment: false
    docker:
      image: alpine:3.20
      runner_image: conductor-agent-runner:otel
      extra_hosts:
        host.docker.internal: host-gateway
      env:
        OTEL_EXPORTER_OTLP_TRACES_ENDPOINT: "http://host.docker.internal:4318/v1/traces"
        OTEL_EXPORTER_OTLP_TRACES_PROTOCOL: "http/protobuf"
        OTEL_SERVICE_NAME: "conductor-runner"
```

Configure host tracing separately, then validate and run a workflow with a
`claude` or `openai` agent:

```bash
export OTEL_EXPORTER_OTLP_TRACES_ENDPOINT=http://127.0.0.1:4318/v1/traces
export OTEL_EXPORTER_OTLP_TRACES_PROTOCOL=http/protobuf
export OTEL_SERVICE_NAME=conductor-host
conductor validate workflow.yaml --environment environment.yaml
conductor run workflow.yaml --environment environment.yaml
```

Both URLs address the same OTLP/HTTP trace receiver from different network
namespaces. The receiver must listen on an interface reachable from the
container, and the Docker daemon must support the `host-gateway` mapping.
Adjust the addresses and port to your collector and Docker network. A
trace-specific HTTP endpoint is used as written; when using the general HTTP
endpoint instead, Conductor appends `/v1/traces`.

`docker.env` contains non-secret literal strings, not secret references or
environment-variable expansions. Values are intentionally recorded in the
run manifest and checkpoints and affect their digests. Don't put credentials
there. Use [scoped secret delivery](workflow-syntax.md#secret-bindings) for
supported consumers instead. The profile's `env` and `extra_hosts` also apply
to script containers and direct MCP containers; they don't change the Docker
CLI's own environment.

For an agent runner, the only allowed `OTEL_*` names in `docker.env` are:

- `OTEL_EXPORTER_OTLP_ENDPOINT` and `OTEL_EXPORTER_OTLP_TRACES_ENDPOINT`
- `OTEL_EXPORTER_OTLP_PROTOCOL` and `OTEL_EXPORTER_OTLP_TRACES_PROTOCOL`
- `OTEL_SERVICE_NAME` and `OTEL_SDK_DISABLED`

The runner supports `grpc` and `http/protobuf`. Header, resource-attribute,
content-capture, and other `OTEL_*` settings aren't supported in runner
`docker.env`. Endpoint URLs must not contain userinfo, a query, or a fragment.
Runner settings that collide with reserved runner or scoped-secret delivery
names are rejected. These runner restrictions don't ban other non-secret
`OTEL_*` literals for script and direct MCP containers.

Before applying explicit runner values, Conductor clears image-baked general
and trace-specific endpoints, protocols, headers, resource attributes, and
the current and legacy GenAI content-capture settings. Without an explicit
endpoint, it forces `OTEL_SDK_DISABLED=true`; with one, it defaults to `false`
unless explicitly set. It also forces `COPILOT_OTEL_ENABLED=false`. The runner
doesn't inherit the host control environment, even if the profile opts script
and direct MCP containers into inheritance.

When the host has an active sampled trace and a compatible runner advertises
`trace_context_v1`, native Pydantic AI spans from `claude` and `openai` can
join the host trace. Conductor selects native or fallback tool spans per tool
event. Docker Copilot uses the Conductor fallback, not native Copilot export.
A supported pre-trace v2 runner continues with fallback; after a successful
non-partial `claude` or `openai` invocation with host trace context, Conductor
warns once per run that the runner should be rebuilt. Older strict v2 images
that reject the current `agent.tools` request field aren't covered by that
fallback compatibility.

Export is best effort. If a collector becomes unavailable after native
instrumentation is selected, native spans can be lost; that failure doesn't
retroactively create fallback spans. On successful run finalization, an idle
runner gets `docker stop -t 5`, with a 10-second Docker CLI timeout, before
the existing removal attempt. After closing cached providers, the runner
allows up to three seconds for telemetry flush and shutdown. Provider closing
also consumes part of the five-second grace. Failed, cancelled, and forced
cleanup paths retain their existing behavior. These bounds don't guarantee
export or cleanup.

## Unified Traces

When native instrumentation is active, Conductor can join high-level
orchestration spans and provider spans in one trace tree. Docker has the
separate provider and compatibility limits described above.

### Parenting and Trace Structure

- **Orchestration Spans as Parents:** The high-level Conductor orchestration spans, such as `invoke_agent` and `execute_tool`, act as parent spans.
- **Provider Spans as Children:** Native provider spans, including LLM API calls and token counts, are nested directly under the corresponding Conductor spans. They share the same `trace_id` and trace context.
- **Correlation Identifier:** Conductor's own spans and native Pydantic AI spans (`claude`, `openai`) carry the workflow `run_id` as the `gen_ai.conversation.id` attribute. Native Copilot CLI spans do not receive that attribute — the Copilot configuration path never forwards it, and W3C trace-context propagation carries trace identity, not span attributes. Correlate Copilot spans by the shared `trace_id` and parent relationship instead.

This single-tree structure allows you to drill down from high-level agent routing directly into the underlying model requests and tools in a single visualization.

### Copilot Provider

For a local spawned `copilot` runtime, Conductor can capture native spans
directly from the Copilot CLI child process. The generated span hierarchy
follows the execution path from agent invocation to tool execution, nesting
`chat` and `execute_tool` directly inside the Conductor `invoke_agent` span.
Parenting uses W3C trace-context propagation over environment variables.
Docker runner Copilot instead uses Conductor tool-event fallback spans.

To capture native spans from the Copilot CLI, you must configure the exporter to use an HTTP-based OTLP protocol. Standard gRPC (the default protocol) is not supported by the Copilot CLI. Set `OTEL_EXPORTER_OTLP_PROTOCOL` to `http/protobuf` (recommended) or `http/json`. If you run with `grpc`, native Copilot spans are disabled, and Conductor logs a warning once per run. Conductor's own exporter treats any non-grpc value as HTTP protobuf, which matches what the Copilot CLI expects.

When content capture is enabled, `OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT` values of `SPAN_ONLY` and `SPAN_AND_EVENT` collapse to plain content capture in the Copilot CLI spans.

If you connect to an external runtime via `runtime_url`, the operator must instrument that runtime separately with `COPILOT_OTEL_ENABLED=true` and `OTEL_EXPORTER_OTLP_ENDPOINT` set in its environment. Conductor does not configure or export that external process's native spans; trace correlation and parenting depend on the runtime connection supporting W3C trace-context propagation.

### MCP Tool Spans

With tracing enabled, a direct `type: mcp` step creates an `execute_tool`
span. The MCP Python SDK v2 records the requests it sends underneath it,
including `MCP send tools/call <tool>`. The first call can also include
`initialize` and `tools/list`; a reused connection doesn't need to repeat
discovery. The client runs on the host even when the direct MCP server
runs in Docker.

For `claude` and `openai` agents, look for the MCP request under the
provider's tool span. Docker agents need a rebuilt runner with the SDK
upgrade and [runner tracing](#docker-agent-tracing) enabled. Calls managed
by an external CLI don't use Conductor's Python MCP client.

The SDK propagates trace context in request `_meta`. A server that extracts
that context and exports its own spans can join the same trace. Configuring
the client doesn't configure the server's exporter. Conductor clears ambient
OpenTelemetry baggage for these MCP requests without changing the caller's context.
Conductor's OTLP exporter keeps MCP client error codes and status but omits
peer error descriptions and diagnostic events, which may contain private data.

### Human-Gate Spans

When a workflow hits a human-in-the-loop gate, the active `invoke_agent` span for that gate agent ends immediately at presentation. Conductor then emits zero-duration event spans for `gate_presented` and `gate_resolved` to track the state transitions. This prevents the agent span from remaining active and showing a misleading duration while waiting for human input.

### Continue-as-New Runs

A workflow that routes to [`$continue`](workflow-syntax.md#continue-as-new) keeps one run, and one root workflow span, across every generation. The root span stays open until the run terminates, so for an indefinitely running workflow it may never end. Completed step spans are still exported as the run progresses. Spans are not yet segmented per generation.

## Privacy and Content Capture

Prompt and response capture is disabled by default, but exception messages can contain input or response values — a failed output validation, for example, can embed the rejected value in the error message recorded on the span. Treat traces as potentially sensitive even with content capture disabled.

Local native spans for Pydantic AI (Claude, OpenAI) and Copilot CLI also
exclude message content by default. For local debugging, set
`OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT` to `true`, `SPAN_ONLY`,
or `SPAN_AND_EVENT` to capture it. Docker runners don't accept this setting
in `docker.env` and clear its image-baked value.

Make sure your collector and its data retention policy comply with your security guidelines before enabling content capture.

> **Note on Event-Only Capture:** Pydantic AI does not support OTel event-based content capture. If you set the variable to `EVENT_ONLY`, the provider degrades to capturing no content for native spans.

## Experimental Conv Disclaimer

The attributes generated by Conductor tracing follow the experimental OpenTelemetry GenAI semantic conventions. These conventions are subject to change in future versions of the OpenTelemetry specification. Supplementary workflow metadata is exported using custom `conductor.*` attributes.
