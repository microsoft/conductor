# Execution Backends, Bundles, Runner Protocol and Secrets

How executable steps reach a runner backend (local subprocess, Docker, Kubernetes or ACA),
how a run's workspace leases and content-addressed bundle are prepared, the wire contract for
remote agent runtimes, and how environment-document secrets are resolved and redacted.
This is the canonical guide for secret resolution and redaction; the
[workflow engine](workflow-engine.md) guide links here.

## When to read

- Editing `src/conductor/execution/` (contract types, `LocalRunnerBackend`,
  `DockerRunnerBackend`, `docker_agent.py`, `docker_paths.py`, `agent_wire.py`),
  `src/conductor/executor/script.py` or `src/conductor/executor/agent.py`.
- Editing `src/conductor/engine/execution_resolution.py`, `src/conductor/engine/aca_execution.py`,
  `src/conductor/engine/run_manifest.py`, `src/conductor/engine/bundle_prep.py` or
  `src/conductor/engine/secrets.py`.
- Editing `src/conductor/bundle/`, `src/conductor/digest.py`, `src/conductor/runner/protocol.py`,
  `src/conductor/runner/bridge.py`, `src/conductor/aca_runner/server.py`,
  `src/conductor/redaction.py` or `src/conductor/config/environment.py`.
- Adding a sink that writes run data (events, checkpoints, logs, terminal records, diagnostics).

## Required invariants

### Execution seam (`src/conductor/execution/`)

- The package is stdlib-only (it may import only the stdlib and `conductor.execution.*`). Bundle
  materialization lives in `src/conductor/engine/bundle_prep.py` precisely so the seam stays
  transport-neutral.
- Command outcomes (`src/conductor/execution/types.py::CommandResult`) are data-shaped:
  `outcome="completed"` includes an `exit_code`, which may be non-zero, and `"timed_out"`
  denotes a timeout. Distinguish `command_not_found` and `start_failed` from
  `outcome_unknown` (the command may have run without a confirmed result).
  Cancellation is never an outcome: `asyncio.CancelledError` propagates
  after backend teardown.
- For legacy local commands and Docker CLI subprocesses, output is drained by a shielded
  `communicate()` task (`asyncio.wait_for(asyncio.shield(task), timeout)`). On timeout or
  outer cancellation, both paths MUST use `_kill_and_reap`. It kills the child, awaits the
  ongoing drain and a shielded `process.wait()`. Never cancel `communicate()` before `wait()`:
  this pauses pipe transports, so full buffers can block reaping even after the child dies.
- In these two subprocess paths, `_kill_and_reap` reports whether it absorbed a racing
  cancellation. The caller MUST re-raise it, including instead of returning `timed_out`.
  Never turn cancellation into a data-shaped outcome.
