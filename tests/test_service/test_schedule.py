"""Schedule parsing and occurrence arithmetic (:mod:`conductor.service.schedule`).

Pure functions with injected instants and timezones: nothing sleeps, and DST
behavior is pinned against a fixed IANA zone rather than the machine's.
"""

from __future__ import annotations

import time
from datetime import UTC, datetime
from zoneinfo import ZoneInfo

import pytest

from conductor.service.schedule import ScheduleError, parse_schedule

NY = ZoneInfo("America/New_York")


def _ts(year: int, month: int, day: int, hour: int = 0, minute: int = 0, tz=UTC) -> float:
    return datetime(year, month, day, hour, minute, tzinfo=tz).timestamp()


def _local(ts: float, tz=NY) -> str:
    return datetime.fromtimestamp(ts, tz).isoformat()


class TestDurations:
    @pytest.mark.parametrize(("value", "seconds"), [("15m", 900.0), (90, 90.0), ("1h", 3600.0)])
    def test_durations_are_intervals(self, value: object, seconds: float) -> None:
        schedule = parse_schedule(value)
        assert schedule.kind == "interval"
        assert schedule.interval == seconds

    @pytest.mark.parametrize("value", [0, -5, "0s", "500ms", True, "", "  ", "soon", [1]])
    def test_invalid_durations_are_rejected(self, value: object) -> None:
        with pytest.raises(ScheduleError):
            parse_schedule(value)

    def test_occurrences_are_anchored(self) -> None:
        schedule = parse_schedule("60s")
        anchor = 1_000.0
        assert schedule.next_after(anchor, anchor=anchor) == 1_060.0
        assert schedule.next_after(1_059.9, anchor=anchor) == 1_060.0
        assert schedule.next_after(1_060.0, anchor=anchor) == 1_120.0
        assert schedule.next_after(10.0, anchor=anchor) == 1_060.0
        assert schedule.latest_in(anchor, 1_185.0, anchor=anchor) == 1_180.0
        assert schedule.latest_in(1_180.0, 1_185.0, anchor=anchor) is None
        assert schedule.latest_in(anchor, 1_059.0, anchor=anchor) is None
        assert schedule.count_in(anchor, anchor + 600, anchor=anchor, limit=3) == 3
        assert schedule.count_in(anchor, anchor + 90, anchor=anchor, limit=3) == 1

    def test_a_huge_gap_is_not_enumerated(self) -> None:
        schedule = parse_schedule("1s")
        started = time.perf_counter()
        latest = schedule.latest_in(0.0, 1e9, anchor=0.0)
        count = schedule.count_in(0.0, 1e9, anchor=0.0, limit=3)
        assert latest == 1e9
        assert count == 3
        assert time.perf_counter() - started < 1.0

    def test_key_identifies_the_cadence(self) -> None:
        assert parse_schedule("15m").key == parse_schedule(900).key
        assert parse_schedule("15m").key != parse_schedule("16m").key
        assert parse_schedule("15m").describe() == "every 15m"

    @pytest.mark.parametrize(
        ("first", "second"),
        [(1_000_000, 1_000_001), (1.0000001, 1.0000002)],
    )
    def test_distinct_intervals_have_distinct_keys(self, first: float, second: float) -> None:
        assert parse_schedule(first).key != parse_schedule(second).key
        assert parse_schedule(first).key == parse_schedule(f"{first}s").key


class TestCronSyntax:
    @pytest.mark.parametrize(
        "value",
        [
            "0 9 * * 1-5",
            "*/15 * * * *",
            "0 0 1 jan *",
            "30 17 * * MON-FRI",
            "0 9 * * 1-5; 30 17 * * 1-5",
        ],
    )
    def test_standard_five_field_expressions_are_accepted(self, value: str) -> None:
        assert parse_schedule(value, tz=UTC).kind == "cron"

    @pytest.mark.parametrize(
        "value",
        [
            "0 0 * * * *",  # seconds or year field
            "@daily",
            "0 0 L * *",
            "0 0 * * 5#2",
            "0 0 ? * *",
            "H * * * *",
            "R * * * *",
            "61 * * * *",
            "* * * *",
            "0 * * * *;",
            "0 0 30 2 *",  # can never fire
        ],
    )
    def test_non_standard_or_impossible_expressions_are_rejected(self, value: str) -> None:
        with pytest.raises(ScheduleError):
            parse_schedule(value, tz=UTC)

    def test_union_deduplicates_expressions_and_instants(self) -> None:
        schedule = parse_schedule("0 * * * *;  0  *  * * * ; */30 * * * *", tz=UTC)
        assert schedule.expressions == ("0 * * * *", "*/30 * * * *")
        start = _ts(2026, 1, 1)
        first = schedule.next_after(start, anchor=start)
        second = schedule.next_after(first, anchor=start)
        assert (first - start, second - start) == (1800.0, 3600.0)
        # Two expressions matching 01:00 count once.
        assert schedule.count_in(start, start + 3600, anchor=start, limit=10) == 2

    def test_latest_includes_an_occurrence_exactly_at_the_upper_bound(self) -> None:
        schedule = parse_schedule("0 12 * * *", tz=UTC)
        noon = _ts(2026, 1, 1, 12)
        assert schedule.latest_in(noon - 60, noon, anchor=0) == noon
        assert schedule.latest_in(noon, noon + 59, anchor=0) is None

    def test_sparse_schedule_finds_the_next_leap_day(self) -> None:
        schedule = parse_schedule("0 0 29 2 *", tz=UTC)
        nxt = schedule.next_after(_ts(2026, 3, 1), anchor=0)
        assert nxt == _ts(2028, 2, 29)

    def test_latest_after_years_of_downtime_is_one_step(self) -> None:
        schedule = parse_schedule("*/5 * * * *", tz=UTC)
        cursor = _ts(2020, 1, 1)
        now = _ts(2026, 6, 1, 10, 7)
        started = time.perf_counter()
        assert schedule.latest_in(cursor, now, anchor=0) == _ts(2026, 6, 1, 10, 5)
        assert time.perf_counter() - started < 1.0


