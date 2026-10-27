**Experimental Agency providers**: opt into local `agency-cli` agent steps
or authenticated `agency-api` v2 remote jobs. Both preserve Conductor routing
and gates, validate declared output, enforce supported controls, and bound
execution. Remote jobs check semantic outcomes, confirm cancellation and
record known or ambiguous submissions to avoid blind duplicate POSTs.
Local CLI sessions load workflow MCP servers from private per-call config
files, preserving server filters and exact agent tool allowlists without
changing persistent configuration. CLI calls default to Autopilot and Allow
All (automatic tool, path and URL approval); trusted workflows can opt out
with `autopilot: false` and `allow_all: false`. Conductor human gates and
MCP suppression remain enforced. Workflow definitions can select continuation
and AI-credit limits and allowlisted Copilot startup arguments; omitted
optional limits and arguments add no flags.
Prompts use native Copilot passthrough to avoid Agency's implicit autopilot.
Private output captures avoid Windows inherited-pipe hangs. API settings are
revalidated and snapshotted, credential validation is bounded, and completion
callback failures retain remote job IDs instead of duplicating submissions.
CLI callback errors remain unchanged, and failed cleanup retains owned
processes for a later close attempt.
Optional `agency_cli.log_dir: "${CONDUCTOR_EVENT_LOG_DIR}"` retains unique
agent/UUID paired raw stdout/stderr binary captures on every outcome, readable
during execution. Environment references resolve at execution and checkpoint
resume; missing/empty variables and invalid/unwritable paths fail explicitly.
Paths are logged without raw contents or argv; omitted directories preserve
temporary captures. Sensitive capture retention remains operator-managed.
Nested CLI calls discard the inherited Agency session ID so independent
steps do not resume the parent's conversation; policy and credentials remain
unchanged.
Native JSONL output preserves confirmed autopilot completion summaries even
when plain stdout is empty, and rejects malformed or incomplete completion
records instead of treating them as successful responses.
Oversized Windows prompts use bounded UTF-8 stdin without changing permissions
or truncating instructions. Explicit checkpoint and event-log directory
environment variables isolate artifacts for hosted workflow jobs.
Remote API calls preserve organization-prefixed job IDs for monitoring,
cancellation and checkpoint reattachment, with path-safe validation instead
of incorrectly requiring a bare UUID.