- For Docker CLI subprocesses on Windows only, `src/conductor/execution/docker.py::_kill_and_reap`
  first runs a best-effort `taskkill /PID <pid> /T /F`, bounded by
  `_WINDOWS_TREE_KILL_TIMEOUT_SECONDS`. A wrapper shim (`docker.cmd` via `cmd.exe`) can leave
  the workload in a grandchild holding the pipes open. The legacy local path has no tree kill.
  Managed retained local uses its [own controller and custody](#retained-local-backend);
  an unconfirmed release leaves the workspace in place.
- `ScriptExecutor` (`src/conductor/executor/script.py`) requires the backend's `batch` capability
  at construction and per call. It keeps `import os` / `import shutil` as patch anchors for
  legacy tests; do not remove them as unused.
- The `run_agent` seam on `RunnerBackend` (`src/conductor/execution/backend.py`) executes agent steps
  across backends using `AgentSpec` and `AgentResult` contract types (`src/conductor/execution/types.py`).
  Backends declare capability flags via `RunnerCapabilities.agent` and `RunnerCapabilities.interrupt`.
- The direct MCP seam uses `McpServerSpec` and `McpStdioTarget` from
  `src/conductor/execution/types.py`. Docker declares `mcp_stdio=True` and supplies an owned
  stdio target; local direct MCP keeps its existing engine path. ACA and Kubernetes refuse it.
  The execution package doesn't import the MCP SDK.
- `AgentExecutor` (`src/conductor/executor/agent.py`) calls the provider directly for ordinary
  local execution without a managed binding. Managed local uses `RunnerBackend.run_agent` with
  an in-process closure, while remote calls use the corresponding backend without one. Remote
  profiles reject dialog until evaluation and conversation turns have a backend contract.
- Wire serialization stays stdlib-only in `src/conductor/execution/agent_wire.py` (`agent_spec_to_wire_body`),
  unwrapping credentials only at transport.
- For Docker agent realms, `src/conductor/execution/docker_agent.py` streams execution over
  `src/conductor/runner/bridge.py` (`conductor.runner.bridge`) without host port exposure, while
  `src/conductor/execution/docker_paths.py` maps declared skill and plugin directories to staged
  `/workspace` locations.
- Verbose output goes through a neutral diagnostics callback; the seam never imports the CLI.

### Retained local backend

- `src/conductor/execution/local.py::LocalRunnerBackend` declares
  `retained_workspace=True`. A retained local binding is created only for an actual local
  script, agent, or direct MCP file consumer, not an unused profile or a technical lease.
- `src/conductor/execution/local_workspace.py` copies the complete bundle `tree/` into a writable
  `work/`, with the identity marker outside it. Never hardlink to the CAS or restage an attached
  tree. `src/conductor/engine/local_workspace.py::LocalWorkspacePathMapper` checks mapped
  directories against the live tree; don't rewrite ordinary argv, environment values, or prompts.
- `src/conductor/execution/local_process_scope.py::LocalProcessScopeController` seals admission
  and combines native process proof with owner joins. `unconfirmed` is terminal for the attempt:
  keep the workspace and fence attachment even if a quarantined owner finishes later. Preserve the
  original absolute cleanup deadline across force, joins, and cancellation.
- `LocalRunnerBackend.confirm_workspace_released(lease)` accepts the root's existing proof;
  `finalize_run` must receive the original backend-issued lease and may delete only a verified
  idle tree. See [local retained workspace design](../design/local-retained-workspace.md) for
  runtime ownership, platform restrictions, and the CLI/caller-loop distinction.
- `local_windows_launch.py` owns the shared managed Windows environment merge,
  declared-context resolution and limited batch encoder. Prepare the final
  script or facade HELLO launch off-loop before `on_dispatch` and `GO`, copying
  the existing `ProcessLaunchSpec` and preserving its other fields. Never
  resolve a managed Windows MCP target through the SDK's ambient resolver.
  Canonicalize only the actual SDK inherited-name subset and selector names;
  do not expand inheritance or grants.
- Known preparation refusals use `StartError`, not the cancellation-only
  `scope.rejected` flag. A real custodian must still prove empty/drained/DONE
  through `REJECTED`; undispatched input pumps must not start. Unexpected
  preparation exceptions must reach the owned infrastructure task, even though
  `_thread_call` only forwards a narrow set of I/O exceptions. Read resolved
  target metadata before consumption permits retirement.
- The Windows child revalidates encoding without another search. Native
  `CreateProcess` keeps `applicationName=None` and CRT arguments; automatic
  batch uses the declared interpreter and the fixed `/d /e:on /v:off /s /c`
  form. Keep suspended creation, non-breakaway Job assignment before resume,
  the three-handle stdio allowlist, raw EOF and the original deadline.
  `tests/test_execution/test_local_windows_launch.py` owns portable policy and
  mandatory Windows-native cases, including actual SDK peers and kernel
  observations. Windows-only skips on another OS are not native verification.

### Docker backend (`src/conductor/execution/docker.py::DockerRunnerBackend`)

- Uses the Docker CLI via subprocess, not an SDK, so the operator's context, credential helpers
  and remote `DOCKER_HOST` keep working. Requires Docker Engine 20.10+ (API 1.41).
- Each run gets one named volume `conductor-ws-<lease_id>`; script commands and direct MCP
  servers use it. Containers and volumes carry `io.conductor.*` ownership labels.
- The bundle is staged with `docker cp -a` under the scratch container's resolved `--user`
  (`_STAGING_COPY_MODE = "archive-to-container-user"`); plain `cp` left uid 65532 unable to
  write. Change this only with a new real-daemon spike.
- Finalization is fail-closed: only verified resources are deliberately removed, and
  unconfirmed cleanup produces a warning.
- During common cleanup, `begin_release` starts runner and staging shutdown independently.
  An unconfirmed registered resource release blocks the sweep. A failed container listing
  or an unconfirmed inspection or removal prevents volume removal; other candidates are
  still processed when one fails. Mixed managed-local/Docker volume removal also waits for
  confirmation that the local workspace has been released.
- Each Docker `WorkspaceLease` is tied to one issuance by object identity. After retention,
  reattachment can return an equal lease, but the old handle cannot act for the new attempt.
  `finalize_run` joins the first finalization rather than starting another sweep.
- Retained volumes use marker protocol v2: publish `.conductor-staged` with the bundle digest
  in a separate `docker cp` only after copying the tree. On attached leases, verify the volume
  identity and marker before execution; a missing or mismatched marker after prior execution
  must fail closed, never restage or replace the retained volume.
- Staging symlinks (`_copy_tree_preserving_symlinks`): a link escaping its declared root is an
  `ExecutionSpecError`. The directory bit comes from the lexically resolved target
  (`_resolve_symlink_within_root`), never by following the link, so a Linux-authored target stages
  verbatim on Windows; an unstat-able target is treated as a non-directory.
- Docker agent realms execute in lease-lived runner containers when `runner_image` is configured
  in `DockerProfileOptions` (`docker.runner_image`). Each active call owns a runner; idle runners
  can be reused, and cancellation retires only its runner. Script steps keep using `image`.
- Docker profile `env` and `extra_hosts` reach script, direct MCP, and agent containers. Script
  and direct MCP payloads apply optional host inheritance before profile and consumer values.
  Agent runners don't inherit the host environment; `_start_runner` clears the supported
  image-baked telemetry inputs and applies explicit runner settings, then runner-owned values.
  `docker.env` contains non-secret literals and is persisted in the manifest and checkpoint;
  enforce the existing scoped-secret collision and runner-name checks at validation and runtime.
- On successful finalization only, an idle completed runner uses `docker stop -t 5` with a
  10-second CLI timeout before the existing `rm -f`. Failed, busy, cancelled, and forced paths
  keep their existing retirement behavior. The runner closes cached providers before a
  three-second best-effort telemetry drain; neither bound changes cleanup confirmation.
- Direct Docker MCP uses `docker.image`, the shared container options, `docker create --interactive` followed by
  `docker start --attach --interactive <full-id>`,
  and the lease volume. Its rendered `runtime.working_dir` goes through `_map_working_dir`;
  the Docker CLI target sets `cwd=None` rather than using the mapped container path as a host
  cwd. A successful SDK connection is followed by target and volume ownership verification
  before pool publication or the first tool call.
- The engine's Docker MCP pool key includes server, profile, resolved execution, lease identity
  and incarnation, and mapped cwd. It serializes by server name and has a soft 16-entry
  threshold. Only a classified tool transport failure invalidates its entry; timeout, output
  validation, cancellation, and `is_error` don't themselves invalidate it or trigger a retry.
- Register each attempted remote stdio connection as a lease resource before SDK startup.
  The engine closes the client before releasing its target and finalizing that lease.
  Direct MCP uses ordinary workspace preparation, attachment, staging and retention.
  The common sweep retains the name-to-ID expectation until it is finished.
- Docker direct MCP resolves server environment entries and server-scoped secrets into a
  temporary env-file. The payload isn't added to Docker CLI argv or its environment. The CLI
  retains the operator's ambient Docker, SSH, proxy, credential-helper context, and any secret
  sources already present. Docker server stderr is suppressed, SDK transport logs are sanitized,
  and private failure diagnostics are metadata-only; successful result data isn't universally
  redacted.
- Path mapping in `src/conductor/execution/docker_paths.py` checks that host skill and plugin
  directories exist in the bundle manifest or additional roots, translating host paths to staged
  locations under `/workspace`. Unbundled dependencies raise actionable configuration errors.
- Runner communication uses `docker exec -i` running
  `src/conductor/runner/bridge.py` (`conductor.runner.bridge`), piping stdin and stdout to
  loopback (`127.0.0.1:8080`) without publishing a port. With Docker host networking,
  that loopback address is shared with the host; do not assume network isolation.
- Real-daemon tests are marked `docker_integration`
  (`tests/test_execution/test_docker_integration.py`) and excluded from `make test`; unit tests use
  `tests/test_execution/docker_fake.py`.

### Kubernetes batch scripts

- `src/conductor/execution/kubernetes.py::KubernetesRunnerBackend` declares `batch`,
  `shared_workspace` and `retained_workspace`. Reject agent steps, direct MCP and Kubernetes
  placement of the `workflow` step itself, even through defaults. A local `workflow` step can
  call a child whose scripts run on Kubernetes. Never fall back to local execution.
- Keep the environment's shared target in `RunSpec.kubernetes`. The manifest resolves each
  script's image, literal `env` and resource requests and limits into `KubernetesStepSpec`.
  Pass it as `CommandSpec.kubernetes`, not Docker's `execution`. The root and its children
  share one persistent volume claim (PVC) across Kubernetes profiles. Other backends share
  context JSON, not filesystem changes.
- On first use, share one preparation task per lease. A service Pod mounts the PVC at
  `/volume`. Stage the bundle's projected `tree` when present, otherwise the stored `tree`
  (`src/conductor/execution/workspace_transfer.py`). `src/conductor/runner/workspace.py`
  publishes the tree before the staging marker. Stage only a never-used workspace. Verify
  the directory and marker against `BundleRef.staging_digest` before reusing a published
  tree; never rehash user edits or retry a failed verification as a fresh upload.
- `src/conductor/execution/kubernetes_pod.py` limits both Pod types to Linux amd64/arm64.
  For `ReadWriteOnce`, require node affinity to the service Pod's node for the rest of the
  lease. `ReadWriteMany` omits this constraint. If the class is unspecified, omit
  `storageClassName` and allow a cluster-assigned default on attach.
- Each attempt gets its own Pod. The `runner_image` init container installs the executor
  into an `emptyDir` without mounting the PVC. The step container mounts the executor
  read-only and the PVC's `tree` at `/workspace`. The step image supplies the command and
  its dependencies, not the executor's Python. `src/conductor/execution/workspace_paths.py`
  resolves relative directories against the run base, while `workflow.dir` follows the
  declaring file, including in an OCI projection.
- Keep argv, environment overlays (including scoped secrets) and stdin in the exec stream,
  out of the Pod spec and exec URL. Never inherit the CLI environment. The batch protocol
  (`src/conductor/execution/script_stream.py`, `src/conductor/runner/script.py`) is separate
  from the agent bridge. Buffer and verify stdin before launch. Recheck admission before the
  request and again before the `G` grant. Record dispatch immediately before sending `G`;
  launch requires the grant and input EOF.
- Require a clean v5 exchange (`src/conductor/execution/kubernetes_stream.py`) **and** a
  verified child result (`Z`, including both output lengths and hashes). Outer `Success`
  alone is insufficient; a confirmed exit 3 remains routable as 3. Lost confirmation after
  dispatch without a proven launch refusal gives `outcome_unknown`, not partial output or
  an automatic retry. A command timeout includes preparation; `timed_out` requires a
  confirmed stop. The 300-second Pod readiness budget and 30-second control request limit
  do not bound the lifetime of a running command.
- `src/conductor/execution/kubernetes_workspace.py` treats a retained PVC name as a conflict
  check, not authority. Attach checks the idle PVC identity and all referencing Pods without
  writing. Activate with one JSON Patch testing UID, resourceVersion, prior owner and idle
  state, then check consumers again. Never take over by age. Stop Pods by UID and wait for
  disappearance after DELETE. Unconfirmed writes or stops block release but do not change
  a confirmed exit code. With no consumers, conditionally return the PVC to idle or delete
  it with UID and resourceVersion preconditions and wait for absence.
  See [CLI recovery](cli-and-runs.md#kubernetes-validation-and-recovery).

### Resolver session and leases (`src/conductor/engine/execution_resolution.py`)

- `ExecutionResolverSession` owns run-shared backend instances (`BACKEND_FACTORIES`: `local`,
  `docker`, `kubernetes` and lazy-importing `aca`) and one workspace lease per distinct backend;
  `ExecutionResolver` is the per-engine view (root and each sub-workflow).
- `BACKEND_CAPABILITY_PROVIDERS` exposes static capability descriptors without eagerly importing
  optional cloud or HTTP SDKs.
- `AcaRunnerBackend` (`src/conductor/engine/aca_execution.py`) implements `RunnerBackend` for Azure
  Container Apps dynamic sessions, managing lease-owned salt, slot reservation, and gateway transport
  shared with the legacy compatibility facade.
- Only the root engine prepares leases (in `run()` / `resume()`, mirroring the root-only periodic
  checkpoint gate) and finalizes them in the matching `finally` with
  `succeeded`/`failed`/`cancelled`.
- `ensure_backends` lazily creates a backend first seen in a child workflow and leases it against
  the root run spec, under one lock spanning construction, defensive bundle materialization and
  `prepare_run`, so concurrent for-each children cannot duplicate side effects.
- `finalize_leases` detaches leases from session state BEFORE cleanup (a repeated `run()` must
  prepare fresh leases, never reuse finalized ones). Legacy cleanup shields and attempts each
  backend once, logging failures without masking the run outcome. Managed local cleanup uses the
  shared bounded root barrier; unconfirmed cleanup is surfaced and retains the tree.
- On the coordinated path, `begin_teardown` starts Docker and Kubernetes shutdown and
  resource closures in parallel, preserving SDK then target order for each MCP. The sequential
  path starts their finalizers before awaiting other backends. The existing coordinated
  cleanup deadline doesn't bound the time before cleanup starts, file-lock acquisition,
  or the full CLI exit.
- Retained workspace policy is passed only to backends declaring `retained_workspace`; technical
  local leases in Docker-backed runs must receive `workspace_persistence=None` in both
  `prepare_leases` and `ensure_backends`. On resume, retained identities go through
  `attach_run`, never a fresh `prepare_run` for the same backend.
- Agent dispatch, including grading and retries, records a retained backend through
  `run_agent(on_dispatch=...)` after staging and handshake, immediately before the
  execute bridge starts. A checkpoint must retain that history even when the agent
  fails, so resume refuses a missing staging marker instead of overwriting its workspace.
- `src/conductor/engine/workspace_claim.py::WorkspaceClaim` fences concurrent resume on the
  local machine. Its advisory lock serializes acquisition and token-checked release; Windows
  locking covers the same fixed one-byte range on both operations.
- At handoff, `_LeaseGeneration` revokes admission and holds or attempts to acquire a claim
  while sent Docker workspace writes lack a confirmable CLI response. A late read doesn't
  authorize another sweep, and a sent write can't be recalled. A lost response keeps an
  established claim held while the owner's PID is live; a claim write failure requires manual
  verification. The protection boundary and operator actions are described in the
  [workspace lifecycle](../design/workspace-lifecycle.md#claim-fencing).
- An injected `(secret_cache, redactor)` pair must belong together (the cache's redactor); a
  mismatched pair is rejected at construction.

### Run manifest and bundle preparation

- `src/conductor/engine/run_manifest.py::compile_run_manifest` pins every executable step of the
  root config against the environment document into a `ResolvedRunManifest`: the run's audit
  record, run-invariant and byte-deterministic. Step placement is recorded in `ResolvedStepProfile`
  with `realm_image` and `inner_provider` for remote agent steps. In-memory aids are `exclude=True`
  so the dump stays byte-identical.
- Capability checks fail fast during compilation: `_require_script_backend_capability` verifies
  the `batch` capability for script steps. `_require_agent_backend_capability` verifies the
  `agent` capability, checks supported inner providers for remote realms (`copilot`, `openai`,
  `claude`), requires `docker.runner_image` on Docker agent profiles, and validates ACA constraints
  (rejects `sandbox.identifier_scope` on steps, rejects skills/plugins/discovery since ACA sandboxes
  cannot read host paths). `_require_mcp_backend_capability` preserves the local path and
  requires `mcp_stdio` on other backends for direct MCP steps.
- `script_step_backends` restricts mixed-backend script warnings to actual script steps.
- For non-OCI sources, `src/conductor/engine/bundle_prep.py::prepare_run_bundle` uses
  `BACKEND_CAPABILITY_PROVIDERS` to identify non-local backends declaring `shared_workspace`.
  An available profile alone doesn't require a bundle. Check resolved root placements and
  statically known children before execution. Local needs a bundle only for retained script,
  agent or direct MCP steps, not for the workflow step that invokes a child. For standalone
  OCI sources, it reuses the verified bundle regardless of local retention.
- Reuse a collected `RunPreflight` and its nodes rather than scanning or collecting again.
  Otherwise, when root placements don't settle the question, `scan_subworkflow_bundle_usage`
  scans offline. An unresolved child triggers full collection so the failure is reported.
  For a late discovery, `ensure_backends` applies `requires_remote_bundle` to the live backend
  and materializes only a missing bundle under the generation lock. Bundle-backed steps need
  a workflow file on disk. Retained resume verifies and attaches the recorded incarnation;
  it doesn't seed a fresh tree over retained files.

### Bundles (`src/conductor/bundle/`)

- Content zone vs provenance: `compute_bundle_digest` covers only version, sorted entries and the
  skills/plugins topologies. Git, registry and plugin provenance and environment links live only
  in the ephemeral `BundleDescriptor`, which is never stored or passed to `publish_bundle`.
  Identical content MUST digest identically regardless of commit, time or machine.
- `src/conductor/bundle/collector.py::collect_bundle` gathers the include graph, Jinja2
  `{% include %}` closures, local and registry sub-workflows, skills, plugins and declared assets
  within authorized roots (`workflow.bundle.additional_roots`). Caps: `MAX_BUNDLE_ENTRIES`
  (10,000) and `MAX_BUNDLE_BYTES` (512 MiB). Failures are typed `BundleError` subclasses
  (`src/conductor/bundle/errors.py`: dynamic template, root escape, symlink escape, caps, cycle,
  unfetched). `conductor validate --environment` calls it with `allow_network=False`.
- Store publication (`src/conductor/bundle/store.py::publish_bundle`) holds a cross-process
  per-digest lock across validation, repair and publication; stages the tree, writes the
  deterministic `bundle.tar.gz`, writes `bundle.json` LAST inside staging as the readiness
  sentinel, then atomically renames into `sha256-<hex>/` (hyphen, not colon, for Windows). Reuse
  is a parse-only sentinel digest check; an invalid directory is warned about, quarantined and
  rebuilt; a lost publish race keeps the valid winner.
- `src/conductor/bundle/archive.py::write_bundle_archive` is byte-reproducible: POSIX-sorted
  members, `uid=gid=0`, empty owner names, `mtime=0` in tar and gzip, modes from the manifest's
  executable set (`tests/test_bundle/test_archive.py::TestDeterminism`).
- `src/conductor/digest.py::canonical_json_digest` (sorted keys, compact separators,
  `ensure_ascii=True`, `sha256:` prefix) is the only canonical digest; use it for environment,
  bundle and manifest digests, never a local variant.
- `src/conductor/cli/bundle.py` imports `conductor.bundle` lazily inside the command; see
  [CLI and runs](cli-and-runs.md).

### Runner wire protocol (`src/conductor/runner/protocol.py`)

- This is the serialized wire contract between the CLI host and a remote agent runtime (protocol version 2,
  `RUNNER_PROTOCOL_VERSION = 2`) that deploys independently; `conductor.execution` is the in-process seam.
  Do not merge them.
- Request-side models (`RunnerAgentRequest`, `RunnerAgentPayload`) are `extra="forbid"`;
  response-side models (`RunnerEventFrame`, `RunnerAgentResult`, `RunnerErrorData`,
  `RunnerHealthResponse`) are `extra="ignore"`. Evolution is additive only; bump
  `RUNNER_PROTOCOL_VERSION` only for an incompatible change.
- Wire v2 adds `execution_id`, `env_overlay`, `skill_directories`, and `custom_agents` to request payloads.
  `RunnerAgentPayload.tools` preserves the declared agent list separately from the resolved
  `RunnerAgentRequest.tools` allowlist: explicit `tools: []` must never become `None` and widen
  to the inner provider's default catalog. Protocol v1 cannot represent that distinction, so
  `agent_spec_to_wire_body` rejects an explicitly empty declared list instead of sending it.
  Current v2 hosts include `agent.tools` in every request, including `null` when omitted;
  older strict v2 images reject that field with HTTP 422 even when the workflow does not
  declare `tools: []`. Host upgrades therefore require matching rebuilt Docker and ACA
  runner images, although the protocol remains v2.
- Optional fields added within v2 are negotiated by `/health` `features`, not by a protocol bump,
  and are omitted from the body when unset so older strict runners still accept tier-free
  requests. `agent.fusion_tier` / `agent.auto_tier` (Copilot routing preferences, resolved on the
  host from the agent and runtime defaults) follow this rule: `agent_spec_to_wire_body` and
  `request_to_wire_body` send them only when set, protocol v1 refuses them, and the runner
  advertises `copilot_model_routing` (`conductor.execution.agent_wire.RUNNER_ROUTING_FEATURE`).
  `DockerRunnerBackend._execute_agent` and `AcaRunnerBackend.run_agent` (profile and legacy, which
  pre-flights `/health` only when a tier is present) refuse a tier-bearing request to a runner
  without the feature, with a rebuild instruction, before dispatch. The runner rejects a tier for
  a non-Copilot inner provider, BYOK `inner_provider_settings.base_url`, or an incompatible model
  with HTTP 400 before streaming.
  The `/interrupt` endpoint targets specific invocations by `execution_id` without restarting the runner.
- Docker sends optional `trace_context` only with the `trace_context_v1` feature and an available
  host parent. It carries `traceparent`, optional `tracestate`, and `run_id`; ACA request bodies
  remain unchanged. Supported pre-trace v2 runners retain tool-event fallback, while images that
  already reject `agent.tools` are outside that compatibility boundary.
- The Docker interrupt bridge exits 0 for an accepted signal and 3 for HTTP 409;
  other failures remain errors. The host uses these machine outcomes, not stderr
  text, and observes delivery plus one absolute drain deadline through stdout EOF,
  process exit, and stderr completion. Terminal receipt stops new interrupts but
  does not discard an already in-flight delivery outcome.
- Credentials in `inner_provider_settings` are `SecretStr` everywhere except
  `request_to_wire_body`, the one place plaintext is produced.
- In-container execution uses `src/conductor/runner/bridge.py` over `docker exec -i`,
  piping stdin/stdout to the runner loopback address for health checks, targeted interrupts,
  and streaming without a published port. Under `network: host`, that loopback address is
  shared with the host and reachable by other host processes.
- `src/conductor/aca_runner/server.py` is the in-container HTTP runner server. It exposes `GET /health` with
  protocol version advertisement, `POST /execute` streaming NDJSON event frames, and `POST /interrupt` for
  targeted mid-turn pause. It includes a multi-provider factory (`copilot`, `openai`, `claude`), pre-flight
  stdio binary checks (`_check_stdio_binaries`), and per-call `env_overlay` injection applied solely to
  stdio MCP child process spawn environments without leaking into `os.environ`.
- `src/conductor/runner/__init__.py` re-exports nothing; imports go via `from conductor.runner.protocol import ...`.

### Environment documents and secrets

- `src/conductor/config/environment.py`: project documents at `.conductor/environments/<name>.yaml`
  on any ancestor up to the git root, then `$CONDUCTOR_HOME/environments/<name>.yaml`.
  Whole-document shadowing, first match wins: NO merge and NO inheritance. Documents are plain
  YAML with NO environment-variable expansion; secrets are typed references, never values. Import performs no
  I/O.
- Profile definition: `ProfileDefinition` defines `backend`, optional `inherit_control_environment`,
  `docker` (`DockerProfileOptions`), `kubernetes` (`KubernetesProfileOptions`) and
  `aca` (`AcaProfileOptions`). `DockerProfileOptions` accepts
  `image`, optional `runner_image`, `env`, `extra_hosts`, and the documented container options.
- A top-level `kubernetes` block (`KubernetesTarget`) is required exactly when Kubernetes
  profiles exist. Omit absent Kubernetes blocks from serialized documents and manifests
  to preserve existing digests.
- The environment digest pops `None` optional fields (`secrets`, per-profile
  `inherit_control_environment`, `docker`, `runner_image` under docker, `aca`, and unset Docker
  `env`/`extra_hosts`) so adding an optional field never changes existing digests. Do the same for
  any new optional field.
- `src/conductor/engine/secrets.py::SecretValueCache` is the only run-scoped secret state. It
  enforces each binding's `allow` consumer-class policy on EVERY resolve, including cache hits,
  and registers every value into the run's `RunRedactor`. Errors name the reference, source
  variable and consumer, never the value.
- Remote secrets: agent-scope secrets deliver to remote realms via per-call `env_overlay` for stdio MCP tool
  processes. Names in `RESERVED_AGENT_ENV_NAMES` (`base_url`, `api_key`, `bearer_token`, `github_token`,
  `OPENAI_API_KEY`, `ANTHROPIC_API_KEY`, etc.) are rejected by `agent_secret_name_error` to keep MCP delivery
  disjoint from provider credentials. Local agents reject agent-scope secret delivery (`LOCAL_AGENT_SCOPE_ERROR`)
  because local runtimes inherit the control environment.
- `SecretUseIndex` / `index_config` store references and delivery targets only, never plaintext;
  each engine (root and child) gets its own immutable index over one shared cache.
- Static checks (scope placement, delivery transport, collisions, `allow` policies) live in
  `src/conductor/config/validator.py::_validate_secret_references`; backend profile checks
  (capability checks, Docker agent steps without `runner_image`, provider cross-checks allowing copilot,
  openai, and claude on remote realms, reserved environment names, mixed backends, multi-user staging,
  `inherit_control_environment`, `read_only` without tmpfs, `network: host`) in
  `src/conductor/config/validator.py::_validate_backend_profiles`. Because `conductor run` skips the
  validator, the manifest and cache re-check what they depend on.

### Redaction

- `src/conductor/redaction.py::RunRedactor` scrubs recursively without mutating its input
  (str, bytes, dict, list, tuple), replacing exact string and UTF-8 byte matches longest-first
  with `REDACTED_MARKER`. Transformed values (base64, split, hashed) are out of scope. It is
  single-loop, unlocked.
- `AgentSpec.env_overlay` carries plaintext with `repr=False` until transport; the wire
  request wraps overlay and inner-provider credential values in `SecretStr`, and
  `request_to_wire_body` unwraps them only for transmission. Never log either payload.
- Redaction happens before sinks: `src/conductor/events.py::WorkflowEventEmitter.set_redactor`
  scrubs event data before dispatch; checkpoints scrub values but never rename
  `_CHECKPOINT_PROTOCOL_KEYS` (see [workflow engine](workflow-engine.md)).
- The CLI owns the run pair: `src/conductor/cli/run.py::_prepare_run_secrets` creates cache and
  redactor, attaches the redactor to the emitter and indexes the root config before input
  display, MCP construction, guidance, seeding and direct JSONL writes, so a bad reference fails
  early. Results and caught exceptions are scrubbed at the CLI boundary
  (`_scrub_exception_fields`, `_scrub_workflow_terminated`). The context redactor is reset (token
  discipline, never `set_current(None)`) only after final sinks drain.
- Any new sink that writes run data MUST scrub through the current redactor.

## Change checklist

- [ ] No non-stdlib import added to `src/conductor/execution/`.
- [ ] New backend: data-shaped outcomes, cancellation propagated after kill + reap, fail-closed
      finalize, registered in `BACKEND_FACTORIES`, contract tests in `tests/test_execution/`.
- [ ] Agent realm backend implements `run_agent` seam using `AgentSpec` and `AgentResult`,
      declaring `agent` and `interrupt` capability flags.
- [ ] Docker runner changes keep bridge isolation without exposing host ports.
- [ ] Kill/teardown changes keep the shielded drain and absorbed-cancellation re-raise.
- [ ] Bundle content changes keep provenance out of the digest; determinism tests still pass.
- [ ] Store changes keep lock, sentinel-last and atomic rename ordering.
- [ ] Protocol change is additive and keeps request `forbid` / response `ignore`.
- [ ] New optional request field is omitted when unset and gated on a `/health` feature
      advertisement in both the Docker and ACA backends.
- [ ] Targeted interrupt uses execution ID routing over `/interrupt`.
- [ ] Remote agent secrets enforce reserved name checks and deliver via `env_overlay` to stdio MCP tools only.
- [ ] New optional environment field is popped from the digest when `None`.
- [ ] New sink or serialized artifact scrubs through the run redactor; no secret in messages.
- [ ] Run `uv run --locked --extra kubernetes --extra telemetry pytest -p no:cacheprovider
      -m "not docker_integration and not kubernetes_integration"
      tests/test_execution tests/test_bundle tests/test_runner tests/test_aca_runner` plus
      `tests/test_redaction.py`, `tests/test_engine/test_secrets_resolver.py`, and
      `tests/test_engine/test_aca_execution.py`.

## Rationale and evidence

**Shielded drain and kill-and-reap.** Cancelling `communicate()` paused the pipe transports and a
bare kill + `wait()` wedged behind full buffers even after the child died (observed on the
Windows CI fleet, PR #541 review). On Windows the `docker.cmd` shim kept grandchild pipe handles
open, which showed up as 30-second `timed_out` results. Tests:
`tests/test_execution/test_local_backend.py`, `tests/test_execution/test_docker_backend.py`.

**Data-shaped outcomes.** Routing on exit codes requires a non-zero exit to be ordinary data,
while a cancelled run must never look like a completed step.

**Kubernetes regressions.** Keep child status independent of transport status
(`tests/test_runner/test_script.py`, `tests/test_execution/test_script_stream.py`,
`tests/test_execution/test_kubernetes_stream.py`). Check publication in
`tests/test_runner/test_workspace.py`, Pod shape in `tests/test_execution/test_kubernetes_pod.py`
and ownership and cancellation in `tests/test_execution/test_kubernetes_backend.py` and
`tests/test_execution/test_kubernetes_lifecycle.py`. See [kind tests](testing.md#kubernetes-tests).

**Agent realm seam.** Managed local and remote invocations use `run_agent`; ordinary local
calls the provider directly. Manifest compilation validates backend capabilities before run
start. Tests:
`tests/test_execution/test_agent_realm_parity.py`, `tests/test_execution/test_docker_agent_realm.py`.

**In-container runner bridge.** Running `conductor.runner.bridge` over `docker exec -i`
communicates with the runner loopback address without exposing container ports to the host network.
Tests: `tests/test_execution/test_runner_bridge.py`.

**Targeted interrupts and wire v2.** Wire protocol version 2 includes `execution_id` so the host
can pause specific executions via `/interrupt` without terminating the container. Tests:
`tests/test_runner/test_protocol.py`, `tests/test_aca_runner/test_server.py`.

**Disjoint MCP secret delivery.** Disallowing provider credential names in `delivery.env`
prevents agent-scope MCP secrets from clashing with provider credentials delivered to remote
runners. Tests: `tests/test_engine/test_agent_realm_mcp_secrets.py`,
`tests/test_engine/test_agent_realm_validation.py`.

**Lease detachment.** Detaching before cleanup prevents a reused engine from finalizing or
reusing a dead handle; shielding finalize keeps a racing cancellation from leaking containers or
volumes. Tests: `tests/test_execution/test_resolver.py`,
`tests/test_execution/test_engine_integration.py`.

**Fail-closed Docker cleanup.** Removing by label alone could delete another run's or a user's
resources. Direct MCP targets require ownership and immutable-ID proof. Unconfirmed
owner cleanup blocks workspace removal rather than suggesting a broad deletion command.

**Content zone (#527).** Keeping provenance out of the digest makes cache reuse depend only on
content. Writing the sentinel last and renaming atomically means a reader that sees
`bundle.json` can trust the whole directory (same convention as plugin fetch). Tests:
`tests/test_bundle/test_model.py`, `tests/test_bundle/test_store.py`,
`tests/test_bundle/test_collector.py`.

**Protocol strictness.** A strict request side stops a sender smuggling undeclared fields; a
lenient response side lets an older host read a newer runner. `SecretStr` until the wire step
keeps credentials out of reprs and logs (`tests/test_runner/test_protocol.py`).

**No environment-variable expansion and no merging in environment documents.** Expanding host variables or merging
partial documents would reintroduce exactly the machine-dependent ambient state environment
documents exist to make explicit.

**Allow policy on every resolve.** Checking only on first resolution would let a cached value
reach a consumer class its binding forbids (`tests/test_engine/test_secrets_resolver.py`,
`tests/test_engine/test_secrets_wiring.py`, `tests/test_redaction.py`,
`tests/test_engine/test_checkpoint_redaction.py`).

## Related references

- [Docker backend design](../design/docker-backend.md)
- [Agent realms design](../design/agent-realms.md)
- [Run bundle design](../design/run-bundle.md)
- [Runner protocol design](../design/runner-protocol.md)
- [Secret bindings design](../design/secret-bindings.md)
- [ACA provider docs](../providers/aca.md)
- [Workflow syntax: execution profiles](../workflow-syntax.md#execution-profiles),
  [secret bindings](../workflow-syntax.md#secret-bindings)
- [CLI reference: conductor bundle build](../cli-reference.md#conductor-bundle-build)
- [Workflow engine](workflow-engine.md), [CLI and runs](cli-and-runs.md),
  [providers](providers.md) (ACA runner), [testing](testing.md)
