"""Service configuration: ``$CONDUCTOR_HOME/service.yaml``.

The file is parsed with a safe YAML loader into strict Pydantic models and
then normalized into immutable :class:`ServiceConfig` / :class:`MonitorConfig`
values. The same loader serves ``conductor service validate`` and the running
supervisor, so the two can never disagree; validation is offline and never
launches a workflow or contacts a registry.

Each monitor's *launch specification* (workflow reference, inputs, metadata,
provider, execution environment, environment overrides, working directory and
gate handling) is hashed. The hash is stamped on every run the supervisor
launches, which is how a later supervisor recognizes a run as current or
obsolete. ``enabled``, ``check_interval`` and ``restart`` are operational and
deliberately excluded: changing them must not restart a healthy run.

A monitor with a ``schedule`` is a *scheduled* monitor: instead of keeping one
long-lived run alive, the supervisor launches a fresh single pass at each
occurrence. Its hash additionally covers the scheduled execution mode and the
effective gate policy (both change how a pass behaves), but never the cadence,
``overlap``, ``missed`` or ``pass_timeout``, which are operational. An
unscheduled monitor's hash is computed exactly as before, so existing runs stay
current across an upgrade.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import math
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    StrictBool,
    StrictStr,
    field_validator,
)
from pydantic import ValidationError as PydanticValidationError

from conductor import duration
from conductor.exceptions import ConductorError
from conductor.gate_policy import GatePolicy
from conductor.service.metadata import (
    MONITOR_METADATA_KEY,
    RESERVED_METADATA_KEYS,
    RESERVED_METADATA_PREFIX,
    SERVICE_METADATA_KEY,
    SPEC_METADATA_KEY,
)
from conductor.service.schedule import (
    SERVICE_EXTRA,
    Schedule,
    ScheduleDependencyError,
    ScheduleError,
    missing_dependencies,
    parse_schedule,
)

CONFIG_FILE_NAME = "service.yaml"
SERVICE_DIR_NAME = "service"

__all__ = [
    "MONITOR_METADATA_KEY",
    "SERVICE_METADATA_KEY",
    "SPEC_METADATA_KEY",
]
_RESERVED_METADATA_PREFIX = RESERVED_METADATA_PREFIX

# Variables the background launcher and the supervisor own. An override would
# redirect the launch handoff, or (``CONDUCTOR_HOME``) make the run write its
# record where this supervisor cannot see it and so be launched again.
RESERVED_ENV_NAMES = frozenset(
    {
        "CONDUCTOR_HOME",
        "CONDUCTOR_WEB_BG",
        "CONDUCTOR_WEB_PORT",
        "CONDUCTOR_RUN_ID",
        "CONDUCTOR_SELF_RUN_ID",
        "CONDUCTOR_BG_STDERR_LOG",
        "CONDUCTOR_BG_STDOUT_LOG",
        "PYTHONUTF8",
    }
)

MONITOR_NAME_PATTERN = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
MAX_DESCRIPTION_CHARS = 2000

RestartPolicy = Literal["always", "on-failure", "never"]
OverlapPolicy = Literal["skip", "queue"]
MissedPolicy = Literal["run_once", "skip"]

DEFAULT_OVERLAP: OverlapPolicy = "skip"
DEFAULT_MISSED: MissedPolicy = "run_once"
DEFAULT_SCHEDULED_GATES: GatePolicy = "fail"
_SCHEDULED_ONLY_FIELDS = ("overlap", "missed", "gates", "pass_timeout")

DEFAULT_CHECK_INTERVAL = 60.0
MIN_CHECK_INTERVAL = 1.0
DEFAULT_RESTART_POLICY: RestartPolicy = "always"
DEFAULT_BACKOFF_INITIAL = 10.0
DEFAULT_BACKOFF_MAX = 1800.0
DEFAULT_HEALTHY_AFTER = 300.0

_YAML_SUFFIXES = (".yaml", ".yml")

DEFAULT_CONFIG_TEMPLATE = """\
# Conductor service configuration. See docs/service.md for the reference.
#
# Each monitor keeps one background run of a workflow alive. The supervisor
# re-reads this file while it runs; an invalid edit is reported by
# `conductor service status` and the last valid configuration stays active.
version: 1

