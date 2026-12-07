"""Schedules for single-pass service monitors: fixed intervals and five-field cron unions.

A schedule is either a positive duration (``15m``: every fifteen minutes, anchored at the
instant the schedule was enabled) or a semicolon-separated union of standard five-field cron
expressions (``0 9 * * 1-5; 30 17 * * 1-5``) evaluated in the system's local timezone.

The functions here are pure: the caller supplies every instant (epoch seconds) and, for tests,
the timezone. Nothing enumerates an unbounded range: "latest occurrence in a window" is one
backwards step per expression, "next occurrence" one forward step, and counting stops at a
caller-supplied limit, so a month of supervisor downtime costs the same as a minute.

Cron semantics:

- Fields are minute, hour, day of month, month and day of week, with ``*``, lists, ranges,
  steps and English month/day names. When both day fields are restricted a day matching
  either one matches (standard cron). Seconds or year fields, ``@daily``-style macros and the
  ``L``/``W``/``#``/``?``/``H``/``R`` extensions are rejected.
- Expressions match *local wall-clock time* in the system timezone (an IANA zone from
  ``tzlocal``, so DST rules apply; never a fixed-offset snapshot). Each matching wall-clock
  time fires once: during a DST fall-back hour a repeated wall time fires only at its first
  instant, and a wall time skipped by a spring-forward gap fires once, at the end of the gap.
- Simultaneous matches of several expressions are one occurrence.

``croniter`` and ``tzlocal`` come from the optional ``service`` extra and are imported only
where a cron schedule is validated or evaluated, so Conductor (and every long-lived service
monitor) works without them. :func:`missing_dependencies` reports their absence without
importing them; a scheduled monitor is refused when they are missing (see
``service/config.py``).
"""

from __future__ import annotations

import importlib.util
import math
import re
from dataclasses import dataclass
from datetime import UTC, datetime, tzinfo
from typing import Literal

from conductor import duration

MIN_INTERVAL_SECONDS = 1.0
"""The shortest interval schedule."""

_MAX_YEARS_BETWEEN_MATCHES = 10
"""Bound on one cron search; a schedule with no match in this span is rejected as impossible."""

_FOLD_SKIP_LIMIT = 24 * 60 + 1
"""Bound on consecutive repeated-wall-time candidates skipped in one search.

A DST fall-back repeats at most a couple of hours, and a cron expression matches at most once a
minute, so a search crossing the repeated hours skips at most a few hundred candidates. The
bound is a day of minutes so that no real time zone can exhaust it."""

_NUMERIC_FIELD = re.compile(r"^[0-9*,/\-]+$")
_MONTH_FIELD = re.compile(r"^(?:[0-9*,/\-]|jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)+$")
_DOW_FIELD = re.compile(r"^(?:[0-9*,/\-]|sun|mon|tue|wed|thu|fri|sat)+$")
_FIELD_NAMES = ("minute", "hour", "day of month", "month", "day of week")


SERVICE_EXTRA = "service"
"""The optional extra that provides the scheduling dependencies."""

SCHEDULE_DEPENDENCIES = ("croniter", "tzlocal")
"""Distributions a schedule needs, provided by the ``service`` extra."""


class ScheduleError(ValueError):
    """A schedule is malformed or can never fire."""


class ScheduleDependencyError(ScheduleError):
    """The optional ``service`` extra that schedules need is not installed."""


def missing_dependencies() -> list[str]:
    """Return the scheduling dependencies that cannot be imported, without importing them."""
    missing: list[str] = []
    for name in SCHEDULE_DEPENDENCIES:
        try:
            found = importlib.util.find_spec(name) is not None
        except (ImportError, ValueError):
            # ValueError: an entry in sys.modules without a spec (e.g. set to None).
            found = False
        if not found:
            missing.append(name)
    return missing


def _dependency_error(exc: BaseException | None = None) -> ScheduleDependencyError:
    names = missing_dependencies() or list(SCHEDULE_DEPENDENCIES)
    detail = f" ({exc})" if exc is not None else ""
    return ScheduleDependencyError(
        f"schedules need the optional '{SERVICE_EXTRA}' extra ({', '.join(names)}), "
        f"which is not installed{detail}"
    )


def local_zone() -> tzinfo:
    """Refresh the system's DST-aware timezone at each cron evaluation."""
    try:
        import tzlocal
    except ImportError as exc:
        raise _dependency_error(exc) from exc

    return tzlocal.reload_localzone()


