# Conductor Service: Keep Monitors Running

`conductor service` keeps long-running *monitor* workflows (a PR watcher, an
inbox triager, anything that loops) running in the background. A small
per-user supervisor reads `$CONDUCTOR_HOME/service.yaml`, makes sure each
enabled monitor has exactly one background run, restarts runs that end, and
backs off when they keep failing. It runs under your operating system's
per-user service manager, so it starts when you log in and comes back if it
crashes.

Every run it starts is an ordinary `conductor run --web-bg` run: it shows up
in `conductor status`, `conductor fleet`, and its own dashboard, and you can
answer its human gates as usual.

## Quick start

```bash
conductor service install          # creates service.yaml if missing, registers, starts
$EDITOR ~/.conductor/service.yaml  # add a monitor (see below)
conductor service validate         # offline check of the file
conductor service status           # supervisor + every monitor
```

The supervisor reloads edits between reconciliation passes; there is no need
to restart it. A slow launch or stop can delay the next reload and heartbeat.

## Configuration reference

The file lives at `$CONDUCTOR_HOME/service.yaml` (`~/.conductor/service.yaml`
by default). It is separate from `config.toml`: the service has its own
schema and nothing in it affects ordinary `conductor run` invocations.

```yaml
version: 1                    # optional; the only supported version

defaults:                     # optional; inherited by every monitor
  check_interval: 60s         # how often each monitor is reconciled (min 1s)
  restart:
    policy: always            # always | on-failure | never
    backoff_initial: 10s      # first retry delay after a quick exit
    backoff_max: 30m          # the delay doubles up to this cap
    healthy_after: 5m         # a run that lasted this long resets the backoff

monitors:
  pr-monitor:                 # 1-64 letters, digits, '-' or '_'
    workflow: ./workflows/pr-monitor.yaml
    cwd: ~/src/my-repo
    inputs:
      repo: owner/name
      interval_minutes: 5
    metadata:
      team: platform
    provider: copilot
    environment: staging
    env:
      GH_HOST: github.example.com
    skip_gates: false
    enabled: true
    check_interval: 30s
    restart:
      policy: on-failure      # partial blocks inherit the rest from defaults
```

| Field | Meaning |
| --- | --- |
| `workflow` | A workflow file path, a registry reference (`name@registry#ref`), or an `oci://` reference. Required. |
| `cwd` | The run's working directory. Relative paths are relative to the directory containing `service.yaml`; the default is that directory. |
| `inputs` | Workflow inputs. Values keep their YAML types (`"true"` stays a string, `5` stays a number) and must be JSON-compatible. |
| `metadata` | String metadata merged over the workflow's own, as with `--metadata`. Keys starting with `conductor_service` are reserved. |
| `provider` | Provider override, as with `--provider`. |
| `environment` | Execution environment name or document path, as with `--environment`. |
| `env` | Environment variables for this monitor's run only. String values. The supervisor's own environment is never changed. |
| `skip_gates` | Auto-select the first option at human gates. Default `false`. |
| `enabled` | `false` stops the monitor's runs and launches nothing. Default `true`. |
| `check_interval`, `restart` | Override the defaults for this monitor. |

Durations accept seconds or a `ms`/`s`/`m`/`h` suffix and must be positive.
The file is rejected, with every problem listed, for unknown fields, duplicate
keys, non-string metadata or `env` values, non-finite numbers, a
`backoff_initial` larger than `backoff_max`, backoff settings next to
`policy: never`, or an `env` entry the service owns (`CONDUCTOR_HOME`,
`CONDUCTOR_RUN_ID`, `CONDUCTOR_WEB_BG`, `CONDUCTOR_WEB_PORT`,
`CONDUCTOR_SELF_RUN_ID`, `CONDUCTOR_BG_STDERR_LOG`, `CONDUCTOR_BG_STDOUT_LOG`,
`PYTHONUTF8`).

### Path rules

- `cwd` expands `~` and is anchored at the directory containing `service.yaml`.
- A local `workflow` and a path-valued `environment` expand `~` and are
  anchored at the monitor's `cwd`. Symlinked directories are kept as written,
  not resolved.