defaults:
  check_interval: 60s
  restart:
    policy: always        # always | on-failure | never
    backoff_initial: 10s
    backoff_max: 30m
    healthy_after: 5m

monitors: {}
# monitors:
#   pr-monitor:
#     workflow: ./workflows/pr-monitor.yaml   # relative to cwd
#     cwd: ~/src/my-repo                      # relative to this file
#     inputs:
#       repo: owner/name
#
# A monitor with a `schedule` runs one fresh pass per occurrence instead of
# one long-lived run:
#   nightly-triage:
#     workflow: ./workflows/triage.yaml
#     schedule: "0 2 * * *"     # or a duration such as 15m
#     overlap: skip             # skip | queue (while a pass is still running)
#     missed: run_once          # run_once | skip (occurrences missed while down)
#     gates: fail               # fail | skip | wait (human decision points)
#     pass_timeout: 1h          # optional; stops a pass that runs longer
"""


class ServiceConfigError(ConductorError):
    """The service configuration file is missing, unreadable or invalid."""


def error_message(exc: BaseException) -> str:
    """The bare message of ``exc``, without a ``ConductorError``'s decorations."""
    if isinstance(exc, ConductorError) and exc.args:
        return str(exc.args[0])
    return str(exc)


def conductor_home() -> Path:
    """Return the absolute Conductor home (``$CONDUCTOR_HOME`` or ``~/.conductor``)."""
    raw = os.environ.get("CONDUCTOR_HOME")
    base = Path(raw).expanduser() if raw else Path.home() / ".conductor"
    return Path(os.path.abspath(base))


def config_path(home: Path) -> Path:
    """Return the service configuration path under ``home``."""
    return home / CONFIG_FILE_NAME


def service_dir(home: Path) -> Path:
    """Return the directory holding the service's state, lock and logs."""
    return home / SERVICE_DIR_NAME


def _positive_duration(value: Any) -> float:
    try:
        seconds = duration.parse_duration(value)
    except OverflowError:
        raise ValueError("duration must be positive and finite") from None
    if not math.isfinite(seconds) or seconds <= 0:
        raise ValueError(f"duration must be positive and finite, got {value!r}")
    return seconds


class _RestartModel(BaseModel):
    """A restart block; every field is optional so monitors inherit defaults."""

    model_config = ConfigDict(extra="forbid")

    policy: RestartPolicy | None = None
    backoff_initial: float | None = None
    backoff_max: float | None = None
    healthy_after: float | None = None

    @field_validator("backoff_initial", "backoff_max", "healthy_after", mode="before")
    @classmethod
    def _durations(cls, value: Any) -> Any:
        return None if value is None else _positive_duration(value)

    @field_validator("policy", mode="before")
    @classmethod
    def _policy_is_string(cls, value: Any) -> Any:
        if value is not None and not isinstance(value, str):
            raise ValueError("policy must be one of 'always', 'on-failure', 'never'")
        return value

    def check_combination(self) -> None:
        """Reject backoff settings stated alongside a policy that never restarts."""
        if self.policy == "never":
            stated = [
                name
                for name in ("backoff_initial", "backoff_max", "healthy_after")
                if getattr(self, name) is not None
            ]
            if stated:
                raise ValueError(
                    f"restart policy 'never' never restarts, so {', '.join(stated)} "
                    "has no effect; remove it or choose 'always' or 'on-failure'"
                )


class _DefaultsModel(BaseModel):
    model_config = ConfigDict(extra="forbid")

    check_interval: float = DEFAULT_CHECK_INTERVAL
    restart: _RestartModel = Field(default_factory=_RestartModel)

    @field_validator("check_interval", mode="before")
    @classmethod
    def _interval(cls, value: Any) -> float:
        return _check_interval(value)


