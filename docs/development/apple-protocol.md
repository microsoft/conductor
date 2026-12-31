# Apple helper protocol

This is the private boundary between the Python provider and the signed Swift
helper. It is not an endpoint or a workflow configuration surface.

## When to read

Read this before changing either peer, the helper build, or the callback fixtures.

## Required invariants

Use UTF-8 NDJSON on stdio. One flat JSON object per line, at most 4 MiB
excluding the newline. Every frame has `v: 1`, a nonempty string `id` chosen
by the host, and `kind`. A request has exactly one terminal `result` or
`error` with the same ID. Reject a wrong version, wrong ID, unexpected kind,
invalid type, repeated callback ID, malformed frame or premature EOF. Never
forward the raw frame or stderr as a diagnostic. Retire the child on a
protocol failure. Never replay the interrupted operation.

| Host request | Additional fields | Additional `result` fields |
| --- | --- | --- |
| `describe` | None | `version` (Conductor build), `available`, `reason`, `variant`, `os`, `context_size` |
| `count_tokens` | Same inputs as generation | `tokens` (request including native framing) |
| `generate` | See below | `text` (string, JSON for structured output), `usage` |

Generation inputs: `session_id` (string), `repair` (boolean), `instructions`
and `prompt` (strings), `schema` (object or null), `tools` (array of
`{name, description, parameters}`), `temperature` (number or null),
`max_tokens`, `max_iterations` and `margin` (positive integers). A normal
generation creates a fresh session. A repair is confined to the same
invocation and disables all tools. Do not persist sessions across executions.
`usage` contains nonnegative `input_tokens` (including cache reads),
`output_tokens`, `cache_read_tokens` and nullable `last_call_input_tokens`.
Use a 512-token default answer reserve and a 128-token safety margin. Measure
tool definitions and results against the actual system model window.

While generating, Swift may send `tool_call` with the same request ID and
additional `call_id` (unique string), `name`, `arguments` (object) and
`round` (one-based integer). Python validates and dispatches the call and
replies with `tool_result` (`call_id`, `text`) or `tool_error` (`call_id`,
`code`, `message`; abort generation). `cancel` targets the outstanding request
ID even when a callback is suspended. A terminal `error` includes `code`
and `message`. Do not trust diagnostic content. Never pass transport settings,
credentials or executable paths in tool definitions.

## Change checklist

- Update fixtures and exercise both peers, including cancellation during a callback.
- Bump the protocol version for incompatible changes. Check the packaged build
  version before sending workflow data.

## Rationale and evidence

The provider registry caches instances and serializes creation, not execution.
An exclusive invocation lease keeps callback grants and repair history separate.
Swift calls the on-device system model only; Python owns every MCP connection.

## Related references

- [Provider contracts](providers.md)
- [MCP tool grants](../mcp-tools.md)
