"""The metadata keys the service stamps on its runs, and how to read them back.

Every run the supervisor launches carries these as ``--metadata`` strings, so they appear in the
run's first root ``workflow_started`` event and in its terminal record. Ownership, Fleet grouping
and retention all decode them here, so the three can never disagree.

Imports nothing from ``conductor``: ``conductor.fleet`` uses it without loading the service.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime
from typing import Any

SERVICE_METADATA_KEY = "conductor_service"
MONITOR_METADATA_KEY = "conductor_service_monitor"
SPEC_METADATA_KEY = "conductor_service_spec"
DUE_AT_METADATA_KEY = "conductor_service_due_at"
MISSED_METADATA_KEY = "conductor_service_missed"
RESERVED_METADATA_PREFIX = "conductor_service"

RESERVED_METADATA_KEYS = (
    SERVICE_METADATA_KEY,
    MONITOR_METADATA_KEY,
    SPEC_METADATA_KEY,
    DUE_AT_METADATA_KEY,
    MISSED_METADATA_KEY,
)


@dataclass(frozen=True)
class ServiceTags:
    """What a run's metadata says about its service ownership.

    Attributes:
        tagged: Whether the run claims to be a service run.
        monitor: The owning monitor, for a tagged run.
        spec: The launch-specification hash, for a tagged run.
        due_at: The scheduled occurrence a pass ran for, as stamped (ISO 8601).
        missed: Whether that occurrence was a recovery for a missed one.
    """

    tagged: bool
    monitor: str | None = None
    spec: str | None = None
    due_at: str | None = None
    missed: bool | None = None


UNTAGGED = ServiceTags(tagged=False)


def decode_service_tags(metadata: Any) -> ServiceTags | None:
    """Decode the service tags of a run's metadata.

    Returns:
        :data:`UNTAGGED` when the run makes no service claim; the tags of a complete claim; or
        ``None`` when the run claims service ownership but does not say which monitor or
        specification (incomplete evidence, never "untagged").
    """
    if not isinstance(metadata, dict) or metadata.get(SERVICE_METADATA_KEY) != "true":
        return UNTAGGED
    monitor = metadata.get(MONITOR_METADATA_KEY)
    spec = metadata.get(SPEC_METADATA_KEY)
    if not isinstance(monitor, str) or not monitor or not isinstance(spec, str) or not spec:
        return None
    due_at = metadata.get(DUE_AT_METADATA_KEY)
    missed = metadata.get(MISSED_METADATA_KEY)
    return ServiceTags(
        tagged=True,
        monitor=monitor,
        spec=spec,
        due_at=due_at if isinstance(due_at, str) and due_at else None,
        missed={"true": True, "false": False}.get(missed) if isinstance(missed, str) else None,
    )


def service_metadata_snapshot(metadata: Any) -> dict[str, str]:
    """Return only the reserved service keys of ``metadata`` whose values are strings.

    Arbitrary workflow metadata (any JSON type) is ignored rather than rejected.
    """
    if not isinstance(metadata, dict):
        return {}
    return {
        key: value
        for key, value in metadata.items()
        if isinstance(key, str)
        and key.startswith(RESERVED_METADATA_PREFIX)
        and isinstance(value, str)
    }


def format_due_at(epoch: float) -> str:
    """Render an occurrence instant as a timezone-qualified ISO timestamp in local time."""
    return datetime.fromtimestamp(epoch).astimezone().isoformat(timespec="seconds")


def parse_due_at(value: str | None) -> float | None:
    """Parse a stamped due time back to epoch seconds; ``None`` when absent or malformed."""
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    epoch = parsed.timestamp()
    return epoch if math.isfinite(epoch) else None