- A value is a file path when it contains `/` or `\`, starts with `~`, ends in
  `.yaml`/`.yml`, or names an existing file in `cwd`. Anything containing `@`
  is a registry reference; `oci://` references are bundles.
- Registry and OCI references are resolved only when a run is launched, so
  `conductor service validate` stays offline. A named execution environment
  is resolved by the run exactly as `--environment <name>` would be.
- `validate` and `status` warn about a missing local workflow or working
  directory, but one missing file does not invalidate the other monitors.

## What the supervisor does

Each pass, the supervisor first takes a complete inventory of live runs. If
any run record is unreadable or corrupt it changes nothing and reports why:
an incomplete inventory must never look like "nothing is running".

For each monitor:

- **Ownership.** Runs it launches carry three metadata tags,
  `conductor_service=true`, `conductor_service_monitor` and
  `conductor_service_spec` (a hash of the launch settings), in their first
  `workflow_started` event. That is how a restarted supervisor recognizes
  its runs without any memory of launching them. An ordinary root
  `workflow_started` event with no service tags establishes an untagged run,
  which is never stopped by the service.
- **Exactly one.** It keeps one run whose tags match the current settings
  (the one it launched, else the oldest) and stops duplicates.
- **Edits.** Changing `workflow`, `inputs`, `metadata`, `provider`,
  `environment`, `env`, `cwd` or `skip_gates` stops the old run, then
  launches a replacement, only after the stop is confirmed. Changing
  `enabled`, `check_interval` or `restart` does not restart a healthy run.
- **Disable or remove.** The monitor's runs are stopped and nothing new is
  launched. Re-enabling starts it again with a fresh backoff.
- **Human gates.** A run waiting at a human gate is never stopped
  automatically; replacing it waits until you answer the gate.
- **Safe stops.** Automatic stops use the `conductor stop` ladder in a strict
  mode: the run's dashboard must confirm both its run id and its process id,
  and is asked again before each signal. A run whose identity cannot be
  confirmed is left alone and reported.
- **Unknown ownership.** An unreadable event log, a missing root
  `workflow_started` event, or incomplete declared service ownership is
  unknown, not untagged. While any background run has unknown ownership, the
  supervisor launches nothing, because that run might be one of its own.

### Restarts, backoff and completion

| Policy | After a run ends |
| --- | --- |
| `always` | Launch a new run. |
| `on-failure` | Launch a new run unless the run succeeded; a successful run *completes* the monitor. |
| `never` | Do nothing more. |

A run that ends (or a launch that fails) before `healthy_after` counts as a
failure: the next launch waits `backoff_initial`, doubling each time up to
`backoff_max`. A run that lasted `healthy_after` resets the count. Each
ended run is counted once. Backoff and completion are stored in
`$CONDUCTOR_HOME/service/state.json`, so restarting the supervisor or the
machine does not reset backoff or relaunch a completed monitor. Changing the
monitor's launch settings, or disabling and re-enabling it, starts over.

Stopping a monitored run yourself (`conductor stop`, the Fleet TUI) normally
just causes a restart after the backoff. To keep it stopped, disable the
monitor or stop the service.

### Launches whose outcome is unknown

Before starting a run, the supervisor records the run id and dashboard port
it is about to use. If the supervisor crashes mid-launch, or the launcher
cannot confirm the outcome (a timeout, a child that may have survived a
failed start, a run whose record never appeared), the launch stays
*pending*: nothing else is launched for that monitor until there is positive
evidence. The run's record appearing adopts it; a terminal record or the
proven absence of every process belonging to the launch releases it. A
timeout alone never permits another launch. `conductor service status` shows
pending launches with the run id, port and reason so you can investigate with
`conductor status` or `conductor stop --run-id <id>`.

## Commands

