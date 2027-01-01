# CLI and Run Lifecycle

How the Typer CLI is organized, how `run` and `resume` stay in parity, how a `--web-bg` launch
is gated and torn down, how every run is made discoverable (run records, terminal records,
legacy PID files, self-exclusion, retention), and how registry snapshots outlive the runs that
use them. Also covers the small leaf modules the run path depends on
(`src/conductor/run_id.py`, `src/conductor/rundir.py`, `src/conductor/install_hint.py`,
`src/conductor/settings.py`) and `conductor update`.

## When to read

- Editing anything under `src/conductor/cli/` (new command, new flag, help panels, aliases).
- Adding a flag to `conductor run` or `conductor resume`, or touching `run_workflow_async` /
  `resume_workflow_async` in `src/conductor/cli/run.py`.
- Changing `--web-bg` launch, readiness, or termination in `src/conductor/cli/bg_runner.py`.
- Changing run records, terminal records, `conductor stop` / `status` / `fleet list` scope, or
  event-log retention (`src/conductor/fleet/records.py`, `src/conductor/fleet/retention.py`).
- Changing the run-id format, the runs directory, install hints, or `~/.conductor/config.toml`.
- Changing `conductor registry update` or anything that removes registry cache entries
  (`src/conductor/registry/cache.py`).
