# Conductor Service: Keep Monitors Running

`conductor service` runs *monitor* workflows (a PR watcher, an inbox
triager, a nightly report) in the background. A small per-user supervisor
reads `$CONDUCTOR_HOME/service.yaml` and runs each enabled monitor in one of
two modes:

- **Long-lived** (no `schedule`): it makes sure the monitor has exactly one
  background run, restarts runs that end, and backs off when they keep
  failing. Use this for a workflow that loops by itself.
- **Scheduled single pass** (`schedule:` set): it launches a fresh run at each
  occurrence of a duration or cron schedule, and the run ends when the pass
  is done. See [Scheduled monitors](#scheduled-monitors).

It runs under your operating system's per-user service manager, so it starts
when you log in and comes back if it crashes.

Every run it starts is an ordinary `conductor run --web-bg` run: it shows up
in `conductor status`, `conductor fleet`, and its own dashboard, and you can
answer its human gates as usual.

## Quick start

```bash
conductor service install          # creates service.yaml if missing, registers, starts
$EDITOR ~/.conductor/service.yaml  # add a monitor (see below)
conductor service validate         # offline check of the file
conductor service status           # supervisor + every monitor
conductor service trigger NAME     # run one pass of a scheduled monitor now
conductor service pause NAME       # stop launching NAME (resume NAME undoes it)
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
    description: Reviews new pull requests in my-repo.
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
| `description` | What the monitor does, in plain text (at most 2000 characters). Reported as `description` in `status --json` for dashboards. It isn't part of the launch, so editing it never restarts or relaunches a run. |
| `cwd` | The run's working directory. Relative paths are relative to the directory containing `service.yaml`; the default is that directory. |
| `inputs` | Workflow inputs. Values keep their YAML types (`"true"` stays a string, `5` stays a number) and must be JSON-compatible. |
| `metadata` | String metadata merged over the workflow's own, as with `--metadata`. Keys starting with `conductor_service` are reserved. |
| `provider` | Provider override, as with `--provider`. |
| `environment` | Execution environment name or document path, as with `--environment`. |
| `env` | Environment variables for this monitor's run only. String values. The supervisor's own environment is never changed. |
| `skip_gates` | Auto-select the first option at human gates. Default `false`. On a scheduled monitor it means `gates: skip` and cannot be combined with `gates`. |
| `enabled` | `false` stops the monitor's runs and launches nothing. Default `true`. |
| `check_interval`, `restart` | Override the defaults for this monitor. |
| `schedule` | Makes the monitor scheduled: a duration (`15m`) or `;`-separated five-field cron expressions. Needs the optional [`service` extra](#the-service-extra). See [Scheduled monitors](#scheduled-monitors). |
| `overlap`, `missed`, `gates`, `pass_timeout` | Scheduled monitors only; rejected without a `schedule`. |

Durations accept seconds or a `ms`/`s`/`m`/`h` suffix and must be positive.
The file is rejected, with every problem listed, for unknown fields, duplicate
keys, non-string metadata or `env` values, non-finite numbers, a
`backoff_initial` larger than `backoff_max`, backoff settings next to
`policy: never`, or an `env` entry the service owns (`CONDUCTOR_HOME`,
`CONDUCTOR_RUN_ID`, `CONDUCTOR_WEB_BG`, `CONDUCTOR_WEB_PORT`,
`CONDUCTOR_SELF_RUN_ID`, `CONDUCTOR_BG_STDERR_LOG`, `CONDUCTOR_BG_STDOUT_LOG`,
`PYTHONUTF8`). `validate` and the running supervisor use the same parser, so
a file `validate` accepts is a file the supervisor accepts, and vice versa.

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
  `environment`, `env`, `cwd`, `skip_gates` (or, for a scheduled monitor,
  `gates`, or adding or removing `schedule`) stops the old run, then
  launches a replacement, only after the stop is confirmed. Changing
  `enabled`, `check_interval`, `restart`, or a scheduled monitor's cadence,
  `overlap`, `missed` or `pass_timeout` does not restart a healthy run.
- **Disable or remove.** The monitor's runs are stopped and nothing new is
  launched. Re-enabling starts it again with a fresh backoff.
- **Human gates.** Replacing a run waiting at a human gate waits until you
  answer the gate. A scheduled pass's saved `pass_timeout` deadline can
  still stop it automatically.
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
just causes a restart after the backoff. To keep it stopped, pause the
monitor first (`conductor service pause NAME`, which leaves its run alone but
launches nothing new), disable it in `service.yaml`, or stop the service. See
[Pausing, resuming and triggering](#pausing-resuming-and-triggering).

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

## Scheduled monitors

A monitor with a `schedule` runs one fresh *pass* per occurrence instead of
keeping one run alive. Each pass is a separate background run with its own
run id, dashboard and registry resolution, so a workflow published to a
registry is picked up at the next pass without restarting anything.

### The `service` extra

Scheduled monitors need the optional `service` extra (`croniter` for cron
arithmetic and `tzlocal` for the system time zone). Long-lived monitors do
not. Like the Fleet TUI's `tui` extra, the install command depends on how
Conductor was installed, so Conductor prints the one that works on your
machine:

| How you installed | Command |
| --- | --- |
| The install script | `uv tool install --force 'conductor-cli[tui,service] @ git+https://github.com/microsoft/conductor.git@v<version>'` (example with `tui` already installed; keep your recorded source and include **all** existing extras), or re-run the installer with `--extras service` (`$env:CONDUCTOR_INSTALL_EXTRAS = 'service'` on Windows) |
| A source checkout (`uv sync`) | `uv sync --inexact --extra service` |
| Anything else | `/path/to/conductor/python -m pip install 'conductor-cli[service]'` (use Conductor's interpreter and append ` @ <recorded-source>` inside the requirement when installed from a URL) |

The suggested command keeps any extras already installed (for example
`conductor-cli[tui,service]`), and the install scripts and `conductor update`
carry `service` forward across upgrades like every other extra.
Manual `uv tool install --force` replaces the requirement set: omitting an
existing extra removes it. Prefer the detected install hint rather than
copying an example without adapting its extras, source and interpreter.

Without the extra, a scheduled monitor is never silently skipped:

- `conductor service validate` and `conductor service install` refuse the
  configuration, naming each scheduled monitor and printing the install
  command:

  ```text
  $ conductor service validate
  Error: monitor 'nightly-triage' has a schedule, which needs the optional 'service' extra (croniter, tzlocal); it is not installed.
  Install with: uv tool install --force 'conductor-cli[service] @ git+https://github.com/microsoft/conductor.git@v<version>'
  ```

- A running supervisor logs the same error when it starts or reloads, and
  reports the monitor with status `error` (health `unavailable`) on every
  pass and in `conductor service status`, so `run --once` exits non-zero. It
  launches and stops nothing for that monitor and keeps its state; long-lived
  monitors in the same file keep running.
- A schedule's syntax is still checked without the extra; whether a cron
  expression can ever fire is checked once the extra is installed.

The supervisor reads `service.yaml` only when it changes, so after installing
the extra, restart it (`conductor service stop` then `conductor service
start`); upgrading with the install scripts already re-registers and
restarts it. Because a re-registration runs `conductor service install`, an
upgrade that would drop the extra while a scheduled monitor is configured
fails and restores the previous registration instead of registering a
supervisor that cannot run it.

```yaml
monitors:
  nightly-triage:
    workflow: triage@team
    cwd: ~/src/my-repo
    schedule: "0 2 * * *"       # or a duration such as 15m
    overlap: skip                # skip | queue
    missed: run_once             # run_once | skip
    gates: fail                  # fail | skip | wait
    pass_timeout: 1h             # optional
    restart:
      policy: always             # retry failed passes (always | on-failure | never)
      backoff_initial: 1m
      backoff_max: 30m
```

| Field | Default | Meaning |
| --- | --- | --- |
| `schedule` | — | A positive duration (at least `1s`), anchored at the moment the schedule was first enabled, or standard five-field cron expressions (`minute hour day-of-month month day-of-week`) separated by `;`. |
| `overlap` | `skip` | What happens to an occurrence that comes due while the previous pass is still running. `skip` records a visible skip and runs nothing; `queue` keeps one pending pass (later occurrences replace it) that starts when the running pass ends. |
| `missed` | `run_once` | Occurrences that came due while the supervisor was not running or the machine was asleep. `run_once` runs a single recovery pass for the latest one; `skip` skips them. A backlog is never replayed. |
| `gates` | `fail` | Human decision points in a pass. `fail` fails the pass with the rendered prompt; `skip` takes each gate's default, exactly like `skip_gates`; `wait` waits for someone to answer (in the dashboard or with `conductor gate respond`). |
| `pass_timeout` | none | A pass still running this long after it started is stopped and counted as a failure. |

### Cron syntax and time zones

Cron fields accept numbers, `*`, lists (`1,15`), ranges (`1-5`), steps
(`*/10`) and English month and day names (`JAN`, `MON-FRI`). When both day
fields are restricted, a day matching either one matches, as in standard
cron. Seconds or year fields, `@daily`-style macros and the `L`, `W`, `#`,
`?`, `H` and `R` extensions are rejected, as is an expression that can never
fire (`0 0 30 2 *`). Several expressions are one schedule: an instant that
matches more than one fires once.

Cron schedules follow the system's local time zone, including daylight-saving
rules, and pick up a time zone change at the next evaluation. Each matching
local wall-clock time fires once: when clocks go back, a repeated time such as
`30 1 * * *` fires at its first instant only (an hourly schedule skips the
repeated hour); when clocks go forward, a time inside the skipped hour fires
once, at the end of the gap. Duration schedules are fixed intervals of real
time and ignore daylight saving.

### When passes run

- **A new schedule starts at its next occurrence.** Enabling a monitor, or
  adding a schedule, never invents work for occurrences before that moment.
  A duration schedule is anchored at that moment.
- **Editing the schedule** (and only the schedule) restarts the cadence from
  the edit, without discarding a running pass, queued work or a pending
  retry. Editing inputs, metadata or other settings keeps the cadence.
- **Cadence is independent of how long passes take.** Occurrences are
  computed from the schedule, not from when the last pass ended.
- **Restarts and sleep.** After the supervisor starts, or after the machine
  wakes from sleep (a sleep that overshot its request by more than 30
  seconds), an occurrence more than a minute old counts as *missed*. A busy
  supervisor that is late because it was launching another monitor never
  counts as missed.
- **The clock moving backwards** never replays an occurrence that already ran.

### Failures, retries and health

A pass that fails (any outcome other than success, including a gate refused
under `gates: fail`, a timeout, a launch failure or a run that vanished)
counts as a failure. Under `restart.policy: always` or `on-failure`, the
failed occurrence is retried after the usual capped exponential backoff,
even between scheduled occurrences. A retry keeps the occurrence it is for
(its due time and missed flag) unless a newer occurrence has come due
meanwhile, in which case the two coalesce into one pending pass for the newer
occurrence. A pending pass never starts before an outstanding backoff
deadline. `never` records the failure without retrying; later occurrences
and already queued work still run.

A successful pass resets the failure count and is never repeated before the
next occurrence. Unlike long-lived monitors, uptime and `healthy_after` never
reset a scheduled monitor's failures: only a successful pass does.

The monitor is reported **degraded** when three consecutive occurrences come
due while a pass is still running, whether they were skipped or queued. The
count is of occurrences, not checks, and it resets when the blocking pass
ends. A monitor whose last pass failed is reported **failing** until a pass
succeeds.

### Pass timeouts

The deadline is fixed when a pass is launched or adopted, using the
`pass_timeout` configured then. Editing, adding or removing `pass_timeout`
affects subsequent passes only: it neither changes a saved deadline nor
adds one to an active pass that had no timeout.

When a pass outlives `pass_timeout`, the supervisor first checks whether it
has in fact finished (its terminal record exists); otherwise it records the
decision to stop it and stops it with the strict stop ladder. This is the
only automatic stop allowed while a run waits at a human gate. The pass's
identity must still be confirmed by its own dashboard, and only a confirmed
termination counts: a pass that cannot be identified or whose stop is not
confirmed is left running, blocks later passes, and is reported as
`stop-unconfirmed`. The timeout is counted exactly once, as a failure, even if
the supervisor crashes mid-stop.

The timeout is enforced by the supervisor, not by an operating-system
watchdog: while the supervisor is stopped, or busy launching or stopping
another monitor, enforcement is delayed.

### Gate policies

`gates: fail` is the default for scheduled monitors because an unattended
pass must not wait forever. The failure message includes the rendered gate,
questions, dialog or iteration-limit prompt, and is shown by `conductor
service status`. It is never absorbed by a dialog's fail-open handling or by
a parallel or `for_each` group with `failure_mode: continue_on_error`.

`gates: wait` is allowed, but without a `pass_timeout` a pass waiting at a
gate blocks every later occurrence until someone answers it, so `validate`
and `status` warn about it.

The same policies are available to any run with `conductor run --gates
fail|skip|wait`; see the [CLI reference](cli-reference.md#conductor-run).

### Pass completion and metadata

Each pass is launched with `--exit-on-completion`, so it ends (and writes its
terminal record) as soon as its workflow does, even with a dashboard open in
a browser. Besides the three ownership tags, every pass carries:

| Metadata | Value |
| --- | --- |
| `conductor_service_due_at` | The occurrence the pass ran for, as a local ISO 8601 timestamp with its UTC offset. |
| `conductor_service_missed` | `"true"` for a recovery pass after a missed occurrence, else `"false"`. |

These and the ownership tags are copied into the run's terminal record,
which is how `conductor fleet` groups a monitor's passes. See
[Fleet](fleet.md#service-monitors).

### Status of a scheduled monitor

`conductor service status` reports one of `idle` (waiting for the next
occurrence), `running`, `queued` (a pass is owed but has not started, for
example while another background run's ownership is unknown), `backoff`,
`pending`, `degraded` or `stop-unconfirmed`, plus the next occurrence, the
last success, the last outcome and error, the number of skipped occurrences
and the most recent one, and a running pass's timeout deadline. `--json`
reports the same under each monitor's `scheduled` object and `health`
(`healthy`, `failing` or `degraded`).

A paused scheduled monitor reports `paused` (or `stop-unconfirmed` while a
timed-out pass could not be stopped), with any held pass and backoff deadline;
see [Pausing, resuming and triggering](#pausing-resuming-and-triggering).

### Moving a looping workflow to a schedule

A workflow that loops (`wait` step, then route back to the top) can usually
become a single pass:

1. Remove the loop: route the last step to `$end` instead of back to the
   start, and drop the `wait` step.
2. Make the pass safe to repeat. A retry or a recovery pass can run the same
   work again, so a pass should check what is already done (an existing
   comment, a processed label) before acting. Scheduling coordinates passes
   safely across crashes, but it cannot make an external side effect happen
   exactly once.
3. Move the interval into `schedule` (`schedule: 5m` for a five-minute
   loop) and choose `overlap`, `missed` and `gates`.
4. Run `conductor service validate`; the supervisor picks up the edit and
   stops the old long-lived run before the first pass.

## Pausing, resuming and triggering

`conductor service trigger`, `pause` and `resume` change one monitor through
the running supervisor. They never edit `service.yaml` or the state file
themselves and never launch a workflow directly: they hand the supervisor a
request and report what it did. All three need a running supervisor for the
same `CONDUCTOR_HOME` (installed, or `conductor service run` in the
foreground). There is no offline mode: with the supervisor stopped they exit
`1` and point to `conductor service start`.

### Trigger

`conductor service trigger NAME` runs one pass of an enabled, scheduled,
unpaused monitor now, launched exactly like a scheduled pass: same launch
settings, inputs, environment, working directory, gate policy, ownership tags
and `--exit-on-completion`. The pass is stamped with the moment the request
was accepted as its `conductor_service_due_at` and `conductor_service_missed:
"false"`.

- **The cadence is not re-anchored.** A trigger does not reschedule regular
  occurrences. Normal occurrence accounting still advances the cursor and next
  occurrence, and already owed work coalesces with the triggered pass.
- **It is decided like any launch.** The supervisor first settles a pending
  launch and counts a pass that has just finished (so a pass that ended a
  moment ago does not block the trigger). It then refuses the requested manual
  pass while a launch is unresolved, a background run's ownership is
  unknown, runs it must stop have not stopped (including a timed-out pass
  whose stop is unconfirmed), or run discovery is incomplete. A refused
  trigger does not make the requested manual pass executable or discard a pass
  the schedule already owes; ordinary reconciliation side effects can still occur.
- **While a pass is running**, `overlap: skip` refuses the trigger
  (`already_running`, exit `1`) and `overlap: queue` queues one follow-up
  pass that starts when the running one ends. Repeated triggers coalesce into
  that one pass, and so does an occurrence that comes due meanwhile; the
  supervisor checks a cheap per-run hint about once a second, so the follow-up
  starts promptly even with a long `check_interval`.
- **Backoff is bypassed once.** A triggered pass starts even during restart
  backoff, including backoff caused by the failure of the pass it was queued
  behind. The failure count is kept, and if the triggered pass fails, its
  retry waits for backoff as usual.
- Continuous (long-lived) monitors are refused with `not_scheduled`, disabled
  monitors with `disabled`, paused ones with `paused`. If the latest edit of
  `service.yaml` is invalid the trigger is refused (`config_invalid`) rather
  than launched with the previous settings.

### Pause and resume

`conductor service pause NAME` stops the supervisor launching anything for the
monitor, until `conductor service resume NAME`. The pause is stored in
`state.json`, so it survives supervisor restarts, reboots and upgrades. Both
commands are idempotent: pausing a paused monitor or resuming a running one
succeeds and changes nothing.

Pausing inhibits launches, not supervision:

- **A running run or pass is not stopped.** It is still tracked, its end is
  counted, a pending launch is still resolved, and a scheduled pass's saved
  `pass_timeout` still applies. To stop it, use `conductor stop`.
- **Owed work is kept.** One queued pass or retry, with its occurrence,
  missed flag and absolute backoff deadline, stays as it was. If a pass fails
  while the monitor is paused, its one retry and backoff deadline are recorded
  as usual (under `always` or `on-failure`; `never` records only the failure),
  and an already queued pass is kept instead of adding a second one.
- **Schedule occurrences that come due while paused are discarded.** They
  create no work, skips or degradation, and are never caught up, even across
  supervisor restarts or with `missed: run_once`.

Resuming does not start a pass by itself. It advances the schedule through
the resume instant (the interval anchor is unchanged, so the cadence stays the
same) and then:

- a pass still owed from before or during the pause runs once its backoff
  deadline has passed. If that deadline passed while the monitor was paused,
  the pass may start immediately; if it is still in the future, it waits;
- a queued triggered pass keeps its one-time backoff bypass;
- with nothing owed, the monitor waits for its next occurrence;
- a long-lived monitor follows its restart policy and backoff again.

Pausing is not the same as `enabled: false`: disabling (or removing) a monitor
in `service.yaml` still stops its runs and drops its queued work, and a
disabled monitor stays paused if you re-enable it. A paused monitor keeps
being paused across edits of its launch settings; an edit still stops the
obsolete run, but no replacement starts until you resume. Removing the monitor
forgets its pause once its runs are gone.

### Output, exit codes and timeouts

Each command prints a short summary on stderr, or with `--json` one object on
stdout:

```json
{"ok": true, "action": "trigger", "monitor": "digest", "request_id": "3f84...",
 "outcome": "launched", "run_id": "7d17abdf", "code": null,
 "message": "launched run 7d17abdf", "executed": true}
```

| `outcome` | Meaning | Exit |
| --- | --- | --- |
| `launched`, `queued` | A pass started (`run_id`), or one will run after `run_id`. | `0` |
| `paused`, `resumed` | The pause was stored or cleared. | `0` |
| `already_paused`, `not_paused` | Nothing needed changing. | `0` |
| `refused` | The requested action was rejected; `code` says why. Reconciliation may still have side effects. | `1` |
| `failed` | The launch failed (`launch_failed`); a retry may be queued. | `1` |
| `unknown` | Whether a run started is not known (`launch_unconfirmed`, `indeterminate`, `interrupted`). | `1` |

`executed` classifies the requested action's outcome, not whether any state
mutated: it is `false` for a refusal, `null` for an unknown outcome and `true`
otherwise (including an idempotent success or failed launch). A refused manual
pass is not executable, even if ordinary reconciliation changed state.
Refusal codes are stable: `not_running`, `stale_endpoint`, `unsupported`,
`admission_timeout`, `cancelled` (the command was interrupted before the
supervisor took the request), `supervisor_stopped`, `unknown_monitor`, `disabled`,
`unavailable`, `not_scheduled`, `paused`, `already_running`,
`config_invalid`, `blocked`, `discovery_incomplete`, `state_error`,
`expired`, `stale_session`, `shutting_down`, `invalid_request` and
`io_error`.

The supervisor notices a request within about half a second while idle, but it
cannot interrupt a launch or stop already in progress. A command waits up to
30 seconds for the supervisor to take its request; only confirmed withdrawal
before admission permits `admission_timeout` and a nonexecution result. If
withdrawal fails, the outcome remains uncertain and may be `indeterminate`.
Once taken, the command waits up to 180 seconds for the outcome. A missing
outcome after that, or a supervisor that exits meanwhile, is reported as
`indeterminate`. A timeout does not cancel a claimed request: it may have
executed or may still execute. Check `conductor service status` for evidence,
but current status alone never establishes retry safety. Commands never retry
on their own, and a restarted
supervisor never replays a request sent to its predecessor.

A supervisor started by an older Conductor does not accept these requests:
the command reports `unsupported` while that supervisor's heartbeat is fresh.
Restart it (`conductor service stop`, then `start`) so it runs the installed
version. An older Conductor cannot read state containing a pause or a queued
trigger and refuses it rather than discarding it. Before downgrading, clear all
pauses and drain all outstanding queued manual triggers.

## Commands

| Command | What it does |
| --- | --- |
| `conductor service install [--force] [--no-start]` | Creates `service.yaml` from a template if it does not exist (never overwrites), validates it, registers the per-user supervisor and starts it. Refuses to replace a registration that supervises a different Conductor home unless `--force`. `--no-start` writes (or refreshes) the registration persistently disabled and stopped without starting it, even briefly; start it later with `conductor service start`. |
| `conductor service status [--json]` | Read-only: the service manager's state, the supervisor's heartbeat freshness, configuration errors, and per monitor the run, uptime, dashboard URL, failures, backoff and pending launches; for a scheduled monitor also its next occurrence, queued pass, last success and outcome, skips, timeout and health. Never prunes records. |
| `conductor service validate [PATH]` | Offline check of the configuration. |
| `conductor service trigger NAME [--json]` | Runs one pass of a scheduled monitor now through the running supervisor, or queues one behind a running pass under `overlap: queue`. See [Trigger](#trigger). |
| `conductor service pause NAME [--json]` | Stops launching the monitor (persistently) without stopping its run, keeping its owed pass and backoff. See [Pause and resume](#pause-and-resume). |
| `conductor service resume NAME [--json]` | Lets a paused monitor launch again; does not start a pass by itself. |
| `conductor service stop` | Stops the supervisor and disables it persistently (across logins and reboots). Monitor runs keep running. |
| `conductor service start` | Re-enables and starts the supervisor. |
| `conductor service uninstall [--stop-runs] [--force]` | Stops and removes the registration. Runs keep going unless `--stop-runs`, which waits for the supervisor to exit (it takes the supervisor's lock) and then strictly stops every tagged run. The configuration, state and logs are kept. |
| `conductor service run [--once]` | Runs the supervisor in the foreground (what the service manager runs). `--once` does one pass and exits; it respects backoff, pending launches and pauses, but serves no `trigger`/`pause`/`resume` requests. Refuses to run while another supervisor holds the lock for the same home. |

Exit codes for `run`: `0` success, `1` a pass that could not read its
evidence, `2` invalid configuration, `3` another supervisor is running.
For `run --once`, success means the reconciliation pass completed, not that
every monitor is running or ready: backoff, pending launches or monitor-level
problems can remain.

`status` is a reporting command, not a health probe: exit `0` means the report
was produced, even when it reports an unhealthy service. Automation should
inspect `status --json`, including `manager`, `supervisor`, `config_error`,
`discovery_error`, `problems`, `unknown_runs` and each monitor's status,
pending launch and errors. Each monitor row also carries its `description`
(`null` when none is set).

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
| `$CONDUCTOR_HOME/service/state.json` | Backoff, completion, last attempt, pending launches, pauses and queued triggers, including identifiers and diagnostic errors/reasons. |
| `$CONDUCTOR_HOME/service/heartbeat.json` | When the supervisor last looked and what it last did. |
| `$CONDUCTOR_HOME/service/supervisor.lock` | One supervisor per Conductor home. |
| `$CONDUCTOR_HOME/service/control.json` | The running supervisor's control endpoint (its pid and a per-run session id); removed when it stops cleanly. |
| `$CONDUCTOR_HOME/service/control/` | `trigger`/`pause`/`resume` requests and replies (`requests/`, `claimed/`, `replies/`); old replies are cleaned up after ten minutes. |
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
- **`trigger`, `pause` or `resume` says the supervisor is not running.** Start
  it (`conductor service start`, or `conductor service run`). `stale_endpoint`
  means a supervisor crashed without removing `service/control.json`; starting
  one replaces it. `admission_timeout` confirms that the request was withdrawn
  before admission, so the requested action was not executed; try again.
  Failed withdrawal leaves an uncertain outcome, which may be `indeterminate`.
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
5. Disable and re-enable a monitor. Pause a monitor with a live run: the run
   keeps going and nothing new launches, across a supervisor restart; resume
   it. Trigger a scheduled monitor and check the pass in `conductor status`.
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
