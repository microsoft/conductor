"""Attribute runs to service monitors for Fleet grouping and retention.

A service monitor launches a fresh run (a *pass*) per scheduled occurrence, so its passes
would otherwise flood every Fleet view and every retention budget. This module answers one
question for any run: which monitor, if any, owns it?

Evidence, in order of preference:

1. the terminal record's ``service`` snapshot (cheap, written at the end of every run);
2. the metadata of the event log's *first root* ``workflow_started`` event (older logs).

Nested sub-workflow events and workflow names are never evidence: a nested event carries its
parent's tags by inheritance, and two monitors may run the same workflow. A run without
service tags, or one whose claim is incomplete, belongs to the *ordinary* bucket. A removed
monitor's passes keep their own bucket: ``service.yaml`` is never consulted.
Unreadable logs have unknown attribution, so retention must not assign them a budget.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from itertools import islice
from pathlib import Path
from typing import TYPE_CHECKING, Any, TypeVar

from conductor.service.metadata import ServiceTags, decode_service_tags

if TYPE_CHECKING:
    from conductor.fleet.records import TerminalRunRecord

logger = logging.getLogger(__name__)

ORDINARY_BUCKET = "ordinary"
"""The retention and grouping bucket of runs no monitor owns."""

_ATTRIBUTION_SCAN_LINES = 200
"""Bound on lines read looking for the first root ``workflow_started``."""

T = TypeVar("T")


@dataclass(frozen=True, slots=True)
class Attribution:
    """Which monitor owns a run, and the occurrence it ran for.

    Attributes:
        monitor: The owning monitor, or ``None`` when no owner is identified.
        due_at: The scheduled occurrence (ISO 8601), for a scheduled pass.
        missed: Whether the pass recovered a missed occurrence.
        incomplete: The run claims service ownership without naming a monitor.
        unknown: The log could not be read to determine ownership.
    """

    monitor: str | None = None
    due_at: str | None = None
    missed: bool | None = None
    incomplete: bool = False
    unknown: bool = False

    @property
    def bucket(self) -> str:
        """Grouping and retention bucket key."""
        return "unknown" if self.unknown else bucket_key(self.monitor)


ORDINARY = Attribution()
UNKNOWN = Attribution(unknown=True)


def bucket_key(monitor: str | None) -> str:
    """The bucket key for ``monitor`` (``None`` means ordinary)."""
    return f"monitor:{monitor}" if monitor else ORDINARY_BUCKET


def monitor_of_bucket(bucket: str) -> str | None:
    """Inverse of :func:`bucket_key`."""
    return bucket.removeprefix("monitor:") if bucket.startswith("monitor:") else None


def attribution_from_tags(tags: ServiceTags | None) -> Attribution:
    """Convert decoded service tags (``None`` = incomplete claim) to an attribution."""
    if tags is None:
        return Attribution(incomplete=True)
    if not tags.tagged or not tags.monitor:
        return ORDINARY
    return Attribution(monitor=tags.monitor, due_at=tags.due_at, missed=tags.missed)


def attribution_from_metadata(metadata: Any) -> Attribution:
    """Attribute a run from its (root) metadata mapping."""
    return attribution_from_tags(decode_service_tags(metadata))


def attribution_from_terminal(record: TerminalRunRecord | None) -> Attribution | None:
    """Attribute from a terminal record's snapshot; ``None`` when it has none."""
    if record is None or not record.service:
        return None
    return attribution_from_metadata(record.service)


def read_log_attribution(path: Path | str | None) -> Attribution:
    """Attribute a run from the first root ``workflow_started`` of its event log.

    Only the first root event within 200 raw lines counts; nested events are ignored.
    Unreadable logs are unknown; absent paths and eventless logs are ordinary.
    """
    if not path:
        return ORDINARY
    try:
        with Path(path).open("rb") as stream:
            for raw_line in islice(stream, _ATTRIBUTION_SCAN_LINES):
                try:
                    event = json.loads(raw_line)
                except (ValueError, UnicodeDecodeError):
                    continue
                if not isinstance(event, dict):
                    continue
                data = event.get("data")
                if event.get("type") != "workflow_started" or not isinstance(data, dict):
                    continue
                if data.get("subworkflow_path"):
                    continue
                return attribution_from_metadata(data.get("metadata"))
    except (OSError, ValueError) as exc:
        logger.warning("Could not read attribution from %s: %s", path, exc)
        return UNKNOWN
    return ORDINARY


def attribute(
    run_id: str | None,
    event_log_path: Path | str | None,
    *,
    terminal: TerminalRunRecord | None = None,
    read_terminal: bool = True,
) -> Attribution:
    """Attribute one run, preferring its terminal snapshot over its event log."""
    record = terminal
    if record is None and read_terminal and run_id:
        from conductor.fleet.records import read_terminal_record

        try:
            record = read_terminal_record(run_id)
        except Exception:  # noqa: BLE001 - enrichment must never break attribution
            logger.debug("Could not read terminal record %s", run_id, exc_info=True)
            record = None
    from_terminal = attribution_from_terminal(record)
    if from_terminal is not None:
        return from_terminal
    return read_log_attribution(event_log_path)


def select_per_bucket(
    items: Iterable[T], *, bucket: Callable[[T], str], limit: int | None
) -> list[T]:
    """Keep the first ``limit`` items of each bucket, preserving the input order.

    ``items`` must already be sorted (newest first, typically). ``limit`` of ``None`` or less
    than 1 keeps everything.
    """
    if limit is None or limit < 1:
        return list(items)
    counts: dict[str, int] = {}
    kept: list[T] = []
    for item in items:
        key = bucket(item)
        if counts.get(key, 0) < limit:
            counts[key] = counts.get(key, 0) + 1
            kept.append(item)
    return kept
