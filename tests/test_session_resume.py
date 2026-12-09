"""Tests for invocation-scoped checkpoint session recovery primitives."""

from __future__ import annotations

import ast
import asyncio
from pathlib import Path
from typing import Any

import pytest

from conductor import session_resume
from conductor.session_resume import (
    CLAUDE_SESSION_KEY_NAMESPACE,
    InvocationIdentity,
    RecoveryLedger,
    ResumeRecord,
    current_invocation,
    invocation_scope,
    parse_records,
    partition_legacy_session_map,
    settings_mismatch,
)


def _identity(**overrides: Any) -> InvocationIdentity:
    fields: dict[str, Any] = {
        "workflow": "wf",
        "generation": 1,
        "step": "reviewer",
        "iteration": 3,
    }
    fields.update(overrides)
    return InvocationIdentity(**fields)


def _record(provider: str = "copilot", **overrides: Any) -> ResumeRecord:
    return ResumeRecord(
        provider=provider,
        identity=_identity(**overrides),
        session="sid-1",
        settings={"cwd": "/repo", "model": "gpt-5", "reasoning_effort": None},
    )


class TestLeafModule:
    def test_imports_only_the_standard_library(self) -> None:
        tree = ast.parse(Path(session_resume.__file__).read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                assert not (node.module or "").startswith("conductor")
            elif isinstance(node, ast.Import):
                assert not any(alias.name.startswith("conductor") for alias in node.names)


class TestIdentity:
    @pytest.mark.parametrize(
        "other",
        [
            {"iteration": 4},
            {"generation": 2},
            {"workflow": "other"},
            {"step": "writer"},
            {"member": "a"},
            {"item_key": "0", "item_index": 0},
            {"phase": "retry"},
        ],
    )
    def test_every_field_separates_invocations(self, other: dict[str, Any]) -> None:
        assert _identity() != _identity(**other)
        assert len({_identity(), _identity(**other)}) == 2

    def test_for_each_items_are_distinct(self) -> None:
        first = _identity(step="fan", member="worker", item_key="a", item_index=0)
        second = _identity(step="fan", member="worker", item_key="b", item_index=1)
        assert first != second

    def test_structured_fields_do_not_collide_like_joined_names(self) -> None:
        # "a.b" + "c" and "a" + "b.c" would collide if delimiter-joined.
        assert _identity(step="a.b", member="c") != _identity(step="a", member="b.c")

    @pytest.mark.parametrize("item_key", ["k", ""])
    def test_round_trip(self, item_key: str) -> None:
        identity = _identity(member="m", item_key=item_key, item_index=2)
        assert InvocationIdentity.from_dict(identity.to_dict()) == identity

    def test_describe_names_the_slot(self) -> None:
        text = _identity(step="fan", member="worker", item_key="k").describe()
        assert "fan.worker[k]" in text
        assert "iteration 3" in text


class TestRecordValidation:
    def test_round_trip(self) -> None:
        record = _record(member="m")
        assert ResumeRecord.from_dict(record.to_dict()) == record

    @pytest.mark.parametrize(
        "mutate",
        [
            lambda d: d.pop("session"),
            lambda d: d.update(extra=1),
            lambda d: d.update(session=""),
            lambda d: d.update(session=7),
            lambda d: d.update(provider=None),
            lambda d: d.update(settings=["cwd"]),
            lambda d: d.update(settings={"cwd": 1}),
            lambda d: d["identity"].update(iteration=True),
            lambda d: d["identity"].update(iteration=-1),
            lambda d: d["identity"].update(generation=0),
            lambda d: d["identity"].pop("phase"),
            lambda d: d["identity"].update(item_index="0"),
            lambda d: d.update(identity="reviewer"),
        ],
    )
    def test_malformed_records_are_refused(self, mutate: Any) -> None:
        data = _record().to_dict()
        mutate(data)
        with pytest.raises(ValueError):
            ResumeRecord.from_dict(data)

    @pytest.mark.parametrize(
        "path",
        [("session",), ("identity", "step"), ("identity", "workflow"), ("settings", "model")],
    )
    def test_a_redacted_value_never_authorizes_reuse(self, path: tuple[str, ...]) -> None:
        data = _record().to_dict()
        target = data
        for key in path[:-1]:
            target = target[key]
        target[path[-1]] = "***redacted***"
        with pytest.raises(ValueError, match="redacted"):
            ResumeRecord.from_dict(data, reject_marker="***redacted***")

    def test_parse_records_separates_valid_and_invalid(self) -> None:
        good = _record().to_dict()
        records, invalid = parse_records([good, {"provider": "x"}, "junk"])
        assert records == [_record()]
        assert invalid == 2

    def test_parse_records_refuses_a_non_list(self) -> None:
        assert parse_records({"a": 1}) == ([], 1)
        assert parse_records(None) == ([], 0)


class TestSettings:
    def test_mutation_cannot_change_recorded_compatibility(self) -> None:
        settings: dict[str, str | None] = {"model": "gpt-5"}
        record = ResumeRecord("copilot", _identity(), "sid", settings)
        settings["model"] = "other"
        serialized = record.to_dict()
        serialized["settings"]["model"] = "other"

        with pytest.raises(TypeError):
            record.settings["model"] = "other"  # type: ignore[index]

        assert settings_mismatch(record.settings, {"model": "gpt-5"}) is None
        assert settings_mismatch(record.settings, {"model": "other"}) is not None
        assert ResumeRecord.from_dict(record.to_dict()) == record

    def test_missing_metadata_is_unknown_not_a_match(self) -> None:
        reason = settings_mismatch({"cwd": "/repo"}, {"cwd": "/repo", "model": "gpt-5"})
        assert reason is not None and "model was not recorded" in reason

    def test_explicit_null_matches_an_unset_value(self) -> None:
        assert settings_mismatch({"reasoning_effort": None}, {"reasoning_effort": None}) is None

    def test_explicit_null_is_not_missing_after_round_trip(self) -> None:
        record = ResumeRecord.from_dict(_record().to_dict())
        assert "reasoning_effort" in record.settings
        assert record.settings["reasoning_effort"] is None
        assert "context_tier" not in record.settings

    @pytest.mark.parametrize(
        ("recorded", "current"),
        [("high", None), (None, "high"), ("low", "high")],
    )
    def test_changed_values_refuse_reuse(self, recorded: str | None, current: str | None) -> None:
        reason = settings_mismatch({"reasoning_effort": recorded}, {"reasoning_effort": current})
        assert reason is not None and "reasoning_effort changed" in reason


class TestLegacyMap:
    def test_only_explicit_entries_survive(self) -> None:
        key = f'{CLAUDE_SESSION_KEY_NAMESPACE}["k", "/repo"]'
        explicit, discarded = partition_legacy_session_map({key: "claude", "reviewer": "copilot"})
        assert explicit == {key: "claude"}
        assert discarded == ["reviewer"]


class TestScope:
    def test_scope_binds_and_resets(self) -> None:
        identity = _identity()
        assert current_invocation() is None
        with invocation_scope(identity):
            assert current_invocation() == identity
        assert current_invocation() is None

    def test_scope_resets_after_an_exception(self) -> None:
        with pytest.raises(RuntimeError), invocation_scope(_identity()):
            raise RuntimeError("boom")
        assert current_invocation() is None

    def test_none_hides_an_outer_scope(self) -> None:
        with invocation_scope(_identity()), invocation_scope(None):
            assert current_invocation() is None

    async def test_scope_is_task_local(self) -> None:
        seen: dict[str, InvocationIdentity | None] = {}
        gate = asyncio.Event()

        async def run(name: str, identity: InvocationIdentity) -> None:
            with invocation_scope(identity):
                await gate.wait()
                seen[name] = current_invocation()

        first = asyncio.create_task(run("a", _identity(member="a")))
        second = asyncio.create_task(run("b", _identity(member="b")))
        await asyncio.sleep(0)
        gate.set()
        await asyncio.gather(first, second)
        assert seen == {"a": _identity(member="a"), "b": _identity(member="b")}
        assert current_invocation() is None

    async def test_scope_resets_after_cancellation(self) -> None:
        started = asyncio.Event()

        async def run() -> None:
            with invocation_scope(_identity()):
                started.set()
                await asyncio.sleep(60)

        task = asyncio.create_task(run())
        await started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert current_invocation() is None


class TestLedger:
    def test_take_is_one_shot_and_exact(self) -> None:
        ledger = RecoveryLedger("copilot")
        ledger.restore([_record()])
        assert ledger.take(_identity(iteration=4)) is None
        assert ledger.take(_identity()) == _record()
        assert ledger.take(_identity()) is None

    def test_restore_ignores_other_providers(self) -> None:
        ledger = RecoveryLedger("copilot")
        ledger.restore([_record(provider="hermes")])
        assert ledger.take(_identity()) is None

    def test_track_refuses_other_providers_without_replacing_owned_session(self) -> None:
        ledger = RecoveryLedger("copilot")
        owned = _record()
        ledger.track(owned)

        with pytest.raises(ValueError, match="cannot track a record for 'hermes'"):
            ledger.track(_record(provider="hermes"))

        assert ledger.export() == [owned]

    def test_export_keeps_unconsumed_and_unfinished(self) -> None:
        ledger = RecoveryLedger("copilot")
        ledger.restore([_record()])
        assert ledger.export() == [_record()]
        ledger.take(_identity())
        assert ledger.export() == []
        tracked = _record(member="m")
        ledger.track(tracked)
        assert ledger.export() == [tracked]
        ledger.complete(tracked.identity)
        assert ledger.export() == []

    def test_tracked_session_replaces_a_candidate_of_the_same_invocation(self) -> None:
        ledger = RecoveryLedger("copilot")
        ledger.restore([_record()])
        newer = ResumeRecord(provider="copilot", identity=_identity(), session="sid-2")
        ledger.track(newer)
        assert ledger.export() == [newer]

    def test_clear_forgets_everything(self) -> None:
        ledger = RecoveryLedger("copilot")
        ledger.restore([_record()])
        ledger.track(_record(member="m"))
        ledger.clear()
        assert ledger.export() == []

    async def test_concurrent_takers_cannot_both_claim(self) -> None:
        ledger = RecoveryLedger("copilot")
        ledger.restore([_record()])
        results = await asyncio.gather(
            *(asyncio.to_thread(ledger.take, _identity()) for _ in range(8))
        )
        assert sum(result is not None for result in results) == 1