| Command | What it does |
| --- | --- |
| `conductor service install [--force] [--no-start]` | Creates `service.yaml` from a template if it does not exist (never overwrites), validates it, registers the per-user supervisor and starts it. Refuses to replace a registration that supervises a different Conductor home unless `--force`. `--no-start` writes (or refreshes) the registration persistently disabled and stopped without starting it, even briefly; start it later with `conductor service start`. |
| `conductor service status [--json]` | Read-only: the service manager's state, the supervisor's heartbeat freshness, configuration errors, and per monitor the run, uptime, dashboard URL, failures, backoff and pending launches. Never prunes records. |
| `conductor service validate [PATH]` | Offline check of the configuration. |
| `conductor service stop` | Stops the supervisor and disables it persistently (across logins and reboots). Monitor runs keep running. |
| `conductor service start` | Re-enables and starts the supervisor. |
| `conductor service uninstall [--stop-runs] [--force]` | Stops and removes the registration. Runs keep going unless `--stop-runs`, which waits for the supervisor to exit (it takes the supervisor's lock) and then strictly stops every tagged run. The configuration, state and logs are kept. |
| `conductor service run [--once]` | Runs the supervisor in the foreground (what the service manager runs). `--once` does one pass and exits; it respects backoff and pending launches. Refuses to run while another supervisor holds the lock for the same home. |

Exit codes for `run`: `0` success, `1` a pass that could not read its
evidence, `2` invalid configuration, `3` another supervisor is running.
For `run --once`, success means the reconciliation pass completed, not that
every monitor is running or ready: backoff, pending launches or monitor-level
problems can remain.

`status` is a reporting command, not a health probe: exit `0` means the report
was produced, even when it reports an unhealthy service. Automation should
inspect `status --json`, including `manager`, `supervisor`, `config_error`,
`discovery_error`, `problems`, `unknown_runs` and each monitor's status,
pending launch and errors.

## Platforms

The supervisor is always a per-user service, never a system daemon, and is
registered with the absolute path of the Python environment that ran
`install` and the absolute Conductor home (`--home`), so a custom
`CONDUCTOR_HOME` works even in a service manager's minimal environment.

### macOS (launchd)

A LaunchAgent at `~/Library/LaunchAgents/com.github.microsoft.conductor.service.plist`
in the `gui/<uid>` domain, with `RunAtLoad`, `KeepAlive` and
`AbandonProcessGroup` (stopping the supervisor never takes its runs with it).
`stop` uses `launchctl disable`, which persists. Only `PATH` from the
installing shell is recorded.

### Linux (systemd user unit)

`~/.config/systemd/user/conductor-service.service`, managed with
`systemctl --user`, using `KillMode=process` so stopping the unit stops only
the supervisor, `Restart=always` with a 30-second delay, and no start-rate
limit. Only `PATH` from the installing shell is recorded.

A user manager is required (`systemctl --user` must work). By default the
user manager, and everything it started including monitor runs, stops when
you log out. To keep monitors running without a login session, enable
lingering yourself:

```bash
loginctl enable-linger "$USER"
```

`conductor service` never enables lingering for you.

### Windows (Task Scheduler)

A current-user task named `Conductor Service`, triggered at interactive
logon, running with least privilege and your interactive token (no password
is stored). It runs the environment's `pythonw.exe`, so no console window
appears, and launched runs use the console-capable `python.exe` without a
window. The task restarts on failure, ignores a second instance, has no
execution time limit, and keeps running on battery. No `PATH` is recorded:
the task inherits your logon environment.

### Containment limits

The supervisor launches each run outside its own process tree, but it cannot
defeat containment the operating system applies on its own: logging out
without lingering on Linux, a Windows job that forbids breakaway, or a
cgroup teardown can still end runs. Real survival across logout, reboot and
task termination should be verified on your platform.

## Credentials

On macOS and Linux the service records only `PATH`, so credentials exported
in your shell (for example `GITHUB_TOKEN`) are **not** visible to the
supervisor or its runs. Prefer [execution environment secret
bindings](configuration.md#secret-bindings) or provider login state. Values
in a monitor's `env:` block are stored in plain text in `service.yaml`; it
is not a secret store. On POSIX, the generated configuration and atomic
state/heartbeat files use mode `0600`; service directories are tightened to
`0700`, and a failure raises an error. Existing configuration permissions are not rewritten.
Windows protection depends on filesystem ACLs, not these POSIX modes;
check the account and directory ACLs yourself.

## Files and logs

| Path | Contents |
| --- | --- |
| `$CONDUCTOR_HOME/service.yaml` | Configuration (yours). |
| `$CONDUCTOR_HOME/service/state.json` | Backoff, completion, last attempt and pending launches, including identifiers and diagnostic errors/reasons. |
| `$CONDUCTOR_HOME/service/heartbeat.json` | When the supervisor last looked and what it last did. |
| `$CONDUCTOR_HOME/service/supervisor.lock` | One supervisor per Conductor home. |
| `$CONDUCTOR_HOME/service/logs/supervisor.log` | Rotating diagnostic log (about 4 MB at most). |
| `$CONDUCTOR_HOME/service/logs/launchd.*.log` | The supervisor's own output on macOS. |

Each run keeps its usual capture logs and event log under
`$TMPDIR/conductor/`; see
[debugging background launches](cli-reference.md#debugging-background-launches).

The service does not directly persist the `inputs` or `env` mappings in its
operational state. This is not a guarantee that state, heartbeat or log files
contain no sensitive data: diagnostic errors and launch reasons can include
paths, values or other sensitive context. Review and redact these files
before sharing them.

## Upgrading Conductor

The service runs Conductor from the environment it was installed from, so
the supported installers (`install.sh`, `install.ps1`, and
`conductor update --apply`, which runs them) manage the registration across
an upgrade:

1. **Discover.** Before changing anything, the installer reads the native
   registration directly (the launchd plist, the systemd user unit, or the
   Task Scheduler task XML) and its persistent enablement. Registration
   discovery and native shutdown do not run the Conductor being replaced,
   so a broken install can still be repaired. Release installs separately
   make a best-effort existing `conductor --version` check before discovery. A
   missing registration is reported and nothing more happens.
2. **Refuse what it cannot safely handle.** A registration for a different
   Conductor home is not touched: rerun the installer with that
   `CONDUCTOR_HOME`. A registration it cannot read, parse, or whose
   enablement is unknown (for example, no systemd user manager) also stops
   the upgrade before anything changes. Installer `--force`/`-Force` skips
   only the running-process check, never these.
3. **Stop.** It snapshots the definition outside the environment being
   replaced, persistently disables the registration, stops the supervisor and
   waits until the manager confirms it has stopped. This happens even with
   `--force`. Monitor runs are not stopped by this step; the existing
   process check (prompt, `--auto-stop`, or `--force`) still applies to them.
4. **Upgrade**, then **re-register** through the newly installed `conductor`,
   resolved from uv's tool directory: an enabled service with
   `conductor service install` (which starts it), a stopped one with
   `conductor service install --no-start` (which never starts it). On macOS
   and Linux the refresh runs with the `PATH` the registration captured, so
   that is preserved; Windows registrations capture no `PATH`. The result is
   checked against the registered interpreter and enablement.

Persistent enablement is the restart signal: `conductor service stop` disables
the registration on every platform, so a service you stopped stays stopped.

**Older targets.** A newer installer can install an older release (or a
`--source`) whose `service install` lacks `--no-start`. A stopped service whose
registration already points at the new environment's interpreter (the usual
case: uv reuses the same tool path) is left disabled and unchanged. If the
interpreter moved, or the target has no `conductor service` at all, the
installer reports the problem instead of briefly starting the service.

**Failures.** If anything fails after supervision was stopped (process-check
refusal, constraints, `uv tool install`, verification, re-registration, or
`Ctrl+C`/`SIGTERM`/`SIGHUP`), the installer waits for any running uv to finish
and confirms native shutdown before restoring or re-enabling the registration.
It restores changed definitions (on Windows, the saved XML after an attempted
refresh) and resumes supervision only if it was enabled before *and* its
environment can import the daemon's startup dependencies, including configuration
and YAML support. If shutdown cannot be confirmed, recovery stops and reports the
unresolved running state.
Restoring a registration does not roll back uv's environment: if the old
environment was destroyed, the installer leaves the service disabled, says so,
and keeps the snapshot (the saved definition and `registration.txt`) in a
`conductor-service-recovery` temporary directory. Reinstall Conductor, then run
`conductor service install` (or `--no-start`) with the same `CONDUCTOR_HOME`.
Snapshots are retained whenever recovery is incomplete; successful recovery of
a previously disabled registration removes its snapshot without starting it.
The installer exits with the original failure status either way. On Windows,
a renamed-aside install (the file-lock fallback) is moved back only when
nothing was written in its place, and is otherwise kept and reported.

On Windows, `conductor update --apply` launches a separate installer: the
command returning does not mean the upgrade, or the service refresh, has
finished. Watch the installer window.

**Manual upgrades.** Upgrades that bypass the installers (`uv tool install`,
`pip`, a package manager) and installers killed outright (`SIGKILL`, power
loss, closing the Windows console) cannot manage the service. In those cases:

```bash
conductor service stop
# upgrade, and wait for it to finish
conductor service install      # or `install --no-start` to keep it stopped
```

Monitor runs keep running through `stop`, but the installer may terminate
them. The re-registered supervisor adopts only surviving runs; terminated runs
restart according to their restart policy, and backoff is not reset.

## Recovery and troubleshooting

- **`status` says discovery is incomplete.** A run record under
  `$CONDUCTOR_HOME/runs/` is unreadable or corrupt (the message names it).
  `conductor status` still works. Fixing its permissions, or removing the
  file once you have checked it belongs to no running workflow, restores
  supervision.
- **A launch is pending.** Look up its run id with `conductor status`. If the
  run is genuinely gone, the pending entry is released automatically once no
  process of that launch remains.
- **A run cannot be identified.** Its dashboard does not confirm the recorded
  run id and pid (the run is still starting, or the pid was reused). It is
  left alone; stop it manually if needed.
- **The heartbeat is stale.** The supervisor may be stopped, stalled, or busy
  in a slow reconciliation pass (for example, launching or stopping a run).
  Check the service manager state, heartbeat age and errors in `status`,
  and `$CONDUCTOR_HOME/service/logs/`; staleness alone does not prove it exited.
- **Invalid edit.** The supervisor keeps the last valid configuration and
  `status` shows the error. An invalid configuration at startup makes the
  supervisor exit; the service manager retries until it is fixed. Deleting
  `service.yaml` is an error too, never "supervise nothing".

## Manual acceptance checklist

Automated tests mock every service manager. Before relying on a platform,
check on a disposable user account:

1. `install` then `status` shows the manager enabled and a fresh heartbeat.
2. Kill a monitor's run: it is relaunched after the backoff.
3. Kill the supervisor: the manager restarts it and it adopts the existing
   run without a duplicate.
4. Edit a monitor's inputs: the old run stops, then a new one starts. Make an
   invalid edit: the run keeps going and `status` shows the error.
5. Disable and re-enable a monitor.
6. `stop`, log out and back in: the supervisor stays stopped; runs kept
   running (subject to lingering on Linux).
7. Reboot: the supervisor starts at login and relaunches monitors.
8. `uninstall` leaves runs running; `uninstall --stop-runs` stops them.
9. On Windows, confirm no console window flashes and that ending the task
   does not end established monitor runs.
10. Upgrade with the install script while the service is enabled: it is
    stopped before uv runs and restarted afterwards. Confirm the registered
    interpreter (plist `ProgramArguments`, unit `ExecStart`, task action) is
    the new environment's and that the manager reports it enabled.
11. `stop`, then upgrade: the registration is refreshed but stays disabled
    and nothing starts, not even briefly; the stop survives a log out.
12. Inject an installation failure (for example, an unreachable index): the
    saved definition is restored and an enabled service runs again; a stopped
    one stays stopped.
13. Interrupt the installer during `uv tool install` (`Ctrl+C`): it waits for
    uv, restores the registration once, and exits non-zero.
14. On Windows, run `conductor update --apply` and wait for the installer
    window to finish before checking the task's action and enablement.
15. Register the service for a custom `CONDUCTOR_HOME`, then run the installer
    without it: the upgrade is refused before anything is stopped, naming that
    home.

## See also

- [CLI reference](cli-reference.md#conductor-service)
- [Configuration](configuration.md#service-configuration-conductor_homeserviceyaml)
- [Fleet Manager](fleet.md)
