"""JSONL event log subscriber for structured workflow diagnostics.

Subscribes to the ``WorkflowEventEmitter`` and writes every event as a
JSON line to a file in ``$TMPDIR/conductor/``.  The log file is always
created — no CLI flag required — so diagnostic data is available for
every run.

Example::

    from conductor.engine.event_log import EventLogSubscriber

    subscriber = EventLogSubscriber(workflow_name="my-workflow")
    emitter.subscribe(subscriber.on_event)
    # ... run workflow ...
    subscriber.close()
    print(f"Logs at: {subscriber.path}")

The ``run_id`` format this subscriber accepts/mints is not defined here --
it defers entirely to :mod:`conductor.run_id`, the single shared contract
also used by the fleet run-record store and its filename parsers. See
that module's docstring for why the contract lives there rather than
here.
"""

from __future__ import annotations

import json
import logging
import os
import tempfile
import time
from pathlib import Path
from typing import Any

from conductor.events import WorkflowEvent
from conductor.run_id import is_valid_run_id, new_run_id

logger = logging.getLogger(__name__)

# Set by ``conductor.cli.bg_runner`` on a ``--web-bg`` child. The CLI consumes
# it and passes ``fallback_run_id``; other callers keep this env fallback. The
# candidate is validated against ``conductor.run_id`` to keep filenames safe.
RUN_ID_ENV = "CONDUCTOR_RUN_ID"


class _EnvFallback:
    """Sentinel type: no explicit fallback supplied, so consult ``RUN_ID_ENV``."""


_ENV_FALLBACK = _EnvFallback()


def _make_json_safe(obj: Any) -> Any:
    """Recursively convert non-serializable values to strings."""
    if isinstance(obj, dict):
        return {k: _make_json_safe(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_make_json_safe(v) for v in obj]
    if isinstance(obj, (str, int, float, bool, type(None))):
        return obj
    if isinstance(obj, bytes):
        return obj.decode("utf-8", errors="replace")
    if isinstance(obj, Path):
        return str(obj)
    return str(obj)


class EventLogSubscriber:
    """Writes workflow events to a JSONL file.

    Each line is a JSON object with ``type``, ``timestamp``, and ``data``
    fields — the same shape as ``WorkflowEvent.to_dict()``.

    By default a fresh log file is created under
    ``$TMPDIR/conductor/`` with a random ``run_id`` suffix. When the
    optional ``existing_path``/``existing_run_id`` kwargs are provided
    and the file is writable, the subscriber appends to the existing log
    and reuses the run id — used by the CLI's resume flow so a workflow
    that is paused and resumed (possibly multiple times) produces a
    single continuous log instead of one file per resume generation.
    """

    def __init__(
        self,
        workflow_name: str,
        *,
        existing_path: Path | None = None,
        existing_run_id: str | None = None,
        fallback_run_id: str | None | _EnvFallback = _ENV_FALLBACK,
    ) -> None:
        """Initialise the subscriber.

        Args:
            workflow_name: Used in the default filename for easy
                identification when no ``existing_path`` is provided.
            existing_path: When provided alongside ``existing_run_id``
                and the file is writable, open it in append mode and
                continue writing to the original log instead of creating
                a new one. Used by ``resume_workflow_async`` so a
                resumed run produces one continuous JSONL log across
                resume generations.
            existing_run_id: The run identifier associated with
                ``existing_path``. Reused (not regenerated) so log /
                timeline correlation tools see one continuous run. When
                replacing a log, a valid id is reused unless an explicit
                fallback id is supplied.
            fallback_run_id: Run id to adopt when the existing log is not
                used. The CLI removes the launcher's ``CONDUCTOR_RUN_ID``
                from the environment at entry (so nested ``conductor``
                processes cannot adopt it) and passes the consumed value
                here; ``None`` means the launcher supplied none. When
                omitted, ``CONDUCTOR_RUN_ID`` is read from the environment.

        When the existing log is not appended to, the run id is taken from
        the fallback candidate when it matches the shared fleet run-id
        contract (:mod:`conductor.run_id`) — used by
        :mod:`conductor.cli.bg_runner` to propagate the parent-chosen run id
        to the detached child so all artefacts of a single bg run share the
        same id in their filenames (see issue #116). Otherwise a fresh
        random id is generated.
        """
        if (
            existing_path is not None
            and existing_run_id
            and existing_path.exists()
            and existing_path.is_file()
        ):
            try:
                # Append mode preserves the original events; rely on the
                # caller (the dashboard replay step) to seed the in-memory
                # state from the existing contents.
                self._handle = open(existing_path, "a", encoding="utf-8")  # noqa: SIM115
                self._path = existing_path
                self._run_id = existing_run_id
                return
            except OSError:
                logger.warning(
                    "Cannot append to existing event log %s; creating a new log instead",
                    existing_path,
                    exc_info=True,
                )

        # Fall through to a fresh log file. When a parent (e.g.
        # ``conductor.cli.bg_runner``) launches us with a run id, honour it
        # so the parent-created bg stderr/stdout log files and this child's
        # ``.events.jsonl`` file share a run id in their filenames and
        # cross-correlate. Fall back to a fresh random id otherwise. See
        # issue #116.
        #
        # Adopted verbatim (no case-folding): the ``existing_run_id`` branch
        # above already adopts its id as-is, and the two branches must agree
        # or a parent (``bg_runner``) that predicts which branch a resumed
        # child will take (``_peek_resume_run_id``) could poll for a key
        # this branch would silently fold into a different one (issue #435).
        if isinstance(fallback_run_id, _EnvFallback):
            candidate = (
                existing_run_id
                if isinstance(existing_run_id, str)
                and existing_run_id
                and is_valid_run_id(existing_run_id)
                else os.environ.get(RUN_ID_ENV, "")
            )
        elif fallback_run_id is None:
            candidate = existing_run_id or ""
        else:
            candidate = fallback_run_id
        if candidate and is_valid_run_id(candidate):
            self._run_id = candidate
        else:
            if candidate:
                # Malformed value — log so a typo in a wrapper script
                # doesn't silently disable bg log correlation.
                logger.debug(
                    "Ignoring malformed CONDUCTOR_RUN_ID=%r; using random id",
                    candidate,
                )
            self._run_id = new_run_id()
        ts = time.strftime("%Y%m%d-%H%M%S")
        self._path = (
            Path(tempfile.gettempdir())
            / "conductor"
            / f"conductor-{workflow_name}-{ts}-{self._run_id}.events.jsonl"
        )
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._handle = open(self._path, "w", encoding="utf-8")  # noqa: SIM115

    @property
    def run_id(self) -> str:
        """Unique run identifier.

        Normally an 8-character lowercase hex string (see
        :func:`conductor.run_id.new_run_id`), but a resumed run may carry
        forward a checkpoint's original id verbatim -- see
        :mod:`conductor.run_id` for the full accepted shape.
        """
        return self._run_id

    @property
    def path(self) -> Path:
        """Path to the JSONL log file."""
        return self._path

    def on_event(self, event: WorkflowEvent) -> None:
        """Write a single event as a JSON line.

        Safe to call from any thread — individual ``write`` + ``flush``
        calls are atomic at the OS level for lines under PIPE_BUF.
        """
        if self._handle is None or self._handle.closed:
            return
        try:
            line = json.dumps(_make_json_safe(event.to_dict()), separators=(",", ":"))
            self._handle.write(line + "\n")
            self._handle.flush()
        except Exception:
            logger.debug("Failed to write event to log", exc_info=True)

    def close(self) -> None:
        """Close the log file handle."""
        if self._handle is not None and not self._handle.closed:
            self._handle.close()