- Debugging a background launch that failed or a run that is not discoverable (start with
  [debugging background launches](../cli-reference.md#debugging-background-launches)).

## Required invariants

### CLI organization and import cost

- Hot-path verbs stay flat (`run`, `resume`, `validate`, `show`, `stop`, `status`, `replay`,
  `update`, `doctor`, `guide`); the long tail lives in noun sub-apps registered with
  `app.add_typer(...)` (`registry`, `plugin`, `mcp`, `checkpoint`, `gate`, `bundle`, `fleet`,
  `service`).
  Group placement in root `--help` uses `rich_help_panel=`; panel order is the first-occurrence
  order of commands. Pinned by `tests/test_cli/test_help_panels.py`.
- Sub-apps without a bare-invocation default use `no_args_is_help=True`. The ONE deliberate
  exception is `fleet` (`src/conductor/cli/fleet.py`): `invoke_without_command=True`, because bare
  `conductor fleet` launches the TUI. NEVER "fix" it to match the others.
- The flat `checkpoints` and `gate-respond` commands are hidden deprecated aliases that print a
  stderr deprecation warning and forward to `checkpoint list` / `gate respond` through a shared
  impl (`src/conductor/cli/checkpoint.py::_list_checkpoints_impl`,
  `src/conductor/cli/gate.py::_gate_respond_impl`) (#275). User-facing list:
  [deprecated aliases](../cli-reference.md#deprecated-command-aliases).
- `src/conductor/cli/app.py` imports every `cli/*.py` sub-app module on every invocation. Any heavy
  dependency of a sub-app MUST be imported lazily inside the command body:
  `src/conductor/cli/mcp.py::serve` (the `mcp` SDK and `psutil`, because
  `conductor.mcp.__init__` eagerly imports the SDK) and `src/conductor/cli/bundle.py`
  (`conductor.bundle.*`, which pulls in Jinja2 and the plugin/skill registries). Type-only imports
  go under `TYPE_CHECKING`. Pinned by
  `tests/test_cli/test_mcp_serve.py::TestLazyImportBoundary`.
- `fleet` checks `TEXTUAL_AVAILABLE` only in the bare-invocation callback and prints
  `src/conductor/install_hint.py::install_command` with `soft_wrap=True`; NEVER hardcode
  `pip install 'conductor-cli[tui]'` (#441). Pinned by `tests/test_cli/test_fleet_optional_dep.py`.
- `plugin` has `list` and `fetch` and deliberately no `update`: a floating ref self-updates, a
  pinned one must not. `fetch` being its own verb is what keeps `conductor validate` offline.
  See [plugins and skills](plugins-and-skills.md).
- `conductor doctor` (`src/conductor/cli/doctor.py`) is presentation only; diagnostics live in
  `src/conductor/providers/diagnostics.py`.
- Read-only commands MUST NOT prune. `conductor status` reads with
  `src/conductor/fleet/records.py::scan_run_records` (never `read_run_records`, which deletes stale
  and corrupt files as it reads). Pinned by `tests/test_cli/test_status.py::TestStatusNeverStops`.
- `conductor status` and `conductor fleet list` also list recently completed runs from terminal
  records (R1). `--live` MUST restore the exact pre-change scope; `status --json` keeps the
  `running` array byte-compatible and adds a sibling `completed` array, which `--live` omits.
  Pinned by `tests/test_cli/test_status.py::TestStatusJsonCompletedRuns` and
  `tests/test_cli/test_fleet_list.py::TestFleetListCompletedRuns`.
- `conductor gate respond`, `conductor guide`, and the graceful rung of `conductor stop` resolve
  the dashboard token only through `src/conductor/web/auth.py::resolve_cli_token`
  (`--token` > `CONDUCTOR_GATE_TOKEN` > token file). See [dashboard](dashboard.md).
- Live-run discovery MUST use run records (`src/conductor/fleet/records.py::scan_run_records`
  for read-only callers). Do not copy `src/conductor/cli/guide.py::guide_impl`'s port
  auto-discovery: it still calls the legacy `src/conductor/cli/pid.py::scan_pid_files`, which
  sees only pre-upgrade `.pid` files, so it cannot find a current run (known gap; its tests mock
  `scan_pid_files`).
- All console output follows [console output](console-output.md) (`make_console`, `styled`).

### Run / resume parity

`run` and `resume` MUST accept the same flag wherever it is meaningful for a resumed run. When you
add a flag to `run`, add it to `resume` unless one of the documented exclusions applies.

| Flag | `run` | `resume` | Note |
|------|-------|----------|------|
| `--provider` / `-p` | yes | yes | runtime provider override |
| `--metadata` / `-m` | yes | yes | merged over YAML metadata |
| `--skip-gates` | yes | yes | auto-select first gate option |
| `--gates` | yes | yes | `wait`/`skip`/`fail`; conflicts with `--skip-gates` unless `skip` |
| `--exit-on-completion` | yes | yes | skip the post-execution dashboard wait |
| `--log-file` / `-l` | yes | yes | `auto` or explicit path |
| `--no-interactive` | yes | yes | disables Esc/Ctrl+G listener |
| `--web`, `--web-port`, `--web-bg` | yes | yes | dashboard and background launch |
| `--environment` | yes | yes | execution environment name or file |
| `--input` / `-i` | yes | no | inputs are restored from the checkpoint |
| `--workspace-instructions`, `--instructions`, `--print-loaded-instructions` | yes | no | the instructions preamble is persisted in the checkpoint |
| `--dry-run` | yes | no | resume executes from a saved point |
| `--input-json` (hidden) | yes | no | internal: background launcher round-trips typed inputs |
| `--guidance` | no | yes | resume-only (#400): no "mid-run" moment on a fresh run |
| `--from` | no | yes | explicit checkpoint file |

Implementation parity:

- `src/conductor/cli/run.py::run_workflow_async` and `::resume_workflow_async` MUST wire the same
  event emitter, `EventLogSubscriber`, `ConsoleEventSubscriber`, telemetry subscriber, and
  `WebDashboard` start/stop lifecycle, and construct `WorkflowEngine` with the same keyword set
  (today: `registry`, `skip_gates`, `workflow_path`, `interrupt_event`, `event_emitter`,
  `keyboard_listener`, `web_dashboard`, `instructions_preamble`, `plugin_marketplaces`,
  `execution_environment`, `secret_cache`, `redactor`, `run_context`, `run_id`, `log_file`,
  `dashboard_port`, `bg_mode`).
- Both paths MUST write the run's own record via
  `src/conductor/cli/run.py::_write_run_record_for_current_process`, write a terminal record via
  `::_write_terminal_record_for_current_process`, remove the live record in `finally` via
  `::_remove_run_record_for_current_process_safe`, run the retention sweep
  (`src/conductor/fleet/retention.py::maybe_prune_event_logs`), and prefetch plugin sources
  (`::_prefetch_plugin_sources`). Pinned by `tests/test_fleet/test_run_record_wiring.py`.
- Both paths call `src/conductor/cli/run.py::_prepare_run_secrets` early (before MCP servers are
  built or plugin sources fetched), scrub results and caught exceptions with the run redactor at
  the CLI boundary, and reset the context redactor only after the final sinks (terminal record,
  telemetry) drain. Secret semantics live in [execution backends](execution-backends.md).
  Pinned by `tests/test_cli/test_run_secrets_wiring.py`.
- Background forking lives in `src/conductor/cli/bg_runner.py`: `run --web-bg` calls
  `launch_background()` and `resume --web-bg` calls `launch_background_resume()`; both MUST forward
  equivalent options (including `--environment`, via `_extend_cmd_with_environment`). Neither
  writes a PID file: the detached child writes its own run record and the parent's
  `_finalize_background_launch` polls for it. Pinned by
  `tests/test_cli/test_bg_runner.py::TestLaunchedArgvIsAcceptedByTheChildCLI`.
- A resumed run reuses the checkpoint's `run_id` and appends to the original events JSONL when
  the checkpoint's `event_log_path` still exists
  (`src/conductor/engine/event_log.py::EventLogSubscriber`, `existing_path`/`existing_run_id`),
  so a multi-resume session has one continuous log and one `run_id`.
- Resume identity: a valid checkpoint `run_id` is kept even when the original log is missing or
  unwritable; only the log file is replaced (a new file under the same id). Log availability
  MUST NOT change a run's identity, because a continue-as-new run is one run across every
  generation and resume. `existing_run_id` wins over `CONDUCTOR_RUN_ID`, and
  `src/conductor/cli/bg_runner.py::_peek_resume_run_id` mirrors the rule.
- Continuation accounting: `resume_workflow_async` restores the checkpoint's generation and
  original inputs (`WorkflowContext.from_dict`) and calls `engine.restore_accounting(cp.accounting)`
  right after `set_context` / `set_limits`, BEFORE the dashboard is seeded or anything executes,
  so lifetime cost and budget-warning state never reset. Malformed restored state raises
  `CheckpointError`. For a continuation-enabled workflow, dashboard seeding replays only the
  checkpoint's generation up to the checkpoint timestamp
  (`replay_events_from_jsonl(..., generation=cp.generation, until_timestamp=...,
  checkpoint_path=cp.file_path)`). Only the root boundary marker naming that exact checkpoint
  may bypass the timestamp cutoff, not other markers of the same generation. After historical
  reconstruction, seed checkpoint lifetime totals through `dashboard.seed_accounting` before
  live delivery; replace accounting without clearing topology or counting replayed completions
  twice. Apply new `--guidance` after replay and accounting seeding, exactly once, before
  `dashboard.start()`. See [dashboard](dashboard.md).
- Dashboard seeding and replay filtering on resume are specified in [dashboard](dashboard.md).
- Both synchronous paths use `src/conductor/cli/async_runner.py::run_owned`. When managed cleanup
  is quarantined, one additional 30-second episode covers remaining tasks, async generators, and
  default executor shutdown together. Don't turn it into a per-resource timeout or claim that loop
  close proves native release. Direct engine callers keep ownership of their own loop and foreign
  tasks. The bounds assume a responsive loop; they don't guarantee interpreter exit.
  See [local retained workspace design](../design/local-retained-workspace.md#ownership-and-shutdown).

### Kubernetes validation and recovery

- With a Kubernetes environment, validate local workflows and their nested references without
  network access after root acquisition. Missing nested registry references fail rather than
  being fetched. An explicit GitHub registry root, including an ad hoc reference, may be
  fetched before validation; a path into an incomplete registry cache may also trigger a snapshot
  repair. OCI roots are opened locally. See
  [validation source behavior](../cli-reference.md#conductor-validate). In
  `src/conductor/cli/validate.py::_report_execution_resolution`, show the configured context,
  namespace, runner image, storage settings and each Kubernetes profile's image and resources
  even without Docker profiles. Render values literally and omit profile `env`. This report
  does not verify connectivity, permissions or capacity.
- `run` and `resume` enforce the [batch restrictions](execution-backends.md#kubernetes-batch-scripts)
  independently of `validate`. `src/conductor/engine/kubernetes_api.py::connect` loads the
  optional client only on connection. Use one trusted kubeconfig (`KUBECONFIG`, or
  `~/.kube/config` only when unset), the named context and explicit namespace. No in-cluster
  fallback, disabled TLS verification or exec credential plugins.
- For `durable` and `on-failure` with a Kubernetes target, keep the same `CONDUCTOR_HOME`,
  including workspace claims. Even before a late child gets a lease, the root checkpoint's
  `workspace.kubernetes_reservation` binds the PVC name to the original `run_id`. Check both
  before choosing a fallback event log. Preserve `workspace.kubernetes_target` across resumes:
  a null fingerprint permits unrelated work, not Kubernetes access. Recheck it at admission.
- Before the retained PVC POST, `src/conductor/engine/workspace_claim.py` records
  `pending_kubernetes_create`. A lost reply can leave that local guard in force even after
  the PID dies; a later 404 does not settle the request. A checkpoint with
  `workspace.kubernetes_create_unconfirmed: true` also blocks resume. Never clear a claim,
  edit a checkpoint or repeat the POST to bypass uncertainty.
- For an issued workspace, verify the original bundle and PVC identity even if the child that
  used it is no longer visible in preflight. Reconcile outstanding requests, owners and Pod
  termination before recovery. Use a confirmed checkpoint with `conductor resume --from`
  and the recorded environment, or preserve needed data and start a separate run.
- Diagnose `command_not_found` against the **step image** and its PATH. For `outcome_unknown`,
  inspect possible side effects before retrying. For an interrupted root step or group
  member in a failure checkpoint, `restart.mode: fail` blocks resume; `rerun` can repeat the
  effect even after confirmed Pod shutdown.

Regression tests: `tests/test_cli/test_validate_environment.py`,
`tests/test_cli/test_checkpoint.py::test_kubernetes_resume_refuses_before_log_fallback`,
`tests/test_engine/test_workspace_claim.py`, `tests/test_engine/test_checkpoint_redaction.py`
and `tests/test_engine/test_kubernetes_execution.py`.

### Registry cache and declared requirements

- A GitHub-registry fetch (`src/conductor/registry/cache.py::fetch_workflow`) acquires the
  requested workflow's transitive `requires` closure from the index pinned to the resolved SHA,
  under one `_cache_write_lock` per registry+SHA. NEVER call `fetch_workflow` recursively while
  holding that lock; the closure is staged and promoted in one pass. Pinned by
  `tests/test_registry/test_cache.py::TestRequirementClosureFetch`.
- The whole index must pass schema validation, then the selected graph's names and paths are
  validated before anything downloads. Missing requirements or unsafe paths in unrelated entries
  do not block the selected closure's fetch after that schema validation.
- Readiness markers carry a mandatory `requires` map (`name -> repository path`, the workflow's own
  transitive requirements). Markers are published only after promotion and metadata/index
  persistence, requirements first and the requesting workflow last; any failure leaves the
  requesting workflow unready. Version-only markers from earlier Conductor builds are misses.
- A hit (`get_cached_workflow_path`) checks the marker map, every member's current-format marker,
  and every member's workflow file. The marker map is authoritative; NEVER reconstruct it from the
  cached `index.yaml`, which an older binary may have rewritten without `requires`. A miss always
  reloads the upstream index pinned to the SHA. Pinned by
  `tests/test_registry/test_cache.py::TestRequirementAwareCacheHits`.
- Stale-metadata cleanup keeps the held `.lock` file (deleting it would let a concurrent fetcher
  lock a fresh inode) and keeps `source.json` when only the layout version is stale.
- `ensure_cached_workflow` repairs a cached path using only the cache's recorded `source.json`
  (source + full SHA), never the current registry configuration or branch. `run_workflow_async`
  and the non-OCI branch of `resume_workflow_async` call it via `asyncio.to_thread` before the
  existence check, hash comparison, and config load; `resume`'s file branch in
  `src/conductor/cli/app.py` calls it before rejecting a missing path (covers background resume).
  A repair failure stops the run before providers start. Pinned by
  `tests/test_cli/test_resume_command.py::TestResumeRestoresRegistryRequirements` and
  `tests/test_registry/test_cache.py::TestEnsureCachedWorkflow`.
- With `allow_network=False` (`resolve_and_fetch`, including its `file` branch), an incomplete
  snapshot raises without network access or any cache mutation
  (`tests/test_registry/test_cache_offline.py`).

### Background launch (`--web-bg`)

- The child's stdout and stderr MUST be captured to
  `$TMPDIR/conductor/conductor-<name>-<ts>-<run_id>.bg.{stderr,stdout}.log`, never `DEVNULL`, so a
  silent crash or `faulthandler` dump leaves evidence (#116). The child receives
  `CONDUCTOR_WEB_BG`, `CONDUCTOR_WEB_PORT`, `CONDUCTOR_RUN_ID`, `CONDUCTOR_BG_STDERR_LOG`, and
  `CONDUCTOR_BG_STDOUT_LOG` (`src/conductor/cli/bg_runner.py::_build_bg_env`); the engine stamps
  the log paths into `workflow_started` system metadata.
- These five variables are a one-time launcher handoff to that one child, not inherited
  configuration (#671). `run_workflow_async` and `resume_workflow_async` MUST call
  `src/conductor/cli/run.py::_consume_launcher_handoff` first, before any setup that can start a
  process (MCP servers, plugin fetches, providers, scripts), and MUST NOT restore the variables.
  Otherwise a nested `conductor run` spawned by an agent adopts the parent's run id and overwrites
  its live and terminal records. Run and resume MUST stay in parity.
- After consumption, nothing reads the environment for these values. The captured state is passed
  explicitly: bg mode and the port-scoped "dashboard failure is fatal" decision are cached at
  entry; the run id goes to `EventLogSubscriber(fallback_run_id=...)` (checkpoint log first, then
  the launcher id, then a fresh id; never normalised); the log paths go to `RunContext` and
  `_write_terminal_record_for_current_process`. Sub-workflow engines receive the log paths through
  the private `_inherited_bg_log_paths` handoff, never the root's `RunContext`, so their run id and
  event-log identity are unchanged. Pinned by
  `tests/test_fleet/test_run_record_wiring.py::TestLauncherHandoffConsumption` and
  `tests/test_cli/test_e2e.py::TestNestedRunInsideBackgroundRun`.
- The child command MUST start with `sys.executable -P -m conductor` (both `launch_background` and
  `launch_background_resume`) so a chosen `cwd` containing a stray `conductor/` package cannot
  shadow the installed one. Use `-P`, not `PYTHONSAFEPATH`, which would leak into `type: script`
  steps.
- `cwd` (keyword-only, default `None`) threads to `Popen(cwd=...)` / `CreateProcess`; only the
  Fleet TUI (New Run and Resume) and `conductor mcp serve` pass one. `_spawn_bg_child` MUST
  validate it is an existing directory before opening log files and raise a named
  `RuntimeError`. Once a caller sets `cwd`, the workflow path MUST already be absolute (see
  `src/conductor/fleet/launch.py`).
  Pinned by `tests/test_cli/test_bg_runner.py::TestLaunchBackgroundCwd`.
- Readiness is staged in `_finalize_background_launch`:
  1. `_wait_for_server` polls the port and checks `proc.poll()` every iteration, so a child that
     dies before binding fails in well under a second.
  2. The run-record poll waits (15s) for the child's own record, matched on `mode == "bg"` and
     `port`, plus identity. It is a readiness signal, NOT a kill switch (#435): if its deadline
     passes while the child is alive and its dashboard still answers a fresh 1s re-probe, the
     launch proceeds with `BackgroundLaunch.run_record_written=False` and a warning, surfaced by
     `src/conductor/cli/app.py::_print_web_bg_no_run_record_notice` and the New Run screen. Only a
     dead child or an unreachable dashboard fails the launch.
  3. `_wait_for_workflow_start` polls `GET /api/info` for up to `CONDUCTOR_WEB_BG_START_TIMEOUT`
     seconds (default 30, `0` disables) for the presence of the `started_at` KEY, not its
     truthiness (#410). Outcomes are the `StartProbe` enum. `TIMED_OUT` with a live child returns
     normally (`workflow_started=False`) and is shown as "still initializing", not a failure.
  4. `still_running` is re-polled after the gate so a sub-second run is never advertised with a
     live dashboard URL.
- NEVER restore parent-side PID writing; a future readiness change belongs in the poll gate.
- Identity is the run record's `pid`, not `Popen.pid` (#444). A trampoline `sys.executable` (for
  example a Windows `uv tool install`) re-execs into a different process.
  `_confirmed_pid_from_record` accepts a record whose `pid` equals `proc.pid` OR that is fresh
  (`_record_is_fresh`: timezone-aware `started_at` at or after `launched_at`, captured just
  before spawning). The confirmed pid, not `proc.pid`, is what stage 3 compares `/api/info`
  against via `_classify_dashboard_identity`.
- `PORT_CONFLICT` is fatal ONLY when an identity was confirmed. An unconfirmed mismatch keeps
  polling and degrades at worst to `TIMED_OUT`. The error message MUST name the foreign pid
  captured from the probe loop's last payload, before termination.
- Termination MUST reach the whole tree (#447). Windows: the child is created with
  `CREATE_SUSPENDED`, assigned to a fresh job object (`_create_job_object`,
  `JOB_OBJECT_LIMIT_BREAKAWAY_OK` set, `JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE` deliberately NOT set so
  the tree outlives the launcher), then resumed in a `finally` so a failed assignment never
  leaves it suspended; `_WindowsDetachedProcess.terminate_tree` kills the job. POSIX:
  `start_new_session=True` makes the child a group leader and `os.killpg` is used ONLY for pids in
  `_SPAWNED_GROUP_LEADERS`, never an arbitrary pid.
- `_terminate_child` returns `_TerminationOutcome(confirmed, surviving_pids)` after an
  identity-checked liveness sweep over `proc.pid` and the confirmed pid. `_termination_note`
  says "The background process was terminated." only when `confirmed`; otherwise it names the
  survivors and points at `conductor status` / `conductor stop --port`.
- Of the five terminate-and-raise branches, only the three with a pid (dashboard unreachable,
  `CHILD_EXITED` non-zero, `PORT_CONFLICT`) call `_cleanup_record_after_termination`, which
  removes the record only once that pid is confirmed dead; a surviving orphan keeps the record
  that is `conductor stop`'s only handle on it. The two run-record-poll branches (read failure,
  fatal deadline) never had a confirmed pid and remove nothing.
- The user-facing troubleshooting checklist,
  [debugging background launches](../cli-reference.md#debugging-background-launches), quotes
  these failure messages, log-file names, and `system.bg_stderr_log`. Keep it in sync when you
  change a message, a log path, or `CONDUCTOR_WEB_BG_START_TIMEOUT`. `faulthandler` is enabled at
  import time in `src/conductor/__init__.py` so a native crash lands in the stderr log (#116);
  `workflow_failed` carries `is_base_exception` for failures that escaped `Exception` handling.
- `launch_background_resume` predicts the child's `run_id` from the checkpoint
  (`_peek_resume_run_id`) using the same rule as `EventLogSubscriber`, so the parent polls the key
  the child will actually write. Pinned by
  `tests/test_cli/test_bg_runner.py::TestResumeLaunchPollsCheckpointRunId`.
- Session detachment is not leaving the launcher's ancestry (#668). `start_new_session=True` or a
  new Windows process group only shields the child from signals sent to the launcher's group; the
  child is still the launcher's descendant. A long-lived launcher passes the keyword-only
  `reparent=True` to `launch_background` / `launch_background_resume`. `_spawn_bg_child` then
  validates `cwd`, allocates the run ID (`forced_run_id or new_run_id()`, so the resume peek still
  applies) and hands the already-assembled argv, port, workflow reference and `cwd` to
  `src/conductor/cli/bg_launcher.py::launch_via_helper`. The default stays `False`; only
  `conductor mcp serve` opts in.
  - The helper (`sys.executable -P -m conductor.cli.bg_launcher`, no shell, inherited environment
    copy with `PYTHONUTF8=1`, inherited cwd) runs the WHOLE existing spawn and readiness gate by calling `_spawn_bg_child` with
    `reparent=False`. It therefore keeps the real `Popen` / job-object handle, genuine exit codes,
    process-group or job termination and record cleanup throughout readiness. NEVER split
    readiness across the helper boundary or substitute the helper's PID for the workflow's.
  - The request and response are versioned ASCII JSON over the helper's private stdin/stdout,
    never argv or environment variables, which would leak into `type: script` steps. The helper's
    stderr is inherited, so warnings such as Windows breakaway denial stay visible. The workflow
    keeps `DEVNULL` stdin and its own capture logs, so it cannot hold the response pipe.
  - The launcher accepts a result only after the helper has exited and been reaped
    (`communicate`), with exit status 0, every `BackgroundLaunch` field well-typed and the
    requested run ID and URL. An `ok: false` response with exit 1 re-raises the existing
    launch-gate `RuntimeError` text unchanged.
  - Anything else (a crash, a signal exit, malformed or truncated JSON, a mismatched run ID, or
    the watchdog firing) raises `src/conductor/exceptions.py::BackgroundLaunchUnconfirmedError`
    with the preallocated run ID, port and capture-log glob. It says the workflow may still be
    running and names `conductor status` / `conductor stop`. It is never retried and never deletes
    a record. The watchdog (`handoff_timeout`) exceeds the dashboard, run-record and
    `CONDUCTOR_WEB_BG_START_TIMEOUT` budgets plus startup and cleanup allowance.
  - Failed-handoff cleanup (`_kill_and_reap`) runs on watchdog timeout, communication failure and
    interruption alike, and is platform-specific. On Windows it first runs a bounded
    (`_WINDOWS_TREE_KILL_TIMEOUT_SECONDS`) `taskkill /PID <helper> /T /F`, killing the helper's
    whole remaining tree, including a pending workflow, before killing the direct handle:
    `sys.executable` may be a venv trampoline whose real interpreter is a separate child, and
    killing the trampoline first would sever the ancestry `taskkill /T` follows. On POSIX only
    the helper is killed; a workflow it spawned (in its own session) survives. Draining and
    reaping stay bounded and run even if an earlier step failed. Confirming the helper's exit and
    reaping NEVER implies every descendant terminated: a nonzero, timed-out or failed tree kill is
    reported as `process tree kill UNRESOLVED` in the warning and unconfirmed diagnostic.
    Forced termination can skip checkpoints and terminal records, so records are kept and the
    recovery guidance stays conservative. Nothing is killed after a successful handoff.
- Background Python children run in UTF-8 mode. `_build_bg_env` copies the environment and sets
  `PYTHONUTF8=1` (overriding an inherited `0`; an explicit `PYTHONIOENCODING` still wins for
  stdio) for direct and helper-mediated run/resume launches alike, and `launch_via_helper` gives
  the helper its own copy. Without it, Windows encodes redirected stdio with the locale code page
  and a non-ASCII `print` crashes the workflow (#674). Never mutate the parent's `os.environ`.
  - Pinned by `tests/test_cli/test_bg_runner.py::TestReparentRouting`,
    `tests/test_cli/test_bg_launcher.py` and
    `tests/test_mcp/test_serve_detach_integration.py`.

### `conductor service` (background monitors, #678)

- `src/conductor/cli/service.py` is presentation and registration; reconciliation lives in
  `src/conductor/service/supervisor.py` behind the injectable `ServiceAdapter` protocol, and
  every CLI, fleet and process call goes through `src/conductor/service/adapter.py`. User guide:
  [service](../service.md).
- **Discovery is strict.** The supervisor reads live records with
  `src/conductor/fleet/records.py::scan_run_records(strict=True)` and terminal records with
  `read_terminal_record(run_id, strict=True)`. Both are non-pruning and raise
  `RunRecordScanError` for a directory that cannot be listed (enumeration uses `os.scandir`,
  not `glob`, which hides `OSError`) or a record that is unreadable, corrupt or filed under
  another id; a record vanishing mid-scan is skipped. An incomplete inventory changes nothing.
  The default (`strict=False`) readers keep their tolerant behavior and callers.
- **Ownership is the run's own tags.** Launches stamp string metadata
  `conductor_service=true`, `conductor_service_monitor` and `conductor_service_spec` (hash of the
  launch spec, excluding `enabled`, `check_interval` and `restart`). They are read from the first
  root `workflow_started` event (events with a `subworkflow_path` are skipped). An ordinary
  root event with no service tags is *untagged*. An unreadable log, missing root event or
  incomplete declared service ownership is *unknown*; an unknown background run blocks
  every launch. Untagged runs are never stop targets.
- **Identity is separate from liveness.** `CliServiceAdapter.identity` rejects pre-reboot
  records and reused pids with `psutil` start times, and only a dashboard reporting both the
  record's pid and run id is `CONFIRMED`. Automatic stops call
  `src/conductor/cli/app.py::stop_records(..., strict_identity=True)`, which threads
  `strict_identity` into `_stop_process` and `_confirm_identity(..., strict=True)`: both pid and
  run id must match (a matching pid with another run id is `MISMATCHED`), identity is re-checked
  before the polite signal and before forceful termination, `force` is ignored, and an unknown
  identity is refused without any signal. Interactive `stop` and the Fleet TUI keep the default.
  Pinned by `tests/test_cli/test_stop_ladder.py::TestStrictIdentityForAutomaticStops`.
- **Launches are journaled.** The supervisor allocates the run id and port, persists a pending
  intent to `$CONDUCTOR_HOME/service/state.json` *before* calling `launch_background(...,
  reparent=True, run_id=..., env_overrides=..., interpreter=..., windowless=...)`, and refuses to
  launch if that write fails. `BackgroundLaunchUnconfirmedError`, a surviving child, or
  `run_record_written=False` keeps the intent pending; it is released only by a live record, a
  terminal record, or positive absence of every process of the launch. A timeout alone never
  permits another launch.
- **Background launch options.** `launch_background` and `launch_background_resume` accept
  `env_overrides` (merged into the child's environment copy *before* the five handoff variables
  and `PYTHONUTF8`, case-insensitively on Windows, never into `os.environ`), `interpreter` (used
  for `cmd[0]` and the helper; `-P -m conductor` is kept) and `windowless` (`CREATE_NO_WINDOW`
  for the helper and workflow on Windows; the helper's stderr is then captured and logged).
  Only `launch_background` takes a preallocated, validated `run_id`; a resume keeps its
  checkpoint identity. The defaults forward nothing new, so existing callers are unchanged.
  Pinned by `tests/test_cli/test_bg_runner.py::TestServiceLaunchOptions`.
- **Surviving children are unconfirmed.** A launch-gate failure whose `_terminate_child`
  outcome is not confirmed raises `BackgroundLaunchUnconfirmedError` (still a `RuntimeError`,
  same message text in `reason`) carrying `surviving_pids` and `child_pid`. The helper protocol
  (version 2) catches it *before* `RuntimeError` and answers with a structured `unconfirmed`
  object (exit code 3), which the launcher re-raises with `helper_pid`/`helper_reaped`; it also
  carries the request's `env` and `windowless` fields over the private stdin. Pinned by
  `tests/test_cli/test_bg_runner.py::TestSurvivingChildIsUnconfirmed` and
  `tests/test_cli/test_bg_launcher.py::TestProtocolV2`.
- Registrations are per-user only (`src/conductor/service/platforms/`), persist `stop` through
  the manager's disabled state, record only `PATH` on POSIX, pass the absolute home as `--home`,
  and refuse to overwrite a registration for another home. Every OS command is mocked in the
  default suite (`tests/test_service/conftest.py` fails any real one). Supervisor shutdown,
  `stop` and `uninstall` never stop runs; only `uninstall --stop-runs`, after taking the
  supervisor lock, does.
- **Reports are not readiness checks.** `status` exits successfully when it produces a report,
  even for an unhealthy service; automation inspects its JSON. A successful `run --once`
  means reconciliation completed, not that all monitors are ready. Reload and heartbeat
  writes happen between passes, so a stale heartbeat can mean stopped, stalled or busy.
- **Diagnostics can be sensitive.** Operational state does not directly persist `inputs` or
  `env` mappings, but errors/reasons in state, heartbeat and logs may include sensitive
  context. POSIX configuration and atomic state/heartbeat files use `0600`; directory
  tightening to `0700` is best effort, and Windows relies on filesystem ACLs. See
  [files and logs](../service.md#files-and-logs) before sharing diagnostics.
- **The installers own the service across upgrades (#694), not the updater.** `install.sh` and
  `install.ps1` inspect the native registration (plist/unit parsed by a stdlib-only Python from
  `uv python find --system`; task XML parsed in PowerShell) before any change. Discovery and
  native shutdown never run the Conductor being replaced; release installs separately make a
  best-effort existing `conductor --version` check before discovery. Genuine absence is
  reported; a foreign home, an unparseable
  definition or unknown enablement aborts before anything changes, and installer `--force` does
  not bypass it. Otherwise they snapshot the definition outside the tool environment, arm
  recovery, persistently disable and stop supervision with confirmation (before the process
  check and uv), upgrade, then re-register through the new executable resolved from
  `uv tool dir`: `service install` for enabled registrations, `service install --no-start` for
  disabled ones, with the captured POSIX `PATH`. Persistent enablement is the restart signal.
  Older targets without `--no-start` (capability-checked via `--help`) keep a disabled
  registration unchanged only when its interpreter already matches; otherwise they fail
  without starting it. Every failure (including HUP/INT/TERM and Ctrl+C) restores the saved
  definition once, waits for a running uv, re-enables only previously enabled supervision whose
  environment imports `conductor.service.daemon`, retains artifacts when it cannot, and keeps
  the original exit status. `install.ps1` moves a renamed-aside tool dir back only when the
  original path is free and deletes it only after finalization. `ServiceManager.install(start=
  False)` means persistently disabled and stopped, never a transient start. Only surviving
  monitor runs are adopted; installer-terminated runs restart by policy.
- **Scheduled monitors (#704).** A monitor with `schedule` is reconciled by
  `Supervisor._reconcile_scheduled`, beside (never instead of) `_reconcile_monitor`.
  `src/conductor/service/schedule.py` is pure (instants and the timezone are injected) and never
  enumerates a backlog: "latest due" is one backwards cron step per expression. State lives in
  `MonitorState.schedule` (`ScheduleState`: key, anchor, cursor, next occurrence, the one
  coalesced `WorkItem`, the `ActivePass`, last success, blocked-occurrence streak, skip
  diagnostics); `PendingLaunch` gains `due_at`/`missed`. These are omitted when unset, so state
  without schedules is exactly what earlier releases write and read; malformed scheduled state is
  refused like any other. Invariants:
  - The work item is consumed in the *same* journal write as the launch intent (`_launch`), and
    `ActivePass` is recorded there too. Launch failure, positive absence and a confirmed quick
    failure all re-queue the occurrence as a retry (keeping its due time and missed flag) unless
    newer work is queued; unknown evidence keeps blocking.
  - Every end is counted once through `_record_end` -> `_record_scheduled_end`. Success resets
    failures; `healthy_after` and uptime never do for scheduled monitors, and `completed_spec` is
    never used. `always`/`on-failure` retry failures after backoff; `never` records them.
    Retries never bypass `retry_at`.
  - Occurrences, not ticks, are counted: an occurrence that comes due while a pass (or an
    unresolved pending launch) is active is skipped or queued per `overlap` and increments
    `blocked_streak`; three make the monitor degraded. The streak resets when the blocking pass's
    end is counted or it is deliberately stopped.
  - `missed` applies only to monitors the daemon marks *resumed* (first evaluation after the
    process starts, or after a sleep that overshot by more than
    `daemon.SUSPENSION_TOLERANCE_SECONDS`) and only to occurrences older than
    `supervisor.MISSED_GRACE_SECONDS`. Occurrences at or before the cursor are consumed, so a
    clock moving backwards replays nothing; a cadence-key change re-anchors without dropping work,
    the active pass or backoff.
  - `pass_timeout`: a pass with a terminal record is left to finish; otherwise
    `timeout_requested_at` is journaled *before* `ServiceAdapter.stop_timed_out`, which skips the
    human-gate refusal but keeps strict identity and confirmed death. Unconfirmed stops set
    `ActivePass.stop_problem` (status `stop-unconfirmed`) and block replacement.
  - The daemon wakes for the earliest *future* deadline from `daemon.state_deadlines` (retry,
    next occurrence, active timeout) or the health-check interval, so an overdue but blocked
    deadline cannot busy-loop.
  - The scheduled spec hash adds `execution: scheduled-pass` and the effective gate policy to the
    unchanged legacy canonical form; cadence, `overlap`, `missed` and `pass_timeout` are
    operational. Passes are stamped with `conductor_service_due_at` (local ISO 8601 with offset)
    and `conductor_service_missed` (`"true"`/`"false"`), launched with `gates=` and
    `exit_on_completion=True`; long-lived launches pass neither. Reserved keys and decoding live
    in `src/conductor/service/metadata.py`.
- **Per-monitor control (#720).** `conductor service trigger|pause|resume` are clients of
  `src/conductor/service/control.py`, a private file channel; the supervisor stays the *only*
  writer of `state.json` and the only launcher. Contract:
  - The daemon publishes `service/control.json` (pid + random session) only after taking the
    lock and loading its configuration, never for `run --once`, and retires it before releasing
    the lock. Requests are UUID-named files under `service/control/requests/`, bound to that
    session; claiming is an atomic rename into `claimed/` and client withdrawal an unlink of the
    same file, so exactly one wins. Replies go to `replies/` only after the state write or launch
    outcome. Admission (30 s) and completion (180 s) waits are separate: only confirmed withdrawal
    before admission permits `admission_timeout` and "not executed"; failed withdrawal remains
    uncertain and may be `indeterminate`. A claimed request without a reply is `indeterminate`,
    never retried. A timeout does not cancel a claim: it may have executed or may still execute,
    and current status alone never establishes retry safety. A new session answers
    earlier-session requests `stale_session` and abandoned claims
    `interrupted`, never replaying them. Liveness is the descriptor's pid (and a fresh heartbeat
    without a descriptor means an older supervisor, `unsupported`), never a probe of
    `supervisor.lock`, which could make a starting daemon exit with `EXIT_LOCKED`.
  - `Supervisor.control` handles pause/resume by load-and-save of state alone (no discovery).
    A trigger runs an ordinary `reconcile(due={name}, trigger=TriggerIntent)`; the decision is
    `_admit_trigger` inside `_reconcile_scheduled`, after pending resolution, end accounting,
    timeout enforcement, stops and `_advance_schedule`. Blockers (unresolved launch, unknown
    ownership, unconfirmed stops, incomplete discovery) refuse the requested manual pass without
    making it executable or discarding owed work; ordinary reconciliation can still change state.
    `executed` classifies the requested action's outcome, not mutations. The
    accepted pass is `WorkItem(manual=True, due_at=acceptance, missed=False)`, coalescing with
    owed work; `_owe` keeps ticks from replacing it; it bypasses `retry_at` once and is consumed
    in `_launch`'s existing intent write. A running pass refuses (`overlap: skip`) or queues.
  - Pause (`MonitorState.paused_at`) is a launch and schedule-production guard, not an early
    return: pending resolution, adoption, `_record_end` accounting (one retry under
    `always`/`on-failure`, none under `never`, existing work kept) and `pass_timeout` continue.
    `_advance_schedule(paused_at=...)` produces work only for ticks before the pause and moves
    the cursor through `now`, so paused ticks never become work, skips, degradation or
    missed-occurrence catch-up. Without discovery, `Supervisor._unpause` accounts for unconsumed
    pre-pause occurrences using persisted active/pending and overlap state, then advances the
    cursor monotonically through the resume instant and recomputes `next_due` from the unchanged
    anchor in the same write that clears `paused_at`; existing owed work, failures and the absolute
    `retry_at` are untouched.
    Disable/removal semantics are unchanged; removal forgets the pause via `_forgettable`.
  - `daemon.state_deadlines` keeps only an active pass's timeout for a paused monitor. The loop
    waits in `CONTROL_POLL_SECONDS` steps (each passed to `note_sleep`), serves at most
    `CONTROL_BATCH` requests before ordinary scheduling, routes a trigger's report through
    `_Daemon._absorb` (the same bookkeeping as `iterate`), and forces resumed/paused monitors
    due after dropping their blocked deadlines. A manual pass queued behind a known active pass
    polls `ServiceAdapter.completion_hint` (terminal record, non-pruning `read_run_record`,
    `is_process_alive`) at most once a second, backing off on inconclusive or unconfirmed
    hints; a hint only forces a strict reconciliation.
  - Regression tests: `tests/test_service/test_control.py` (transport),
    `tests/test_service/test_supervisor.py::TestTrigger` and `::TestPauseResume`,
    `tests/test_service/test_daemon.py::TestControlRequests`,
    `tests/test_service/test_adapter.py::TestCompletionHint`,
    `tests/test_service/test_control_integration.py` (real CLI and supervisor, portable) and
    `tests/test_cli/test_service.py::TestControlCommands` / `::TestPausedStatus`.
- **The `service` extra.** Schedules need `croniter`/`tzlocal` from the optional `service`
  extra (also in the `dev` group so tests have them). Parsing never requires them: without them
  a scheduled monitor's schedule is only syntax-checked (`parse_schedule(syntax_only=True)`) and
  the monitor carries `MonitorConfig.unavailable`. `validate` and `install` refuse such a
  configuration with `install_command("service")`; the supervisor logs it at load and reports
  the monitor as `error` (health `unavailable`) every pass without stopping, launching or
  forgetting anything; `status` shows the same. Unscheduled monitors are unaffected. The extra
  is listed in `install_hint.ExtraName` and both installers' `--extras` validation, so upgrades
  preserve it from the uv receipt.
- **Exit on completion and terminal enrichment.** `--exit-on-completion` skips both
  post-execution dashboard waits in `run_workflow_async`/`resume_workflow_async` (the
  `wait_for_clients_disconnect` of a background run and the foreground "press Ctrl+C" wait), so
  the existing terminal-record and cleanup path runs immediately. The terminal record gains an
  optional `service` snapshot of the scrubbed string `conductor_service*` metadata
  (`_service_metadata_snapshot`); other metadata, of any type, is never copied, and a malformed
  snapshot reads as `None` with a warning.
  Checkpoints persist only these reserved string tags in `service_metadata`. Resume restores
  them before emitting events, falling back to an existing terminal snapshot or the original
  first root event for older checkpoints, and scrubs them again with the resumed run's redactor.
- Regression tests: `tests/test_service/` (supervisor semantics with a fake adapter and clock,
  configuration, state, lock, daemon loop, platform definitions, and the real-process
  crash-and-adopt test in `tests/test_service/test_integration.py`) and
  `tests/test_cli/test_service.py`. Installer lifecycle: the real `install.sh` and
  `install.ps1` functions against recording fake managers in
  `tests/test_integration/test_install_script_service.py` (sandbox isolation in
  `install_scripts_helpers.py`, pinned by `test_run_install_script_command.py`), with opt-in
  real-wheel coverage in `tests/test_integration/test_install_scripts.py`.

### Run records, terminal records, and self-exclusion

- Every run (foreground, `--web`, `--web-bg`, resumed) writes a `run_id`-keyed JSON
  `src/conductor/fleet/records.py::RunRecord` into `~/.conductor/runs/`. It has exactly nine
  fields; do not add more (a `tty` field was rejected as POSIX-only). A continue-as-new run keeps
  one record across generations; the generation is not a record field (it is on events and
  `/api/info`).
- `RunRecord.mode` is `RunMode = Literal["fg", "fg-web", "bg"]`. A missing `mode` defaults to
  `"bg"`; a non-string or explicit `null` is rejected. An unrecognised string MUST normalise, never
  raise: an unknown `fg*` value fails closed to `"fg"` (keeping the stop-confirmation prompt) and
  anything else becomes `"bg"`. A raise would route to the corrupt path, which deletes without
  checking liveness. Pinned by `tests/test_fleet/test_records.py::TestFromDictModeCoercion`.
- Every Windows sharing-violation-prone operation in records (`os.replace`, `os.unlink`, the
  quarantine `os.rename` and `os.link`) MUST go through `_retry_on_windows_sharing_violation`
  (#486). A violation that outlasts the budget is logged and reported as `False`, never as success.
- `TerminalRunRecord` tombstones live in `terminal_records_dir()`, a `terminal/` SUBDIRECTORY of
  the runs directory, never beside live records: the live-record globs are non-recursive, and a
  sibling file would be read as a corrupt live record (deleted regardless of liveness) or race the
  record it replaces. They carry status, rendered output, error type/message, usage totals, and
  log paths. Pinned by `tests/test_fleet/test_terminal_records.py`.
- `src/conductor/cli/pid.py` is read-only legacy support. It writes nothing; it exists so a
  still-running pre-upgrade background process with a `.pid` file stays discoverable and
  stoppable (`read_run_records()` surfaces those as `mode="bg"` records). It also owns
  `is_process_alive`, the repository's single liveness probe.
- `conductor stop` excludes the run it is executing inside unless `--allow-self` is passed
  (#399). `src/conductor/cli/self_run.py::partition_own_run` uses three signals, first match wins:
  (1) the nonempty `CONDUCTOR_RUN_ID`, otherwise `CONDUCTOR_SELF_RUN_ID`, equals the record's
  `run_id` (only the selected value is compared); (2)
  `CONDUCTOR_WEB_BG` + `CONDUCTOR_WEB_PORT` match the record's port ONLY when the record has no
  `run_id`; (3) POSIX process ancestry (`/proc` `PPid:` walk plus `os.getsid(0)`). Every run
  exports `CONDUCTOR_SELF_RUN_ID` for its descendants, and that is the normal descendant signal:
  the bg child consumes the launcher's `CONDUCTOR_RUN_ID`, `CONDUCTOR_WEB_BG`, and
  `CONDUCTOR_WEB_PORT` at entry, so signal 1's `CONDUCTOR_RUN_ID` arm and signal 2 support
  legacy or explicitly supplied environments. The names differ because the event log treats
  `CONDUCTOR_RUN_ID` as "adopt this id", which a nested `conductor run` must not do; a nested run
  overwrites `CONDUCTOR_SELF_RUN_ID` with its own id for its own descendants. Pinned by
  `tests/test_cli/test_self_run.py`.

### Leaf modules and the run-id contract

- `src/conductor/run_id.py` is the single `run_id` contract (#435): `RUN_ID_PATTERN_SOURCE`
  (`[A-Za-z0-9_-]{1,64}`), `is_valid_run_id`, `new_run_id` (8 lowercase hex by default). NEVER
  restate the charset; filename parsers interpolate `RUN_ID_PATTERN_SOURCE`. NEVER normalise
  (for example lowercase) an id: a resumed child that writes a different key than the parent polls
  for gets killed. `src/conductor/fleet/records.py` re-exports `is_valid_run_id` for compatibility.
- `src/conductor/run_id.py`, `src/conductor/rundir.py`, and `src/conductor/install_hint.py` MUST
  stay stdlib-only with no `conductor` imports; `src/conductor/settings.py` imports only pydantic
  and `src/conductor/exceptions.py`. Reason: `conductor.cli.__init__` imports `conductor.cli.app`,
  which reaches `conductor.web.server`, so importing anything under `cli/` or
  `src/conductor/fleet/records.py` from an always-on module closes an import cycle.
  `src/conductor/install_hint.py` is top-level, not under `cli/`, because `providers/` needs it.
- `src/conductor/rundir.py::runs_dir` is the one definition of `~/.conductor/runs/` (it does not
  read `CONDUCTOR_HOME`). Callers MUST write `from conductor import rundir; rundir.runs_dir()`,
  not `from conductor.rundir import runs_dir`, so the autouse isolation fixture in
  `tests/conftest.py` that patches `conductor.rundir.runs_dir` reaches every caller.

### Install hints and update

- `src/conductor/install_hint.py::install_command` MUST never raise (it runs inside error
  construction; on failure it falls back to the install-script one-liner). Branch logic stays in
  the pure `render_install_command`; `detect_environment` is the impure half.
- Detection order: uv receipt FIRST (a uv tool install writes both files), then editable
  `direct_url.json` (`uv sync --inexact --extra ...`), else `<sys.executable> -m pip install`
  with the recorded git URL when present. Already-recorded extras MUST be unioned with the
  requested one, and the recorded install source reused. An unreadable receipt is
  `readable=False` (rendered with a `# WARNING` comment), never an empty extras set. PEP 610
  `archive_info` is not a source.
- `install.sh` (`receipt_extras`) and `install.ps1` (`Get-ReceiptExtras`) parse the same receipt
  and warn-and-continue on a broken one; agreement is asserted by
  `tests/test_integration/test_install_script_extras.py`, which executes the real helpers.
  Python side: `tests/test_install_hint.py`.
- Keep the optional `kubernetes` extra (`kr8s` and `httpx-ws`) in `ExtraName` and both
  installers' allowlists (`--extras kubernetes` / `-Extras kubernetes`). Preserve recorded
  extras by default, including when adding Kubernetes at the current version. Reject unknown
  extras. A missing client must suggest `install_command("kubernetes")`, not a fixed pip command.
- `src/conductor/cli/update.py` delegates upgrades to the install scripts; in-process self-upgrade
  is gone (on Windows the running interpreter sits in the venv being replaced). `--apply` spawns
  the installer detached and exits. `_print_extras_note` reports the installed extras, because
  `uv tool install --force` rewrites the whole requirement set (#441). The startup hint is
  suppressed by `CONDUCTOR_NO_UPDATE_CHECK=1`, `--silent`, `--help`/`--version`, and `update`
  itself. For `validate`, use only a fresh cached hint, never a network update check. Pinned by
  `tests/test_cli/test_update.py`.
- `install.ps1` diagnoses a Windows ARM64 dependency-build failure (#716) only from concrete
  evidence: a Windows ARM64 host (native evidence such as `PROCESSOR_ARCHITEW6432`, never this
  shell's bitness) AND uv output showing a failed source build of `tiktoken` or `cryptography`.
  A package name alone is not evidence. The ARM64 build classifier shortens retries only for
  missing Rust. Existing definitive-index early exits, lock recovery, and network/git diagnostic
  precedence remain unchanged, and the final attempt decides. Its advice names uv's `UV_PYTHON`;
  the installer MUST NOT set or change it, and
  `conductor update --apply` forwards it. User instructions live in the README's
  [Windows ARM64](../../README.md#windows-arm64) section. Pinned by
  `tests/test_integration/test_install_ps1_arm64.py`.

### Settings and retention

- `src/conductor/settings.py::load_settings` reads `~/.conductor/config.toml` (honors
  `CONDUCTOR_HOME`) with `tomllib` and is read-only in v1. A missing file yields defaults; a
  malformed file raises for an explicit reader (`conductor fleet prune` without `--keep-last`)
  but MUST be swallowed by the startup sweep.
- `src/conductor/fleet/retention.py::maybe_prune_event_logs` is the opportunistic sweep
  `src/conductor/cli/run.py` calls; it is gated by `[fleet.retention].enabled` and MUST never raise.
  `prune_event_logs` never deletes the `checkpoints/` subdirectory or anything of a live/resuming
  run id. It groups artifacts into logical runs by `run_id` (every event log of a resumed run, its
  `.bg.*.log` companions and its terminal record, including an orphan record whose logs are gone),
  attributes each run to a bucket with `src/conductor/fleet/grouping.py` (terminal `service`
  snapshot first, else the first root `workflow_started` of its oldest log; never nested events,
  workflow names or `service.yaml`), and applies `keep_last` per bucket: one allowance per service
  monitor plus one for ordinary runs. Bucketing happens before any limit, here and in History and
  `fleet list`. Pinned by `tests/test_fleet/test_retention.py` and
  `tests/test_fleet/test_grouping.py`.

### Registry snapshot lifetime

- A registry-fetched workflow runs from its SHA snapshot
  (`<cache>/registries/<registry>/<sha[:12]>/`, or the `_adhoc/<owner>/<repo>/` equivalent) for
  the whole run: `{{ workflow.dir }}` scripts, `!file` assets and relative
  sub-workflows are read from that path while the run is in flight. Resume retains the original
  snapshot with `conductor resume --from <checkpoint.json>` without a workflow argument, or
  with an explicitly pinned original path/commit. A floating registry argument resolves again
  and takes precedence over the checkpoint path, even with `--from`. Cache cleanup MUST NOT
  delete a snapshot, its `_meta/<sha[:12]>/` metadata (`source.json`, `index.yaml`, readiness
  markers) or the `_meta/_refs/` pointers. Bulk stale-metadata invalidation must hold the SHA's
  lock and preserve `.lock`; individual metadata writers can replace files atomically without
  that lock, and sibling fetches also write metadata. `auto_fetch_relative_workflow` needs the
  metadata to fetch an uncached sibling at the original SHA, and cache-only resolution needs
  the pointers. `conductor registry update`
  (`src/conductor/cli/registry.py`) re-fetches and parses upstream indexes without persisting them
  or advancing cached ref pointers; it does not prime offline resolution. Newer commits arrive
  through `fetch_workflow`'s own online re-resolution of floating refs.
- `src/conductor/registry/cache.py::prune_temp_dirs` removes only `.tmp-*` directories that are
  direct children of `_meta/<12-hex-sha>/`. It never searches snapshot payloads (a workflow may
  ship its own `.tmp-*` directories) and skips symlinks and regular `.tmp-*` files, which belong
  to lock-free atomic metadata writes. It takes each SHA's fetch lock without blocking and holds
  it while listing and removing staging, so an in-progress fetch is skipped.
- `_meta/<sha>/.lock` lives as long as its metadata directory. Stale-metadata invalidation in
  `fetch_workflow` clears everything except the lock; unlinking a held lock would let another
  process lock a new inode at the same path and interleave with the holder.
- Pinned by `tests/test_registry/test_integration.py::TestRegistryUpdateDuringActiveRun` (a
  real polling script survives named and global updates),
  `tests/test_cli/test_registry_commands.py` (`TestUpdate`, `TestUpdatePrunesTempDirs`) and
  `tests/test_registry/test_cache.py` (`TestPruneTempDirs`, `TestCacheWriteLockNonblocking`,
  `TestConcurrentFetchDoesNotInvalidatePublishedCache`).

## Change checklist

- [ ] Change to `conductor service` launch or stop behavior: keep the strict discovery, strict
      identity and journaled-launch rules above, and keep every new background-launch option
      opt-in. A new way to start a pass goes through the supervisor (see per-monitor control),
      never a direct launch or state edit from the CLI.
- [ ] New command: choose flat vs sub-app, set `rich_help_panel`, update
      `tests/test_cli/test_help_panels.py` and [CLI reference](../cli-reference.md).
- [ ] New sub-app with heavy imports: import them inside the command body; extend the lazy-import
      test if a new heavy dependency appears.
- [ ] New `run` flag: add it to `resume` (and to both `launch_background*` argv builders when it
      matters to a background child) or add the reason to the parity table above.
- [ ] New engine kwarg: pass it in both `run_workflow_async` and `resume_workflow_async`.
- [ ] Bg-launch change: keep every stage's test in `tests/test_cli/test_bg_runner.py` passing on
      both POSIX and Windows code paths; never reintroduce `DEVNULL` or parent-side PID writes.
- [ ] Bg-launch readiness change: it runs unchanged inside the `reparent=True` helper, so keep
      `src/conductor/cli/bg_launcher.py::handoff_timeout` above the new worst-case budget.
- [ ] Record-format change: keep `RunRecord` at nine fields, keep mode normalisation total, and
      keep terminal records in `terminal/`.
- [ ] Any new filesystem probe of runs/ uses `rundir.runs_dir()` via the module attribute.
- [ ] Any change to install extras logic: update both `src/conductor/install_hint.py` and both
      install scripts.
- [ ] Registry cache cleanup: never delete SHA snapshots, their metadata or `.lock` files; keep
      cleanup limited to unlocked `_meta/<sha>/.tmp-*` staging directories.
- [ ] User-facing change: add a `changelog.d/` fragment.

## Rationale and evidence

**Lazy sub-app imports.** Typer builds the whole command tree on every invocation; a top-level
import in one sub-app is paid by every `conductor` command, including `--help`.

**Read-only status.** A reader that prunes turns a diagnostic command into the one that loses the
run it was asked about, so observe-only callers use the `scan_*` readers.

**Run-record poll is not a kill switch (#435).** Killing a healthy workflow because a diagnostic
write failed is worse than an undiscoverable run; the warning tells the user it will not appear
in `status`.

**Identity, not `Popen.pid` (#444).** On a trampoline interpreter, comparing against `proc.pid`
produced a false `PORT_CONFLICT` on every port and a spurious "no run record" note. Freshness is
what a stale-record check actually needs.

**Whole-tree termination (#447).** Killing only `proc.pid` left the re-exec'd workflow running
while the message claimed it was terminated. CPython's `Popen` closes the thread handle before
returning, so suspend-then-assign requires the custom Windows wrapper. The killpg registry exists
because `os.killpg` on a stale or reused pid could kill an unrelated process group.

**Leaving the launcher's ancestry (#668).** An MCP host that tears down its process tree by
walking descendants killed MCP-launched runs, although `--web-bg` runs launched from a shell
survived: the server is long-lived, so the workflow stayed its child despite having its own
session. A short-lived helper protects against ordinary live-descendant traversal after successful
handoff: POSIX adopts the orphaned workflow, while Windows does not reparent it. Running
the whole gate in the helper keeps real exit codes and process ownership; double-forking inside
the server would lose both, and `conductor run --web-bg` prints human-readable notices rather than
a structured result. Host-wide containment (cgroup teardown, subreapers, Windows jobs that deny
breakaway) can still reach the workflow; an ancestor Linux subreaper may adopt it within the host's
tree.

**Windows helper-tree cleanup and UTF-8 (#674).** Killing only the helper's `Popen` handle on
Windows killed the venv trampoline and left the real helper interpreter, and its pending workflow,
running. Terminating the whole tree on a failed handoff was chosen over helper-only cleanup there;
a helper job object was rejected as it would complicate the piped protocol and the workflow's
own job breakaway. A Windows child redirected to a log file encoded stdio with the locale code
page, so a non-ASCII `print` killed the workflow; `PYTHONUTF8=1` matches the other Python-child
launch paths.

**Mode normalisation.** A newer Conductor's mode value would otherwise make an older one delete a
live run's record; folding an unknown foreground variant into `bg` would silently drop the
foreground stop confirmation.

**Registry update retains snapshots (#688).** `registry update` used to delete every cached
snapshot, so a run polling a `{{ workflow.dir }}` script lost the file between polls and failed
with a confusing routing error. Per-run copies or active-run leases were rejected: they would
change checkpoint identity, background launch and relative sub-workflow resolution. Retention
costs disk space (no snapshot garbage collection yet) and means update no longer forces a
same-SHA re-download; a repair or purge command is separate work.

**Extras preservation (#441).** `--force` rewrites the uv tool's requirement set and `uv sync` is
exact by default, so a hint or upgrade naming only one extra uninstalled the others; and pip
cannot resolve `conductor-cli` on the documented install path.

## Related references

- [Debugging background launches](../cli-reference.md#debugging-background-launches): the
  user-facing troubleshooting checklist for `--web-bg` failures
- [CLI reference](../cli-reference.md): user-facing commands, including
  [`conductor status`](../cli-reference.md#conductor-status) and
  [`conductor stop`](../cli-reference.md#conductor-stop)
- [Fleet Manager user guide](../fleet.md): terminal records, retention, launch directory
- [Configuration](../configuration.md): machine-wide settings (`~/.conductor/config.toml`)
- [Fleet Manager design](../projects/fleet-manager/fleet-manager.design.md)
- [Fleet TUI](fleet-tui.md), [dashboard](dashboard.md), [MCP server](mcp-server.md),
  [testing](testing.md), [console output](console-output.md)