@dataclass(frozen=True)
class Schedule:
    """A validated schedule.

    Attributes:
        kind: ``interval`` or ``cron``.
        interval: Seconds between occurrences, for an interval schedule.
        expressions: Normalized, de-duplicated cron expressions, for a cron schedule.
        tz: Fixed timezone for cron evaluation (tests); ``None`` means the system zone,
            resolved at each evaluation so a system timezone change is honored.
    """

    kind: Literal["interval", "cron"]
    interval: float | None = None
    expressions: tuple[str, ...] = ()
    tz: tzinfo | None = None

    @property
    def key(self) -> str:
        """A canonical identity: equal keys mean the same cadence."""
        if self.kind == "interval":
            return f"every {self._period()!r}s"
        return "cron " + "; ".join(self.expressions)

    def describe(self) -> str:
        """Human description for status and validation output."""
        if self.kind == "interval":
            return f"every {_fmt_interval(self.interval or 0.0)}"
        return "; ".join(self.expressions)

    # -- occurrences ---------------------------------------------------

    def next_after(self, after: float, *, anchor: float) -> float:
        """The first occurrence strictly after ``after``.

        Args:
            after: Epoch seconds.
            anchor: The interval anchor (the instant the schedule was enabled); ignored by cron.

        Raises:
            ScheduleError: When a cron schedule has no occurrence within the search bound.
        """
        if self.kind == "interval":
            period = self._period()
            if after < anchor:
                return anchor + period
            steps = math.floor((after - anchor) / period) + 1
            candidate = anchor + max(steps, 1) * period
            while candidate <= after:
                candidate += period
            return candidate
        zone = self._zone()
        return min(_cron_next(expr, after, zone) for expr in self.expressions)

    def latest_in(self, after: float, upto: float, *, anchor: float) -> float | None:
        """The latest occurrence ``o`` with ``after < o <= upto``, or ``None``."""
        if upto <= after:
            return None
        if self.kind == "interval":
            period = self._period()
            if upto < anchor + period:
                return None
            candidate = anchor + math.floor((upto - anchor) / period) * period
            while candidate > upto:
                candidate -= period
            return candidate if candidate > after and candidate > anchor else None
        zone = self._zone()
        found = [_cron_latest(expr, upto, zone) for expr in self.expressions]
        latest = max((o for o in found if o is not None), default=None)
        return latest if latest is not None and latest > after else None

    def count_in(self, after: float, upto: float, *, anchor: float, limit: int) -> int:
        """How many occurrences fall in ``(after, upto]``, counting at most ``limit``."""
        count = 0
        cursor = after
        while count < limit:
            try:
                nxt = self.next_after(cursor, anchor=anchor)
            except ScheduleError:
                break
            if nxt > upto:
                break
            count += 1
            cursor = nxt
        return count

    def _period(self) -> float:
        assert self.interval is not None
        return self.interval

    def _zone(self) -> tzinfo:
        return self.tz if self.tz is not None else local_zone()


def _fmt_interval(seconds: float) -> str:
    for unit, size in (("h", 3600.0), ("m", 60.0)):
        if seconds >= size and seconds % size == 0:
            return f"{seconds / size:g}{unit}"
    return f"{seconds:g}s"


# -- cron arithmetic ----------------------------------------------------


def _is_repeated_wall_time(moment: datetime, zone: tzinfo) -> bool:
    """Whether ``moment`` is the second instant of a wall time a DST fall-back repeats."""
    wall = moment.astimezone(zone).replace(tzinfo=None)
    first = wall.replace(fold=0, tzinfo=zone).timestamp()
    return first < moment.timestamp() - 1e-6 and (
        datetime.fromtimestamp(first, zone).replace(tzinfo=None) == wall
    )


def _croniter_module() -> object:
    try:
        import croniter
    except ImportError as exc:
        raise _dependency_error(exc) from exc
    return croniter


def _cron(expr: str, start: datetime) -> object:
    croniter = _croniter_module().croniter  # type: ignore[attr-defined]

    return croniter(expr, start, max_years_between_matches=_MAX_YEARS_BETWEEN_MATCHES)


def _cron_next(expr: str, after: float, zone: tzinfo) -> float:
    bad_date = _croniter_module().CroniterBadDateError  # type: ignore[attr-defined]

    try:
        iterator = _cron(expr, datetime.fromtimestamp(after, zone))
        for _ in range(_FOLD_SKIP_LIMIT):
            candidate: datetime = iterator.get_next(datetime)  # type: ignore[attr-defined]
            if candidate.timestamp() > after and not _is_repeated_wall_time(candidate, zone):
                return candidate.timestamp()
    except (bad_date, ValueError, OverflowError) as exc:
        raise ScheduleError(f"cron expression {expr!r} has no upcoming occurrence") from exc
    raise ScheduleError(f"cron expression {expr!r} has no upcoming occurrence")