class _MonitorModel(BaseModel):
    model_config = ConfigDict(extra="forbid")

    workflow: StrictStr
    description: StrictStr | None = None
    enabled: StrictBool = True
    inputs: dict[StrictStr, JsonValue] = Field(default_factory=dict)
    metadata: dict[StrictStr, StrictStr] = Field(default_factory=dict)
    provider: StrictStr | None = None
    environment: StrictStr | None = None
    env: dict[StrictStr, StrictStr] = Field(default_factory=dict)
    cwd: StrictStr | None = None
    skip_gates: StrictBool = False
    check_interval: float | None = None
    restart: _RestartModel | None = None
    schedule: StrictStr | int | float | None = None
    overlap: OverlapPolicy | None = None
    missed: MissedPolicy | None = None
    gates: GatePolicy | None = None
    pass_timeout: float | None = None

    @field_validator("schedule", mode="before")
    @classmethod
    def _schedule(cls, value: Any) -> Any:
        if value is None:
            return None
        if isinstance(value, bool) or not isinstance(value, str | int | float):
            raise ValueError("schedule must be a duration like '15m' or a cron expression")
        try:
            # Shape only here; whether it can fire needs the `service` extra and is
            # checked when the monitor is resolved.
            parse_schedule(value, syntax_only=True)
        except ScheduleError as exc:
            raise ValueError(str(exc)) from None
        return value

    @field_validator("pass_timeout", mode="before")
    @classmethod
    def _pass_timeout(cls, value: Any) -> Any:
        return None if value is None else _positive_duration(value)

    @field_validator("overlap", "missed", "gates", mode="before")
    @classmethod
    def _policy_strings(cls, value: Any) -> Any:
        if value is not None and not isinstance(value, str):
            raise ValueError("must be a string")
        return value

    @field_validator("workflow")
    @classmethod
    def _workflow(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("workflow must not be empty")
        return value

    @field_validator("check_interval", mode="before")
    @classmethod
    def _interval(cls, value: Any) -> Any:
        return None if value is None else _check_interval(value)

    @field_validator("inputs")
    @classmethod
    def _inputs(cls, value: dict[str, Any]) -> dict[str, Any]:
        _reject_non_finite(value, "inputs")
        return value

    @field_validator("metadata")
    @classmethod
    def _metadata(cls, value: dict[str, str]) -> dict[str, str]:
        for key in value:
            if not key:
                raise ValueError("metadata keys must not be empty")
            if key.startswith(_RESERVED_METADATA_PREFIX):
                raise ValueError(
                    f"metadata key {key!r} is reserved: keys starting with "
                    f"{_RESERVED_METADATA_PREFIX!r} belong to the service, which stamps "
                    + ", ".join(RESERVED_METADATA_KEYS)
                )
        return value

    @field_validator("env")
    @classmethod
    def _env(cls, value: dict[str, str]) -> dict[str, str]:
        seen: dict[str, str] = {}
        for key, item in value.items():
            if not key or "=" in key or "\0" in key:
                raise ValueError(f"environment variable name {key!r} is invalid")
            if "\0" in item:
                raise ValueError(f"environment variable {key!r} contains a NUL character")
            folded = key.upper()
            if folded in RESERVED_ENV_NAMES:
                raise ValueError(
                    f"environment variable {key!r} is owned by the service and the "
                    "background launcher and cannot be overridden"
                )
            if folded in seen:
                raise ValueError(
                    f"environment variables {seen[folded]!r} and {key!r} differ only in case"
                )
            seen[folded] = key
        return value

    @field_validator("description")
    @classmethod
    def _description(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if len(value) > MAX_DESCRIPTION_CHARS:
            raise ValueError(f"description must be at most {MAX_DESCRIPTION_CHARS} characters")
        return value.strip() or None

    @field_validator("provider", "environment", "cwd")
    @classmethod
    def _non_empty(cls, value: str | None) -> str | None:
        if value is not None and not value.strip():
            raise ValueError("must not be empty when given")
        return value


class _ServiceFileModel(BaseModel):
    model_config = ConfigDict(extra="forbid")

    version: Literal[1] = 1
    defaults: _DefaultsModel = Field(default_factory=_DefaultsModel)
    monitors: dict[StrictStr, _MonitorModel] = Field(default_factory=dict)

    @field_validator("monitors", mode="before")
    @classmethod
    def _monitors(cls, value: Any) -> Any:
        if value is None:
            return {}
        if isinstance(value, dict):
            for name in value:
                if not isinstance(name, str) or not MONITOR_NAME_PATTERN.match(name):
                    raise ValueError(
                        f"monitor name {name!r} must be 1-64 letters, digits, '-' or '_'"
                    )
        return value


def _check_interval(value: Any) -> float:
    seconds = _positive_duration(value)
    if seconds < MIN_CHECK_INTERVAL:
        raise ValueError(f"check_interval must be at least {MIN_CHECK_INTERVAL:g}s")
    return seconds


def _reject_non_finite(value: Any, where: str) -> None:
    if isinstance(value, float) and not math.isfinite(value):
        raise ValueError(f"{where} contains a non-finite number, which JSON cannot carry")
    if isinstance(value, dict):
        for key, item in value.items():
            _reject_non_finite(item, f"{where}.{key}")
    elif isinstance(value, list):
        for index, item in enumerate(value):
            _reject_non_finite(item, f"{where}[{index}]")


@dataclass(frozen=True)
class RestartConfig:
    """Resolved restart policy for one monitor."""

    policy: RestartPolicy
    backoff_initial: float
    backoff_max: float
    healthy_after: float

    def backoff(self, failures: int) -> float:
        """Capped exponential delay before attempt ``failures + 1``."""
        if failures <= 0:
            return 0.0
        exponent = min(failures - 1, 60)
        return min(self.backoff_initial * (2.0**exponent), self.backoff_max)


@dataclass(frozen=True)
class LaunchSpec:
    """The normalized, hashable description of how a monitor's run is launched.

    Attributes:
        workflow: Absolute path for a local workflow, else the registry or
            ``oci://`` reference exactly as written.
        workflow_kind: ``"file"``, ``"registry"`` or ``"oci"``.
        inputs: Typed workflow inputs (JSON-compatible).
        metadata: User metadata; the service's own keys are added at launch.
        provider: Provider override, or ``None``.
        environment: Execution environment name, or an absolute path when the
            configuration gave a path.
        env: Environment variable overrides for the run only.
        cwd: Absolute working directory of the run.
        skip_gates: Whether human gates auto-select their first option.
        gates: The effective gate policy of a scheduled pass; ``None`` for an
            unscheduled monitor, whose gate handling is ``skip_gates`` alone.
        scheduled: Whether each launch is a scheduled single pass.
    """

    workflow: str
    workflow_kind: Literal["file", "registry", "oci"]
    inputs: dict[str, Any]
    metadata: dict[str, str]
    provider: str | None
    environment: str | None
    env: dict[str, str]
    cwd: str
    skip_gates: bool
    spec_hash: str = field(default="", compare=False)
    gates: GatePolicy | None = None
    scheduled: bool = False

    def canonical(self) -> dict[str, Any]:
        """Return the JSON-compatible form that :attr:`spec_hash` digests.

        An unscheduled monitor's form is unchanged from earlier releases, so its
        hash, and therefore its running run, survives an upgrade.
        """
        canonical = self._legacy_canonical()
        if self.scheduled:
            canonical["execution"] = "scheduled-pass"
            canonical["gates"] = self.gates
        return canonical

    def _legacy_canonical(self) -> dict[str, Any]:
        return {
            "workflow": self.workflow,
            "workflow_kind": self.workflow_kind,
            "inputs": self.inputs,
            "metadata": self.metadata,
            "provider": self.provider,
            "environment": self.environment,
            "env": self.env,
            "cwd": self.cwd,
            "skip_gates": self.skip_gates,
        }


def _hash_spec(canonical: dict[str, Any]) -> str:
    encoded = json.dumps(
        canonical, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False
    )
    return hashlib.sha256(encoded.encode("ascii")).hexdigest()[:16]


@dataclass(frozen=True)
class ScheduleConfig:
    """How a scheduled monitor's passes are timed.

    Attributes:
        schedule: The validated cadence.
        overlap: ``skip`` or ``queue`` an occurrence that comes due while a pass runs.
        missed: ``run_once`` (one recovery pass) or ``skip`` for occurrences missed while
            the supervisor was not running or the machine was suspended.
        pass_timeout: Seconds a pass may run before it is stopped, or ``None``.
    """

    schedule: Schedule
    overlap: OverlapPolicy = DEFAULT_OVERLAP
    missed: MissedPolicy = DEFAULT_MISSED
    pass_timeout: float | None = None

    @property
    def key(self) -> str:
        """The cadence identity; changing it resets the schedule's anchor."""
        return self.schedule.key


@dataclass(frozen=True)
class MonitorConfig:
    """One resolved monitor.

    Attributes:
        scheduled: The schedule of a single-pass monitor; ``None`` for a long-lived one.
        unavailable: Why a scheduled monitor cannot run here (the optional ``service``
            extra is missing), else ``None``. Its schedule is then only syntax-checked and
            must not be evaluated; ``validate`` and ``install`` refuse it and the supervisor
            reports it as an error without touching it.
        description: What the monitor does, for people and dashboards. Not part of the
            launch spec, so editing it never relaunches a run.
    """

    name: str
    enabled: bool
    spec: LaunchSpec
    check_interval: float
    restart: RestartConfig
    scheduled: ScheduleConfig | None = None
    unavailable: str | None = None
    description: str | None = None


@dataclass(frozen=True)
class ServiceConfig:
    """A validated service configuration.

    Attributes:
        path: The file it was read from.
        monitors: Monitors keyed by name, in file order.
        digest: SHA-256 of the raw file bytes, used to detect edits.
    """

    path: Path
    monitors: dict[str, MonitorConfig]
    digest: str

    def check_interval(self) -> float:
        """The shortest interval any enabled monitor asks for."""
        intervals = [m.check_interval for m in self.monitors.values() if m.enabled]
        return min(intervals) if intervals else DEFAULT_CHECK_INTERVAL


def _absolute(value: str, base: Path) -> str:
    """Expand ``~`` and anchor ``value`` at ``base``, lexically (symlinks preserved)."""
    path = Path(value).expanduser()
    if not path.is_absolute():
        path = base / path
    return os.path.normpath(str(path))


def _classify_workflow(ref: str, cwd: str) -> tuple[Literal["file", "registry", "oci"], str]:
    """Mirror ``registry.resolver.resolve_ref``'s file heuristic, anchored at ``cwd``.

    The resolver checks existence against the process working directory; a
    supervisor's own working directory is meaningless, so a bare name counts
    as a file only when it names a file in the monitor's ``cwd``. Registry
    references are kept verbatim and resolved only when launching.
    """
    from conductor.filesystem import is_file_strict

    if ref.startswith("oci://"):
        return "oci", ref
    if "@" in ref:
        return "registry", ref
    if (
        "/" in ref
        or "\\" in ref
        or ref.startswith("~")
        or Path(ref).suffix.lower() in _YAML_SUFFIXES
    ):
        return "file", _absolute(ref, Path(cwd))
    candidate = Path(cwd) / ref
    try:
        if is_file_strict(candidate):
            return "file", os.path.normpath(str(candidate))
    except OSError as exc:
        raise ValueError(
            f"could not inspect local workflow candidate {candidate}: {exc}. "
            "Restore filesystem access or specify the intended source explicitly "
            "(a file path such as './flow' or a registry reference with '@source')."
        ) from None
    return "registry", ref


def _resolve_restart(defaults: _RestartModel, own: _RestartModel | None) -> RestartConfig:
    def pick(name: str, fallback: Any) -> Any:
        if own is not None and getattr(own, name) is not None:
            return getattr(own, name)
        if getattr(defaults, name) is not None:
            return getattr(defaults, name)
        return fallback

    restart = RestartConfig(
        policy=pick("policy", DEFAULT_RESTART_POLICY),
        backoff_initial=pick("backoff_initial", DEFAULT_BACKOFF_INITIAL),
        backoff_max=pick("backoff_max", DEFAULT_BACKOFF_MAX),
        healthy_after=pick("healthy_after", DEFAULT_HEALTHY_AFTER),
    )
    if restart.backoff_initial > restart.backoff_max:
        raise ValueError(
            f"backoff_initial ({restart.backoff_initial:g}s) must not exceed "
            f"backoff_max ({restart.backoff_max:g}s)"
        )
    return restart


def _resolve_monitor(
    name: str, model: _MonitorModel, defaults: _DefaultsModel, config_dir: Path
) -> MonitorConfig:
    from conductor.config.environment import is_path_reference

    cwd = _absolute(model.cwd, config_dir) if model.cwd is not None else str(config_dir)
    kind, workflow = _classify_workflow(model.workflow, cwd)
    environment = model.environment
    if environment is not None and is_path_reference(environment):
        environment = _absolute(environment, Path(cwd))
    if model.restart is not None:
        model.restart.check_combination()
    scheduled: ScheduleConfig | None = None
    gates: GatePolicy | None = None
    unavailable: str | None = None
    if model.schedule is None:
        stated = [name for name in _SCHEDULED_ONLY_FIELDS if getattr(model, name) is not None]
        if stated:
            raise ValueError(
                f"{', '.join(stated)} only applies to a scheduled monitor; add a `schedule` "
                "or remove it (an unscheduled monitor uses `skip_gates`)"
            )
    else:
        if model.skip_gates and model.gates is not None:
            raise ValueError(
                f"skip_gates and gates: {model.gates} are ambiguous together; "
                "use only `gates` (skip_gates: true is the same as gates: skip)"
            )
        gates = model.gates or ("skip" if model.skip_gates else DEFAULT_SCHEDULED_GATES)
        missing = missing_dependencies()
        if missing:
            unavailable = (
                f"monitor {name!r} has a schedule, which needs the optional "
                f"'{SERVICE_EXTRA}' extra ({', '.join(missing)}); it is not installed"
            )
        try:
            schedule = parse_schedule(model.schedule, syntax_only=bool(missing))
        except ScheduleDependencyError as exc:
            unavailable = f"monitor {name!r}: {exc}"
            schedule = parse_schedule(model.schedule, syntax_only=True)
        except ScheduleError as exc:
            raise ValueError(str(exc)) from None
        scheduled = ScheduleConfig(
            schedule=schedule,
            overlap=model.overlap or DEFAULT_OVERLAP,
            missed=model.missed or DEFAULT_MISSED,
            pass_timeout=model.pass_timeout,
        )
    spec = LaunchSpec(
        workflow=workflow,
        workflow_kind=kind,
        inputs=json.loads(json.dumps(model.inputs, allow_nan=False)),
        metadata=dict(sorted(model.metadata.items())),
        provider=model.provider,
        environment=environment,
        env=dict(sorted(model.env.items())),
        cwd=cwd,
        skip_gates=gates == "skip" if scheduled is not None else model.skip_gates,
        gates=gates,
        scheduled=scheduled is not None,
    )
    spec = dataclasses.replace(spec, spec_hash=_hash_spec(spec.canonical()))
    return MonitorConfig(
        name=name,
        enabled=model.enabled,
        spec=spec,
        check_interval=(
            model.check_interval if model.check_interval is not None else defaults.check_interval
        ),
        restart=_resolve_restart(defaults.restart, model.restart),
        scheduled=scheduled,
        unavailable=unavailable,
        description=model.description,
    )


def _format_pydantic(exc: PydanticValidationError) -> list[str]:
    problems = []
    for err in exc.errors():
        location = ".".join(str(part) for part in err["loc"]) or "<root>"
        message = err["msg"]
        if err["type"] == "extra_forbidden":
            message = "unknown field"
        problems.append(f"{location}: {message}")
    return problems


def parse_config(text: str, path: Path) -> ServiceConfig:
    """Parse and normalize configuration ``text`` that was read from ``path``.

    Raises:
        ServiceConfigError: For invalid YAML, duplicate keys, unknown fields,
            bad durations, reserved keys, or an invalid restart combination.
    """
    from ruamel.yaml import YAML
    from ruamel.yaml.error import YAMLError

    try:
        data = YAML(typ="safe", pure=True).load(text)
    except (YAMLError, ValueError, OverflowError) as exc:
        raise ServiceConfigError(f"Invalid service configuration {path}: {exc}") from None
    if data is None:
        raise ServiceConfigError(
            f"Service configuration {path} is empty.",
            suggestion="Write `monitors: {}` to supervise nothing.",
        )
    if not isinstance(data, dict):
        raise ServiceConfigError(f"Service configuration {path} must be a mapping.")
    try:
        model = _ServiceFileModel.model_validate(data)
    except PydanticValidationError as exc:
        problems = _format_pydantic(exc)
        raise ServiceConfigError(
            f"Invalid service configuration {path}: " + "; ".join(problems)
        ) from None

    problems: list[str] = []
    try:
        model.defaults.restart.check_combination()
    except ValueError as exc:
        problems.append(f"defaults.restart: {exc}")

    config_dir = Path(os.path.abspath(path.parent))
    monitors: dict[str, MonitorConfig] = {}
    for name, monitor in model.monitors.items():
        try:
            monitors[name] = _resolve_monitor(name, monitor, model.defaults, config_dir)
        except ValueError as exc:
            problems.append(f"monitors.{name}: {exc}")
    if problems:
        raise ServiceConfigError(f"Invalid service configuration {path}: " + "; ".join(problems))
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
    return ServiceConfig(path=path, monitors=monitors, digest=digest)


def read_config_text(path: Path) -> str:
    """Read the configuration file, raising :class:`ServiceConfigError` on failure.

    A missing file is an error, never an empty monitor list: removing the
    file must not read as "stop supervising everything".
    """
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        raise ServiceConfigError(
            f"Service configuration {path} does not exist.",
            suggestion="Run `conductor service install` to create it.",
        ) from None
    except OSError as exc:
        raise ServiceConfigError(f"Could not read service configuration {path}: {exc}") from None
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        raise ServiceConfigError(f"Service configuration {path} is not valid UTF-8.") from None


def load_config(path: Path) -> ServiceConfig:
    """Read and validate the configuration at ``path``."""
    return parse_config(read_config_text(path), path)


def service_extra_hint() -> str:
    """The command that installs the ``service`` extra for this Conductor."""
    from conductor.install_hint import install_command

    return install_command("service")


def unavailable_monitors(config: ServiceConfig) -> dict[str, str]:
    """Monitors that cannot run here, with why (each scheduled monitor, without the extra)."""
    return {
        name: monitor.unavailable
        for name, monitor in config.monitors.items()
        if monitor.unavailable is not None
    }


def unavailable_message(reason: str) -> str:
    """``reason`` with the install command appended, for status and supervisor reports."""
    return f"{reason}. Install it with: {service_extra_hint()}"


def require_available(config: ServiceConfig) -> None:
    """Refuse a configuration with a monitor that cannot run here.

    Raises:
        ServiceConfigError: Naming every such monitor, with the install command as the
            suggestion.
    """
    problems = unavailable_monitors(config)
    if problems:
        raise ServiceConfigError(
            f"Service configuration {config.path} cannot run here: " + "; ".join(problems.values()),
            suggestion=f"Install with: {service_extra_hint()}",
        )


def config_warnings(config: ServiceConfig) -> list[str]:
    """Return non-fatal problems ``validate`` and ``status`` should mention.

    Missing local paths are warnings, not errors: one monitor's absent
    workflow must not invalidate every other monitor.
    """
    from conductor.filesystem import is_dir_strict, is_file_strict

    warnings: list[str] = []
    for monitor in config.monitors.values():
        spec = monitor.spec
        try:
            if not is_dir_strict(Path(spec.cwd)):
                warnings.append(f"{monitor.name}: working directory {spec.cwd} does not exist")
            if spec.workflow_kind == "file" and not is_file_strict(Path(spec.workflow)):
                warnings.append(f"{monitor.name}: workflow {spec.workflow} does not exist")
        except OSError as exc:
            warnings.append(f"{monitor.name}: could not check paths ({exc})")
        scheduled = monitor.scheduled
        if (
            monitor.enabled
            and scheduled is not None
            and spec.gates == "wait"
            and scheduled.pass_timeout is None
        ):
            warnings.append(
                f"{monitor.name}: gates: wait has no pass_timeout, so a pass waiting at a "
                "human gate blocks every later occurrence until someone answers it"
            )
    return warnings