class TestDaylightSaving:
    def test_spring_forward_gap_fires_once_at_the_end_of_the_gap(self) -> None:
        schedule = parse_schedule("30 2 * * *", tz=NY)
        start = _ts(2026, 3, 8, 1, 0, tz=NY)
        fired = schedule.next_after(start, anchor=0)
        assert _local(fired) == "2026-03-08T03:00:00-04:00"
        assert _local(schedule.next_after(fired, anchor=0)) == "2026-03-09T02:30:00-04:00"

    def test_fall_back_repeated_wall_time_fires_once(self) -> None:
        schedule = parse_schedule("30 1 * * *", tz=NY)
        start = _ts(2026, 11, 1, 0, 0, tz=NY)
        first = schedule.next_after(start, anchor=0)
        assert _local(first) == "2026-11-01T01:30:00-04:00"
        assert _local(schedule.next_after(first, anchor=0)) == "2026-11-02T01:30:00-05:00"
        # Looking back from after the repeated hour also sees one occurrence.
        later = _ts(2026, 11, 1, 3, 0, tz=NY)
        assert schedule.latest_in(start, later, anchor=0) == first
        assert schedule.count_in(start, later, anchor=0, limit=5) == 1

    def test_hourly_schedule_keeps_local_wall_clock_semantics(self) -> None:
        schedule = parse_schedule("0 * * * *", tz=NY)
        start = _ts(2026, 11, 1, 0, 30, tz=NY)
        instants = []
        cursor = start
        for _ in range(3):
            cursor = schedule.next_after(cursor, anchor=0)
            instants.append(_local(cursor))
        assert instants == [
            "2026-11-01T01:00:00-04:00",
            "2026-11-01T02:00:00-05:00",
            "2026-11-01T03:00:00-05:00",
        ]

    def test_system_zone_is_resolved_at_each_evaluation(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import tzlocal

        try:
            with monkeypatch.context() as environment:
                environment.setenv("TZ", "UTC")
                tzlocal.reload_localzone()
                schedule = parse_schedule("0 9 * * *")
                start = _ts(2026, 1, 1)
                assert schedule.next_after(start, anchor=0) == _ts(2026, 1, 1, 9)
                environment.setenv("TZ", "America/New_York")
                assert tzlocal.get_localzone() == ZoneInfo("UTC")
                assert schedule.next_after(start, anchor=0) == _ts(2026, 1, 1, 9, tz=NY)
                environment.setenv("TZ", "UTC")
                assert tzlocal.get_localzone() == NY
                assert schedule.latest_in(start, start + 86400, anchor=0) == _ts(2026, 1, 1, 9)
        finally:
            tzlocal.reload_localzone()


class TestDenseSchedulesAcrossFallBack:
    @pytest.mark.parametrize(
        ("expr", "last_first_pass"),
        [("* * * * *", "01:59"), ("*/2 * * * *", "01:58"), ("*/5 * * * *", "01:55")],
    )
    def test_parsing_and_searching_inside_the_repeated_hour(
        self, expr: str, last_first_pass: str
    ) -> None:
        inside = datetime(2026, 11, 1, 1, 0, 30, tzinfo=NY).replace(fold=1).timestamp()
        schedule = parse_schedule(expr, tz=NY, now=inside)
        nxt = schedule.next_after(inside, anchor=0)
        # Every wall time of the repeated hour already fired; the next is 02:00 EST.
        assert _local(nxt) == "2026-11-01T02:00:00-05:00"
        latest = schedule.latest_in(inside - 7200, inside, anchor=0)
        assert latest is not None
        assert _local(latest) == f"2026-11-01T{last_first_pass}:00-04:00"


@pytest.mark.parametrize("without_extra", [False, True])
def test_conductor_imports_and_runs_without_the_service_extra(
    tmp_path, without_extra: bool
) -> None:  # noqa: ANN001
    import subprocess
    import sys

    config = tmp_path / "service.yaml"
    config.write_text("monitors:\n  mon:\n    workflow: ./wf.yaml\n", encoding="utf-8")
    script = (
        "import sys\n"
        f"if {without_extra!r}:\n"
        "    sys.modules['croniter'] = None\n"
        "    sys.modules['tzlocal'] = None\n"
        "from typer.testing import CliRunner\n"
        "from conductor.cli.app import app\n"
        "import conductor.service.adapter, conductor.service.daemon, conductor.fleet.history\n"
        f"result = CliRunner().invoke(app, ['service', 'validate', {str(config)!r}])\n"
        "assert result.exit_code == 0, result.output\n"
        "from conductor.service.schedule import parse_schedule\n"
        "parse_schedule('15m').next_after(0, anchor=0)\n"
        f"if not {without_extra!r}:\n"
        "    assert 'croniter' not in sys.modules\n"
        "    assert 'tzlocal' not in sys.modules\n"
        "print('OK')\n"
    )
    result = subprocess.run(  # noqa: S603 - test-owned interpreter
        [sys.executable, "-c", script], capture_output=True, text=True, timeout=120
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "OK" in result.stdout