def _cron_latest(expr: str, upto: float, zone: tzinfo) -> float | None:
    bad_date = _croniter_module().CroniterBadDateError  # type: ignore[attr-defined]

    try:
        # croniter steps back strictly before its start; start just after ``upto`` so an
        # occurrence exactly at ``upto`` counts.
        iterator = _cron(expr, datetime.fromtimestamp(upto + 0.001, zone))
        for _ in range(_FOLD_SKIP_LIMIT):
            candidate: datetime = iterator.get_prev(datetime)  # type: ignore[attr-defined]
            if candidate.timestamp() <= upto and not _is_repeated_wall_time(candidate, zone):
                return candidate.timestamp()
    except (bad_date, ValueError, OverflowError):
        return None
    return None


# -- parsing ------------------------------------------------------------


def _validate_cron(expr: str, *, syntax_only: bool = False) -> str:
    fields = expr.split()
    if len(fields) != 5:
        raise ScheduleError(
            f"cron expression {expr!r} must have exactly five fields "
            "(minute hour day-of-month month day-of-week)"
        )
    patterns = (_NUMERIC_FIELD, _NUMERIC_FIELD, _NUMERIC_FIELD, _MONTH_FIELD, _DOW_FIELD)
    for name, field_text, pattern in zip(_FIELD_NAMES, fields, patterns, strict=True):
        if not pattern.match(field_text.lower()):
            raise ScheduleError(
                f"cron expression {expr!r}: {name} field {field_text!r} uses unsupported "
                "syntax (only numbers, names, '*', ',', '-' and '/' are allowed)"
            )
    normalized = " ".join(fields)
    if syntax_only:
        return normalized
    croniter = _croniter_module().croniter  # type: ignore[attr-defined]

    if not croniter.is_valid(normalized):
        raise ScheduleError(f"cron expression {expr!r} is not valid")
    return normalized


def parse_schedule(
    value: object,
    *,
    tz: tzinfo | None = None,
    now: float | None = None,
    syntax_only: bool = False,
) -> Schedule:
    """Parse and validate a schedule.

    Args:
        value: A duration (number of seconds or ``"15m"``-style string), or a string of one
            or more five-field cron expressions separated by ``;``.
        tz: Fixed timezone for cron evaluation; ``None`` means the system zone.
        now: Reference instant for the "can ever fire" check (default: the current time).
        syntax_only: Check only what needs no optional dependency (the field shapes), so a
            schedule can be described when the ``service`` extra is missing. Such a schedule
            must not be evaluated.

    Raises:
        ScheduleDependencyError: When a cron schedule needs the missing ``service`` extra.
        ScheduleError: When the value is malformed, non-positive, or can never fire.
    """
    if isinstance(value, bool) or not isinstance(value, int | float | str):
        raise ScheduleError("schedule must be a duration like '15m' or a cron expression")
    if isinstance(value, str) and not value.strip():
        raise ScheduleError("schedule must not be empty")
    if isinstance(value, int | float) or not _looks_like_cron(value):
        try:
            seconds = duration.parse_duration(value)
        except (ValueError, OverflowError) as exc:
            raise ScheduleError(
                f"schedule {value!r} is neither a duration like '15m' nor a five-field "
                "cron expression"
            ) from exc
        if not math.isfinite(seconds) or seconds < MIN_INTERVAL_SECONDS:
            raise ScheduleError(
                f"schedule interval must be at least {MIN_INTERVAL_SECONDS:g}s, got {value!r}"
            )
        return Schedule(kind="interval", interval=seconds)

    assert isinstance(value, str)
    parts = [part.strip() for part in value.split(";")]
    if any(not part for part in parts):
        raise ScheduleError(f"schedule {value!r} contains an empty cron expression")
    expressions: list[str] = []
    for part in parts:
        normalized = _validate_cron(part, syntax_only=syntax_only)
        if normalized not in expressions:
            expressions.append(normalized)
    schedule = Schedule(kind="cron", expressions=tuple(expressions), tz=tz)
    if syntax_only:
        return schedule
    reference = now if now is not None else datetime.now(UTC).timestamp()
    zone = schedule._zone()
    for expr in expressions:
        _cron_next(expr, reference, zone)
    return schedule


def _looks_like_cron(value: str) -> bool:
    return ";" in value or len(value.split()) >= 3
