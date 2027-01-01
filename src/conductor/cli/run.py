"""Implementation of the 'conductor run' command.

This module provides helper functions for executing workflow files.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import re
import shlex
import sys
import tempfile
import time
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

import typer
from rich.console import Console
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from conductor import redaction
from conductor.billing import (
    AggregateBilling,
    BillingMode,
    aggregate_label,
    coerce_billing_mode,
    estimate_note,
    mode_label,
)
from conductor.config.loader import ConfigLoader, load_config
from conductor.config.schema import AgentDef
from conductor.console import (
    MarkupFreeConsole,
    clear_nonblocking_fd,
    join,
    make_console,
    select_console_glyph,
    styled,
)
from conductor.engine.execution_resolution import ExecutionResolverSession
from conductor.engine.secrets import SecretUseIndex, SecretValueCache, index_config
from conductor.engine.workflow import ExecutionPlan, WorkflowEngine
from conductor.exceptions import ConfigurationError, WorkflowTerminated
from conductor.mcp_auth import resolve_mcp_server_config
from conductor.providers.registry import ProviderRegistry
from conductor.redaction import RunRedactor
from conductor.run_id import is_valid_run_id

if TYPE_CHECKING:
    from contextvars import Token

    from conductor.bundle.oci_source import OciWorkflowFiles, OciWorkflowIdentity
    from conductor.config.environment import ResolvedEnvironment
    from conductor.config.instructions import DiscoveredInstruction
    from conductor.config.schema import ProviderSettings, WorkflowConfig
    from conductor.engine.checkpoint import CheckpointData
    from conductor.events import WorkflowEvent, WorkflowEventEmitter
    from conductor.execution.types import ManagedWorkspaceContext
    from conductor.fleet.records import RunMode


logger = logging.getLogger(__name__)


# Verbose console for logging (stderr).
#
# This subclass enforces the global --silent contract ("No progress output.
# Only JSON result on stdout.") at the source: every ``.print()`` call on a
# ``_SilentAwareConsole`` becomes a no-op when ``is_verbose()`` is False, so
# individual call sites do not each have to remember to gate themselves
# (see issue #209, follow-up to #203/#211). File logging is unaffected —
# ``_file_console`` is a separate Console wired up by ``init_file_logging``.
#
# Scope: only ``.print()`` is gated. Other Rich ``Console`` output methods
# (``.log()``, ``.rule()``, ``.status()``, ``.print_json()``, etc.) would
# silently bypass ``--silent`` if used on this instance. All current call
# sites in this module use only ``.print``; if you introduce a new one,
# either route it through ``.print`` or extend this subclass.
class _SilentAwareConsole(MarkupFreeConsole):
    """``Console`` that honors ``--silent`` at the print level.

    The instance is locked to ``stderr=True`` to preserve the contract that
    ``--silent`` runs emit JSON on stdout with nothing else; routing gated
    output to stdout would corrupt that channel.

    It is also locked to ``markup=False``, matching ``make_console``: this
    console renders workflow, agent and for-each iteration names, so a plain
    string must not be parsed as styling (#406). Style with ``styled``.
    """

    def __init__(self, **kwargs: Any) -> None:
        # Lock stderr=True and markup=False; everything else (highlight,
        # width, etc.) is caller-tunable.
        kwargs.pop("stderr", None)
        super().__init__(stderr=True, **kwargs)
        # stderr can be a non-blocking pipe with a slow/absent reader (#543).
        # Fix the fd up front so a write blocks for the reader instead of
        # raising: rich only clears its internal render buffer *after* a
        # successful write, so catching the error post hoc and moving on
        # would leave that panel's segments queued, and the next print()
        # would re-render them ahead of its own content, growing without
        # bound. clear_nonblocking_fd() avoids ever hitting that path.
        clear_nonblocking_fd(self.file)

    def print(self, *args: Any, **kwargs: Any) -> None:
        # Lazy import to avoid the cli.run -> cli.app import cycle at module
        # load time.
        from conductor.cli.app import is_verbose

        if is_verbose():
            # Fallback only: __init__ already clears O_NONBLOCK on this
            # console's stream, so this should not fire in practice. Kept
            # in case the flag gets reset on us mid-run; a raise here would
            # replace the real workflow error with an unrelated one.
            with contextlib.suppress(BlockingIOError):
                super().print(*args, **kwargs)


_verbose_console = _SilentAwareConsole(highlight=False)

# File console for file logging (None when not active)
_file_console: Console | None = None
_file_handle: Any = None


def generate_log_path(workflow_name: str) -> Path:
    """Generate auto log file path.

    Creates a path like: $TMPDIR/conductor/conductor-<workflow>-<timestamp>.log
    The parent directory is created automatically if it doesn't exist.

    Args:
        workflow_name: Name of the workflow (used in the filename).

    Returns:
        Path to the auto-generated log file.
    """
    import secrets

    timestamp = time.strftime("%Y%m%d-%H%M%S")
    # Append random suffix to avoid filename collisions
    # when multiple runs start in the same second
    suffix = secrets.token_hex(4)
    timestamp = f"{timestamp}-{suffix}"
    path = Path(tempfile.gettempdir()) / "conductor" / f"conductor-{workflow_name}-{timestamp}.log"
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def init_file_logging(log_path: Path) -> None:
    """Initialize file logging to the given path.

    Creates a Rich Console writing to the specified file with no_color=True
    for plain text output. The parent directory is created automatically.

    Args:
        log_path: Path to write log output to.

    Raises:
        OSError: If the file cannot be opened for writing.
    """
    global _file_console, _file_handle
    log_path.parent.mkdir(parents=True, exist_ok=True)
    _file_handle = open(log_path, "w", encoding="utf-8")  # noqa: SIM115
    # markup=False because this console renders agent-supplied text (prompts,
    # tool output, model responses) verbatim. Rich would otherwise parse a
    # bracketed token such as ``[/nestedType]`` -- ordinary technical prose --
    # as a closing tag and raise MarkupError, killing the run (see #382).
    # Consequence: a markup-bearing renderable now prints its tags literally
    # here, so style file output with ``rich.text.Text`` rather than markup.
    _file_console = Console(
        file=_file_handle, no_color=True, highlight=False, width=200, markup=False
    )


def close_file_logging() -> None:
    """Close file logging and clean up resources."""
    global _file_console, _file_handle
    _file_console = None
    if _file_handle is not None:
        _file_handle.close()
        _file_handle = None


def verbose_log(message: str | Text, style: str = "dim") -> None:
    """Log a message if verbose mode is enabled.

    Args:
        message: The message to log. A ``str`` is treated as literal text; a
            ``Text`` (e.g. from ``styled``) keeps its styling. Accepting both
            matters because an f-string renders a ``Text`` as its plain form,
            silently discarding the styling a caller went out of its way to
            build (#406).
        style: Rich style for the message.
    """
    from conductor.cli.app import is_verbose

    # ``Text`` not an f-string for a plain ``str``: ``message`` is
    # agent-supplied, and interpolating it into markup makes a bracketed token
    # like ``[/nestedType]`` a closing tag and raises MarkupError (#382).
    # ``style=`` does not disable markup parsing, so it is not a substitute.
    renderable = message if isinstance(message, Text) else Text(message)
    if is_verbose():
        _verbose_console.print(renderable, style=style)
    if _file_console is not None:
        _file_console.print(renderable)


@dataclass(frozen=True, slots=True)
class _LauncherHandoff:
    """Launcher-supplied values captured once by a single run/resume invocation.

    Fields hold raw environment values from ``bg_runner._build_bg_env``,
    or ``None`` when unset.
    """

    web_bg: str | None = None
    web_port: str | None = None
    run_id: str | None = None
    bg_stderr_log: str | None = None
    bg_stdout_log: str | None = None

    def bg_mode(self, web_bg: bool) -> bool:
        """Whether this invocation runs in background mode (flag or launcher marker)."""
        return web_bg or self.web_bg == "1"


def _consume_launcher_handoff() -> _LauncherHandoff:
    """Capture the launcher's handoff variables and remove them from ``os.environ``.

    Must run before setup can start any process: an inherited
    ``CONDUCTOR_RUN_ID`` makes a nested ``conductor run`` adopt this run's id
    and overwrite its records (issue #671). The variables are never restored;
    ``CONDUCTOR_SELF_RUN_ID`` is unaffected.
    """
    return _LauncherHandoff(
        web_bg=os.environ.pop("CONDUCTOR_WEB_BG", None),
        web_port=os.environ.pop("CONDUCTOR_WEB_PORT", None),
        run_id=os.environ.pop("CONDUCTOR_RUN_ID", None),
        bg_stderr_log=os.environ.pop("CONDUCTOR_BG_STDERR_LOG", None),
        bg_stdout_log=os.environ.pop("CONDUCTOR_BG_STDOUT_LOG", None),
    )


def _is_scoped_bg_child(web_bg: bool, web_port: int, handoff: _LauncherHandoff) -> bool:
    """Scope fatal dashboard-start handling by the flag or matching marker and port.

    Matching launcher values do not prove process identity: a wrapper can
    re-export them and request the same port.
    """
    return web_bg or _matches_launcher_port(web_port, handoff.web_bg, handoff.web_port)


def _matches_launcher_port(web_port: int, marker: str | None, port: str | None) -> bool:
    """Check launcher marker and port without reading or consuming either."""
    if marker != "1":
        return False
    try:
        inherited_port = int(port or "")
    except ValueError:
        return False
    return inherited_port == web_port


def _describe_provider(provider: ProviderSettings) -> str:
    """Render a redacted single-line description of provider settings.

    Used in verbose logs to surface structured provider settings without
    leaking values from ``SecretStr`` fields.
    """
    if not provider.has_structured_config():
        return provider.name
    parts: list[str] = [provider.name]
    if provider.type:
        parts.append(f"type={provider.type}")
    if provider.wire_api:
        parts.append(f"wire_api={provider.wire_api}")
    if provider.base_url:
        parts.append(f"base_url={provider.base_url}")
    if provider.api_key is not None:
        parts.append("api_key=***")
    if provider.bearer_token is not None:
        parts.append("bearer_token=***")
    if provider.headers:
        parts.append(f"headers={sorted(provider.headers)}")
    if provider.azure is not None and provider.azure.api_version:
        parts.append(f"azure.api_version={provider.azure.api_version}")
    if provider.model_limits:
        parts.append(f"model_limits={sorted(provider.model_limits)}")
    if provider.runtime_url:
        parts.append(f"runtime_url={provider.runtime_url}")
    if provider.runtime_token is not None:
        parts.append("runtime_token=***")
    if provider.setting_sources is not None:
        parts.append(f"setting_sources={provider.setting_sources}")
    return " ".join(parts)


def _apply_provider_override(config: WorkflowConfig, provider_override: str | None) -> None:
    """Replace runtime provider settings, warning when structured config is dropped."""
    if not provider_override:
        return

    had_structured = config.workflow.runtime.provider.has_structured_config()
    verbose_log(f"Provider override: {provider_override}", style="yellow")
    if had_structured:
        verbose_log(
            "Provider override discards structured runtime.provider settings "
            "(routing/runtime connection/etc.) from YAML; using SDK defaults.",
            style="yellow",
        )
    config.workflow.runtime.provider = provider_override  # type: ignore[assignment]


def verbose_log_agent_start(agent_name: str, iteration: int) -> None:
    """Log agent execution start with visual formatting.

    Args:
        agent_name: Name of the agent being executed.
        iteration: Current iteration number (1-indexed).
    """
    from conductor.cli.app import is_verbose

    should_console = is_verbose()
    should_file = _file_console is not None
    if not should_console and not should_file:
        return

    text = Text()
    text.append("┌─ ", style="cyan")
    text.append("Agent: ", style="cyan")
    text.append(agent_name, style="cyan bold")
    text.append(f" [iter {iteration}]", style="dim")

    if should_console:
        _verbose_console.print()  # Empty line before agent
        _verbose_console.print(text)
    if _file_console is not None:
        _file_console.print()
        _file_console.print(text)


def _cost_with_billing(cost_usd: float, billing_mode: BillingMode | None) -> str:
    """One execution's cost text, followed by its billing label when it has one.

    ``billing_mode`` of ``None`` (a provider that states nothing) or ``"metered_api"``
    leaves the text exactly as it was before billing provenance existed.
    """
    label = mode_label(billing_mode)
    return f"${cost_usd:.4f}" + (f" {label}" if label else "")


def verbose_log_agent_complete(
    agent_name: str,
    elapsed: float,
    *,
    model: str | None = None,
    tokens: int | None = None,
    output_keys: list[str] | None = None,
    cost_usd: float | None = None,
    input_tokens: int | None = None,
    output_tokens: int | None = None,
    exit_code: int | None = None,
    billing_mode: BillingMode | None = None,
) -> None:
    """Log agent completion with summary info.

    Args:
        agent_name: Name of the agent that completed.
        elapsed: Elapsed time in seconds.
        model: Model used (if any).
        tokens: Total tokens used (if any).
        output_keys: List of output keys (if dict output).
        cost_usd: Estimated cost in USD (if available).
        input_tokens: Input tokens used (if available).
        output_tokens: Output tokens generated (if available).
        exit_code: Script process exit code (if available).
        billing_mode: Billing provenance of this execution (if the provider stated one).
    """
    from conductor.cli.app import is_verbose

    should_console = is_verbose()
    should_file = _file_console is not None
    if not should_console and not should_file:
        return

    # Build summary line
    parts = [f"{elapsed:.2f}s"]
    if model:
        parts.append(model)
    if input_tokens is not None and output_tokens is not None:
        parts.append(f"{input_tokens} in/{output_tokens} out")
    elif tokens:
        parts.append(f"{tokens} tokens")
    if cost_usd is not None:
        parts.append(_cost_with_billing(cost_usd, billing_mode))
    if output_keys:
        parts.append(f"→ {output_keys}")
    if exit_code is not None and exit_code != 0:
        parts.append(f"exit {exit_code}")

    text = Text()
    style = "yellow" if exit_code is not None and exit_code != 0 else "green"
    text.append("└─ ", style=style)
    text.append("! " if style == "yellow" else "✓ ", style=style)
    text.append(agent_name, style=style)
    text.append(f"  ({', '.join(parts)})", style="dim")

    if should_console:
        _verbose_console.print(text)
    if _file_console is not None:
        _file_console.print(text)


def verbose_log_route(target: str) -> None:
    """Log routing decision.

    Args:
        target: The routing target.
    """
    from conductor.cli.app import is_verbose

    should_console = is_verbose()
    should_file = _file_console is not None
    if not should_console and not should_file:
        return

    text = Text()
    text.append("   → ", style="yellow")
    if target == "$end":
        text.append("$end", style="yellow bold")
    else:
        text.append("next: ", style="dim")
        text.append(target, style="yellow")

    if should_console:
        _verbose_console.print(text)
    if _file_console is not None:
        _file_console.print(text)


def verbose_log_section(title: str, content: str) -> None:
    """Log a section with title if full verbose mode is enabled.

    Sections contain detailed content like prompts and tool arguments.
    They are shown in FULL mode (default) but skipped in MINIMAL mode (--quiet).
    File logging always receives full content regardless of console verbosity.

    Args:
        title: Section title.
        content: Section content.
    """
    from conductor.cli.app import is_full, is_verbose

    # Sections are detail-level: show on console only in FULL mode
    should_console = is_verbose() and is_full()
    should_file = _file_console is not None
    if not should_console and not should_file:
        return

    if should_console:
        # ``content`` is agent-supplied (rendered prompts, tool output, model
        # responses) and must not be parsed as markup -- a bracketed token like
        # ``[/nestedType]`` in ordinary technical prose would raise MarkupError
        # and kill the run (#382). ``Text`` rather than ``escape``: escaping is
        # not byte-exact for input that already contains a backslash before a
        # bracket (``\[0-9\]+`` renders as ``[0-9\]+``).
        #
        # ``title`` is *not* conductor-controlled, as this comment used to
        # claim. Its only non-constant caller passes ``Prompt for '<agent>'``,
        # and inside a for-each group the engine rewrites that name to
        # ``<agent>[<key>]`` where the key comes from the source item -- so a
        # key of ``task1`` erased the iteration identity the qualified name
        # exists to carry, and one of ``/etc/x`` killed the run from a logging
        # call (#406). ``Panel`` parses its title with ``Text.from_markup``
        # regardless of the console's ``markup=False``, so this has to be a
        # ``Text``, not an f-string.
        _verbose_console.print(
            Panel(
                Text(content),
                title=styled("[cyan]{}[/cyan]", title),
                border_style="dim",
            )
        )

    # File always gets full untruncated content
    if _file_console is not None:
        # Deliberately not escaped: ``_file_console`` has ``markup=False``, so
        # escaping here would write literal backslashes into the log. The title
        # still needs wrapping -- ``markup=False`` does not reach it.
        _file_console.print(Panel(content, title=Text(title), border_style="dim"))


def verbose_log_timing(operation: str, elapsed: float) -> None:
    """Log timing information if verbose mode is enabled.

    Args:
        operation: Description of the operation.
        elapsed: Elapsed time in seconds.
    """
    from conductor.cli.app import is_verbose

    if is_verbose():
        _verbose_console.print(styled("[dim]⏱ {}: {:.2f}s[/dim]", operation, elapsed))
    if _file_console is not None:
        _file_console.print(f"⏱ {operation}: {elapsed:.2f}s")


def verbose_log_parallel_start(group_name: str, agent_count: int) -> None:
    """Log parallel group execution start.

    Args:
        group_name: Name of the parallel group.
        agent_count: Number of agents in the group.
    """
    from conductor.cli.app import is_verbose

    should_console = is_verbose()
    should_file = _file_console is not None
    if not should_console and not should_file:
        return

    text = Text()
    text.append("┌─ ", style="magenta")
    text.append("Parallel Group: ", style="magenta")
    text.append(group_name, style="magenta bold")
    text.append(f" ({agent_count} agents)", style="dim")

    if should_console:
        _verbose_console.print()
        _verbose_console.print(text)
    if _file_console is not None:
        _file_console.print()
        _file_console.print(text)


def verbose_log_parallel_agent_complete(
    agent_name: str,
    elapsed: float,
    *,
    model: str | None = None,
    tokens: int | None = None,
    cost_usd: float | None = None,
    billing_mode: BillingMode | None = None,
) -> None:
    """Log parallel agent completion.

    Args:
        agent_name: Name of the agent that completed.
        elapsed: Elapsed time in seconds.
        model: Model used (if any).
        tokens: Tokens used (if any).
        cost_usd: Estimated cost in USD (if available).
        billing_mode: Billing provenance of this execution (if the provider stated one).
    """
    from conductor.cli.app import is_verbose

    should_console = is_verbose()
    should_file = _file_console is not None
    if not should_console and not should_file:
        return

    parts = [f"{elapsed:.2f}s"]
    if model:
        parts.append(model)
    if tokens:
        parts.append(f"{tokens} tokens")
    if cost_usd is not None:
        parts.append(_cost_with_billing(cost_usd, billing_mode))

    text = Text()
    text.append("  ✓ ", style="green")
    text.append(agent_name, style="green")
    text.append(f"  ({', '.join(parts)})", style="dim")

    if should_console:
        _verbose_console.print(text)
    if _file_console is not None:
        _file_console.print(text)


def verbose_log_parallel_agent_failed(
    agent_name: str,
    elapsed: float,
    exception_type: str,
    message: str,
) -> None:
    """Log parallel agent failure.

    Args:
        agent_name: Name of the agent that failed.
        elapsed: Elapsed time in seconds.
        exception_type: Type of exception.
        message: Error message.
    """
    from conductor.cli.app import is_verbose

    should_console = is_verbose()
    should_file = _file_console is not None
    if not should_console and not should_file:
        return

    text = Text()
    text.append("  ✗ ", style="red")
    text.append(agent_name, style="red")
    text.append(f"  ({elapsed:.2f}s)", style="dim")
    error_msg = f"      {exception_type}: {message}"

    if should_console:
        _verbose_console.print(text)
        # ``Text``: ``error_msg`` carries a provider exception message, so a run
        # that is already failing would otherwise have its real error replaced
        # by a MarkupError. ``style=`` does not disable markup parsing (#382).
        _verbose_console.print(Text(error_msg), style="red dim")
    if _file_console is not None:
        _file_console.print(text)
        _file_console.print(error_msg)


def verbose_log_agent_timeout(
    agent_name: str,
    elapsed: float,
    timeout_seconds: float,
) -> None:
    """Log agent timeout.

    Args:
        agent_name: Name of the agent that timed out.
        elapsed: Elapsed time in seconds.
        timeout_seconds: Configured timeout limit.
    """
    from conductor.cli.app import is_verbose

    should_console = is_verbose()
    should_file = _file_console is not None
    if not should_console and not should_file:
        return

    text = Text()
    text.append("  ⏱ ", style="yellow")
    text.append(agent_name, style="yellow bold")
    text.append(f"  timed out after {elapsed:.1f}s (limit: {timeout_seconds:.0f}s)", style="dim")

    if should_console:
        _verbose_console.print(text)
    if _file_console is not None:
        _file_console.print(text)


def verbose_log_budget_exceeded(
    budget_usd: float,
    spent_usd: float,
    budget_mode: str,
    current_agent: str | None = None,
    billing: AggregateBilling | None = None,
) -> None:
    """Log a cost-budget overshoot.

    Renders the ``budget_exceeded`` event so audit-mode overshoots are
    visible on the console/log instead of only reaching the logging
    lastResort stderr handler.

    Args:
        budget_usd: Configured budget limit in USD.
        spent_usd: Cumulative spend that crossed the budget.
        budget_mode: Active mode (``audit`` or ``enforce``).
        current_agent: Agent executing when the budget was exceeded.
        billing: Provenance of the spend, when any execution stated it.
    """
    from conductor.cli.app import is_verbose

    should_console = is_verbose()
    should_file = _file_console is not None
    if not should_console and not should_file:
        return

    style = "red bold" if budget_mode == "enforce" else "yellow bold"
    text = Text()
    text.append("  💸 budget exceeded ", style=style)
    billing_label = aggregate_label(billing, detailed=True)
    billing_part = f", {billing_label}" if billing_label else ""
    text.append(
        f"(${spent_usd:.2f} of ${budget_usd:.2f}, {budget_mode} mode{billing_part})",
        style="dim",
    )
    if current_agent:
        text.append(f" at agent '{current_agent}'", style="dim")

    if should_console:
        _verbose_console.print(text)
    if _file_console is not None:
        _file_console.print(text)


def verbose_log_parallel_summary(
    group_name: str,
    success_count: int,
    failure_count: int,
    total_elapsed: float,
) -> None:
    """Log parallel group execution summary.

    Args:
        group_name: Name of the parallel group.
        success_count: Number of agents that succeeded.
        failure_count: Number of agents that failed.
        total_elapsed: Total elapsed time in seconds.
    """
    from conductor.cli.app import is_verbose

    should_console = is_verbose()
    should_file = _file_console is not None
    if not should_console and not should_file:
        return

    text = Text()
    text.append("└─ ", style="cyan")

    if failure_count == 0:
        text.append("✓ ", style="green")
        text.append(group_name, style="green")
        text.append(
            f"  ({success_count}/{success_count} succeeded, {total_elapsed:.2f}s)",
            style="dim",
        )
    else:
        status_parts = []
        # Always show succeeded count even if 0
        status_parts.append(f"{success_count} succeeded")
        status_parts.append(f"{failure_count} failed")

        style = "yellow" if success_count > 0 else "red"
        text.append("◆ ", style=style)
        text.append(group_name, style=style)
        text.append(f"  ({', '.join(status_parts)}, {total_elapsed:.2f}s)", style="dim")

    if should_console:
        _verbose_console.print(text)
    if _file_console is not None:
        _file_console.print(text)


def verbose_log_for_each_start(
    group_name: str,
    item_count: int,
    max_concurrent: int,
    failure_mode: str,
) -> None:
    """Log for-each group execution start.

    Args:
        group_name: Name of the for-each group.
        item_count: Number of items to process.
        max_concurrent: Maximum concurrent executions.
        failure_mode: Failure mode (fail_fast, continue_on_error, all_or_nothing).
    """
    from conductor.cli.app import is_verbose

    should_console = is_verbose()
    should_file = _file_console is not None
    if not should_console and not should_file:
        return

    text = Text()
    text.append("┌─ ", style="blue")
    text.append("For-Each: ", style="blue")
    text.append(group_name, style="blue bold")
    text.append(
        f" ({item_count} items, max_concurrent={max_concurrent}, {failure_mode})", style="dim"
    )

    if should_console:
        _verbose_console.print()
        _verbose_console.print(text)
    if _file_console is not None:
        _file_console.print()
        _file_console.print(text)


def verbose_log_for_each_item_complete(
    item_key: str,
    elapsed: float,
    *,
    tokens: int | None = None,
    cost_usd: float | None = None,
    billing_mode: BillingMode | None = None,
    billing: AggregateBilling | None = None,
) -> None:
    """Log for-each item completion.

    Args:
        item_key: Key/index of the item that completed.
        elapsed: Elapsed time in seconds.
        tokens: Tokens used (if any).
        cost_usd: Estimated cost in USD (if available).
        billing_mode: Billing provenance of this item (if the provider stated one).
        billing: Aggregate provenance of a ``type: workflow`` item's child run; takes
            precedence over ``billing_mode`` for the label.
    """
    from conductor.cli.app import is_verbose

    should_console = is_verbose()
    should_file = _file_console is not None
    if not should_console and not should_file:
        return

    parts = [f"{elapsed:.2f}s"]
    if tokens:
        parts.append(f"{tokens} tokens")
    if cost_usd is not None:
        if billing is not None:
            label = aggregate_label(billing)
            parts.append(f"${cost_usd:.4f}" + (f" {label}" if label else ""))
        else:
            parts.append(_cost_with_billing(cost_usd, billing_mode))

    text = Text()
    text.append("  ✓ ", style="green")
    text.append(f"[{item_key}]", style="green")
    text.append(f"  ({', '.join(parts)})", style="dim")

    if should_console:
        _verbose_console.print(text)
    if _file_console is not None:
        _file_console.print(text)


def verbose_log_for_each_item_failed(
    item_key: str,
    elapsed: float,
    exception_type: str,
    message: str,
) -> None:
    """Log for-each item failure.

    Args:
        item_key: Key/index of the item that failed.
        elapsed: Elapsed time in seconds.
        exception_type: Type of exception.
        message: Error message.
    """
    from conductor.cli.app import is_verbose

    should_console = is_verbose()
    should_file = _file_console is not None
    if not should_console and not should_file:
        return

    text = Text()
    text.append("  ✗ ", style="red")
    text.append(f"[{item_key}]", style="red")
    text.append(f"  ({elapsed:.2f}s)", style="dim")
    error_msg = f"      {exception_type}: {message}"

    if should_console:
        _verbose_console.print(text)
        # ``Text``: ``error_msg`` carries a provider exception message, so a run
        # that is already failing would otherwise have its real error replaced
        # by a MarkupError. ``style=`` does not disable markup parsing (#382).
        _verbose_console.print(Text(error_msg), style="red dim")
    if _file_console is not None:
        _file_console.print(text)
        _file_console.print(error_msg)


def verbose_log_for_each_summary(
    group_name: str,
    success_count: int,
    failure_count: int,
    total_elapsed: float,
) -> None:
    """Log for-each group execution summary.

    Args:
        group_name: Name of the for-each group.
        success_count: Number of items that succeeded.
        failure_count: Number of items that failed.
        total_elapsed: Total elapsed time in seconds.
    """
    from conductor.cli.app import is_verbose

    should_console = is_verbose()
    should_file = _file_console is not None
    if not should_console and not should_file:
        return

    text = Text()
    text.append("└─ ", style="cyan")

    if failure_count == 0:
        text.append("✓ ", style="green")
        text.append(group_name, style="green")
        text.append(
            f"  ({success_count}/{success_count} succeeded, {total_elapsed:.2f}s)", style="dim"
        )
    else:
        status_parts = []
        status_parts.append(f"{success_count} succeeded")
        status_parts.append(f"{failure_count} failed")

        style = "yellow" if success_count > 0 else "red"
        text.append("◆ ", style=style)
        text.append(group_name, style=style)
        text.append(f"  ({', '.join(status_parts)}, {total_elapsed:.2f}s)", style="dim")

    if should_console:
        _verbose_console.print(text)
    if _file_console is not None:
        _file_console.print(text)


# ------------------------------------------------------------------
# Console event subscriber — bridges the event emitter to verbose_log
# ------------------------------------------------------------------


# Tracks which experimental-provider banners have been printed during the
# current process lifetime so that synthetic ``workflow_started`` events
# emitted during resume (which already replayed the same workflow once)
# don't print the banner twice.
_PRINTED_EXPERIMENTAL_BANNERS: set[str] = set()


def _native_tools_claude_code_warning() -> Text:
    """The banner line for ``runtime.provider.native_tools: claude_code``.

    A function rather than a module-level ``Text`` because ``Text`` is
    mutable and the panel body is assembled with ``join``, so a shared
    instance could carry one render's state into the next.
    """
    return Text.from_markup(
        "[bold yellow]native_tools: claude_code[/bold yellow] — agents that omit "
        "'tools:' get filesystem read/write, shell, web and editing tools with "
        "permissions approved automatically. working_dir is not a sandbox."
    )


def _maybe_print_experimental_banner(data: dict[str, Any]) -> None:
    """Print one Rich banner per unique experimental provider in the workflow.

    Reads ``workflow_started.providers`` (the per-provider tier metadata
    block) and prints a yellow banner per provider with ``tier ==
    "experimental"``. Uses the auto-generated limitations list from the
    capability descriptor so the operator can see at a glance what's
    missing. Idempotent across resume replays via the module-level
    ``_PRINTED_EXPERIMENTAL_BANNERS`` guard.

    No-op when the providers block is absent (older event payloads) or
    contains only stable providers — keeps the run console clean for the
    common case.
    """
    providers = data.get("providers")
    if not isinstance(providers, dict):
        return

    # ``run_id`` sits at top level in build_workflow_started_data() AND
    # is also mirrored into the ``system`` block. Read either so the
    # banner key stays unique across re-emitted events whether tests
    # construct synthetic data or real engine output.
    run_id = (
        data.get("run_id")
        or (data.get("system", {}) if isinstance(data.get("system"), dict) else {}).get("run_id")
        or ""
    )

    from rich.panel import Panel

    for provider_name, meta in providers.items():
        if not isinstance(meta, dict):
            continue
        if meta.get("tier") != "experimental":
            continue

        banner_key = f"{run_id}:{provider_name}"
        if banner_key in _PRINTED_EXPERIMENTAL_BANNERS:
            continue
        _PRINTED_EXPERIMENTAL_BANNERS.add(banner_key)

        pin = meta.get("upstream_pin")
        maintainer = meta.get("maintainer")

        # Re-resolve capabilities from the provider name to compute the
        # limitations list. We don't ship the capability dump on the wire
        # (it's not consumed by any frontend code today), so this single
        # extra lookup keeps the limitation logic in one place AND keeps
        # the JSONL payload lean.
        limitations: list[str] = []
        try:
            from conductor.providers.capabilities import get_capabilities

            limitations = get_capabilities(provider_name).declared_limitations()
        except (KeyError, AttributeError, ImportError) as exc:
            # Provider unknown to the resolver or missing CAPABILITIES.
            # Same fallback as engine — log and print banner without
            # limitations rather than crashing.
            logger.warning(
                "Could not resolve capabilities for experimental provider %r: %s. "
                "Banner will omit the limitations line.",
                provider_name,
                exc,
            )

        header_bits = [styled("[bold]{}[/bold]", provider_name)]
        if pin:
            header_bits.append(styled("([dim]{}[/dim])", pin))
        if maintainer:
            header_bits.append(styled("maintained by [dim]{}[/dim]", maintainer))
        header = join(" ", header_bits)

        body_lines = [styled("⚠ Experimental provider in use: {}", header)]
        if provider_name == "aca":
            body_lines.append(
                Text(
                    "The legacy provider: aca form is deprecated. Use provider: copilot "
                    "with execution.profile pointing to an aca environment profile."
                )
            )
        if limitations:
            body_lines.append(Text("Limitations: " + ", ".join(limitations) + "."))
        if meta.get("native_tools") == "claude_code":
            # One fixed literal, parsed for its own styling only: nothing from
            # the run is interpolated, so there is no value for the markup
            # parser to misread. Keyed off the same banner, so it inherits the
            # banner's run-scoped latch and `--silent` suppression rather than
            # needing a lifecycle of its own.
            body_lines.append(_native_tools_claude_code_warning())
        body_lines.append(
            Text.from_markup(
                "See [link]docs/providers/experimental.md[/link] for stability policy."
            )
        )

        # Built as ``Text`` rather than a markup-bearing string: this panel
        # goes to both consoles, and both have ``markup=False``, so a raw
        # string would write ``[bold]``/``[dim]`` tags literally instead of
        # styling them. Resolving the markup once here renders identically on
        # both sinks.
        panel = Panel(
            join("\n", body_lines),
            border_style="yellow",
            expand=False,
        )
        # Route through the silent-aware verbose console so ``--silent`` (JSON
        # output only) suppresses the banner consistently with every other
        # progress-style print in this module. The banner is a warning, but
        # ``--silent`` is the user's explicit "JSON-only" contract — emitting
        # arbitrary Rich panels would corrupt that.
        _verbose_console.print(panel)
        if _file_console is not None:
            _file_console.print(panel)


def _has_gate_timeouts(config: WorkflowConfig) -> bool:
    """Whether any root step can time out (``human_gate``/``questions`` ``timeout``)."""
    return any(
        getattr(agent, "timeout", None) is not None
        and agent.type
        in (
            "human_gate",
            "questions",
        )
        for agent in config.agents
    )


class ConsoleEventSubscriber:
    """Subscribes to WorkflowEventEmitter and drives console/file logging.

    Maps each event type to the corresponding ``verbose_log_*`` call so that
    ``workflow.py`` only needs to emit events — display logic stays here.
    """

    def on_event(self, event: WorkflowEvent) -> None:
        d = event.data
        t = event.type

        if t == "workflow_started":
            _maybe_print_experimental_banner(d)

        elif t == "agent_started":
            verbose_log_agent_start(d.get("agent_name", "?"), d.get("iteration", 0))

        elif t == "agent_completed":
            verbose_log_agent_complete(
                d.get("agent_name", "?"),
                d.get("elapsed", 0.0),
                model=d.get("model"),
                tokens=d.get("tokens"),
                output_keys=d.get("output_keys"),
                cost_usd=d.get("cost_usd"),
                input_tokens=d.get("input_tokens"),
                output_tokens=d.get("output_tokens"),
                billing_mode=coerce_billing_mode(d.get("billing_mode")),
            )

        elif t == "agent_timeout":
            verbose_log_agent_timeout(
                d.get("agent_name", "?"),
                d.get("elapsed", 0.0),
                d.get("timeout_seconds", 0.0),
            )

        elif t == "route_taken":
            verbose_log_route(d.get("to_agent", "?"))

        elif t == "run_continued":
            ceiling = d.get("max_generations")
            verbose_log(
                styled(
                    "[bold cyan]↻ Generation {}{}[/bold cyan] started from '{}' "
                    "(continued by '{}'; outputs, history and applied guidance reset)",
                    d.get("generation", "?"),
                    f" of {ceiling}" if ceiling else "",
                    d.get("entry_point", "?"),
                    d.get("from_agent", "?"),
                ),
            )

        elif t == "parallel_started":
            agents = d.get("agents", [])
            verbose_log_parallel_start(d.get("group_name", "?"), len(agents))

        elif t == "parallel_agent_completed":
            verbose_log_parallel_agent_complete(
                d.get("agent_name", "?"),
                d.get("elapsed", 0.0),
                model=d.get("model"),
                tokens=d.get("tokens"),
                cost_usd=d.get("cost_usd"),
                billing_mode=coerce_billing_mode(d.get("billing_mode")),
            )

        elif t == "parallel_agent_failed":
            verbose_log_parallel_agent_failed(
                d.get("agent_name", "?"),
                d.get("elapsed", 0.0),
                d.get("error_type", "Error"),
                d.get("message", "unknown"),
            )

        elif t == "parallel_completed":
            verbose_log_parallel_summary(
                d.get("group_name", "?"),
                d.get("success_count", 0),
                d.get("failure_count", 0),
                d.get("elapsed", 0.0),
            )

        elif t == "for_each_started":
            verbose_log_for_each_start(
                d.get("group_name", "?"),
                d.get("item_count", 0),
                d.get("max_concurrent", 1),
                d.get("failure_mode", "fail_fast"),
            )

        elif t == "for_each_item_completed":
            verbose_log_for_each_item_complete(
                d.get("item_key", "?"),
                d.get("elapsed", 0.0),
                tokens=d.get("tokens"),
                cost_usd=d.get("cost_usd"),
                billing_mode=coerce_billing_mode(d.get("billing_mode")),
                billing=AggregateBilling.from_wire(d.get("billing")),
            )

        elif t == "for_each_item_failed":
            verbose_log_for_each_item_failed(
                d.get("item_key", "?"),
                d.get("elapsed", 0.0),
                d.get("error_type", "Error"),
                d.get("message", "unknown"),
            )

        elif t == "for_each_completed":
            verbose_log_for_each_summary(
                d.get("group_name", "?"),
                d.get("success_count", 0),
                d.get("failure_count", 0),
                d.get("elapsed", 0.0),
            )

        elif t == "script_completed":
            verbose_log_agent_complete(
                d.get("agent_name", "?"),
                d.get("elapsed", 0.0),
                exit_code=d.get("exit_code"),
            )

        elif t == "set_completed":
            verbose_log_agent_complete(
                d.get("agent_name", "?"),
                d.get("elapsed", 0.0),
            )

        elif t == "budget_exceeded":
            verbose_log_budget_exceeded(
                d.get("budget_usd", 0.0),
                d.get("spent_usd", 0.0),
                d.get("budget_mode", "audit"),
                d.get("current_agent"),
                AggregateBilling.from_wire(d.get("billing")),
            )

        elif t == "wait_completed":
            interrupted = d.get("interrupted", False)
            waited = d.get("waited_seconds", d.get("elapsed", 0.0))
            suffix = " (interrupted)" if interrupted else ""
            verbose_log(f"  Wait done: {d.get('agent_name', '?')} after {waited:.2f}s{suffix}")

        elif t == "wait_failed":
            verbose_log(
                f"  Wait failed: {d.get('agent_name', '?')} — "
                f"{d.get('error_type', 'Error')}: {d.get('message', 'unknown')}",
                style="red",
            )

        elif t == "mcp_completed":
            # Mirror of the wait_completed branch: one line naming the step's
            # server/tool and elapsed. `mcp_started` is deliberately not
            # printed — started events never reach the console.
            verbose_log(
                styled(
                    "  MCP call done: {} {} after {:.2f}s",
                    d.get("server", "?"),
                    d.get("tool", "?"),
                    d.get("elapsed", 0.0),
                )
            )

        elif t == "mcp_failed":
            # Unlike script_failed (which has no branch), an mcp failure must
            # be visible here: a connect failure is otherwise silent until the
            # run terminates with workflow_failed.
            verbose_log(
                styled(
                    "  MCP call failed: {} {} — {}: {}",
                    d.get("server", "?"),
                    d.get("tool", "?"),
                    d.get("error_type", "Error"),
                    d.get("message", "unknown"),
                ),
                style="red",
            )

        elif t == "agent_validator_start":
            verbose_log(f"  Validating '{_validator_label(d)}' output…", style="cyan")

        elif t == "agent_validator_complete":
            label = _validator_label(d)
            cost = d.get("cost_usd")
            cost_str = (
                f" · {_cost_with_billing(cost, coerce_billing_mode(d.get('billing_mode')))}"
                if isinstance(cost, int | float)
                else ""
            )
            if d.get("errored"):
                verbose_log(
                    f"  Validation error for '{label}' (treated as pass){cost_str}",
                    style="yellow",
                )
            elif d.get("passed", True):
                verbose_log(f"  Validation passed for '{label}'{cost_str}", style="green")
            # Failure detail is emitted via agent_validation_failed below.

        elif t == "agent_validation_failed":
            label = _validator_label(d)
            issues = d.get("issues") or []
            if d.get("rerun_errored"):
                action = "re-run failed — keeping original output"
            elif d.get("will_retry"):
                action = "re-running once with feedback"
            else:
                action = "no retry (max_retries=0)"
            style = "red" if d.get("rerun_errored") else "yellow"
            verbose_log(
                f"  Validation failed for '{label}' ({len(issues)} issue(s)) — {action}:",
                style=style,
            )
            for issue in issues:
                verbose_log(f"    - {issue}", style="dim")
            if d.get("rerun_errored") and d.get("error"):
                verbose_log(f"    cause: {d.get('error')}", style=style)

        elif t == "skill_injection_warning":
            # Only reaches the console through this branch: the executor's
            # logger.warning has no handler behind it (see the comment at the
            # emit site in executor/agent.py).
            verbose_log(
                f"  WARNING: agent '{d.get('agent_name')}' injects "
                f"{d.get('bytes', 0):,} bytes (~{d.get('approx_tokens', 0):,} tokens) "
                f"of skill content on every call — provider "
                f"'{d.get('provider')}' has no progressive disclosure "
                f"(runtime.skill_injection.warn_bytes={d.get('warn_bytes', 0):,})",
                style="yellow",
            )
            if breakdown := d.get("breakdown"):
                verbose_log(f"    {breakdown}", style="dim")

        elif t == "questions_answer_rejected":
            # The terminal has no other signal here: the same prompt simply
            # re-appears, so without this the user cannot tell a refusal from
            # a glitch. The dashboard shows it via questions_reject_reason.
            verbose_log(
                f"  {d.get('reason', 'Answer rejected.')}",
                style="yellow",
            )

        elif t == "gate_timed_out":
            # Recorded in the run log; an attended terminal prompt also
            # announces it directly (HumanGateHandler.announce_timeout).
            outcome = (
                d.get("description")
                or f"selected '{d.get('selected_option') or d.get('choose') or '?'}'"
            )
            verbose_log(
                styled(
                    "[yellow]⏱ Gate '{}' timed out[/yellow] — {} (resolved_by: timeout)",
                    d.get("agent_name", "?"),
                    outcome,
                ),
                style="",
            )

        elif t == "questions_completed":
            verbose_log(
                f"  Questions {d.get('outcome', 'completed')}: "
                f"{d.get('answered_count', 0)} answered, "
                f"{d.get('skipped_count', 0)} skipped",
                style="dim",
            )

        elif t == "checkpoint_save_failed":
            n = d.get("consecutive_failures", 1)
            # Avoid spamming when every boundary fails (e.g. disk full): warn on
            # the first failure, then every 10th.
            if n == 1 or n % 10 == 0:
                err = d.get("error_type")
                detail = f" ({err})" if err else ""
                verbose_log(
                    f"  WARNING: periodic checkpoint save failed{detail} — "
                    f"this run may not be resumable if it stalls (failure #{n})",
                    style="yellow",
                )

        elif t == "pricing_hook_silent":
            models = d.get("models") or []
            names = ", ".join(models) if models else "any model"
            verbose_log(
                f"  WARNING: the provider returned no live pricing for {names} — "
                f"costs are estimates from the static pricing table",
                style="yellow",
            )

        elif t == "agent_tool_output_truncated":
            tool_name = d.get("tool_name", "?")
            original = d.get("original_chars", "?")
            kept = d.get("kept_chars", "?")
            spill_path = d.get("spill_path")
            if spill_path:
                extra = f"; full output saved at: {spill_path}"
            else:
                extra = "; full output not spilled to disk"
            verbose_log(
                f"  WARNING: tool output truncated for '{tool_name}' "
                f"({original} chars -> {kept} kept{extra})",
                style="yellow",
            )

        elif t == "agent_routing_warning":
            message = d.get("message", "Provider routing degraded")
            logger.warning("%s", message)
            verbose_log(Text(f"  WARNING: {message}"), style="yellow")

        elif t == "agent_parse_recovery":
            agent_name = d.get("agent_name", "?")
            attempt = d.get("attempt", "?")
            max_attempts = d.get("max_attempts", "?")
            reason = d.get("reason", "?")
            error = d.get("error", "")
            kind = "output schema mismatch" if reason == "schema" else "invalid JSON"
            detail = f": {error}" if error else ""
            verbose_log(
                f"  WARNING: retrying '{agent_name}' output ({kind}) "
                f"— attempt {attempt}/{max_attempts}{detail}",
                style="yellow",
            )

        elif t == "agent_compaction_config":
            agent_name = d.get("agent_name", "?")
            context_window = d.get("context_window", 0)
            output_limit = d.get("output_limit", 0)
            if not d.get("enabled", True):
                verbose_log(
                    styled(
                        "  WARNING: compaction disabled for '[bold]{}[/bold]' ({}) — "
                        "lower runtime.max_tokens or tool_output.max_chars",
                        agent_name,
                        d.get("disabled_reason") or "unknown",
                    ),
                    style="yellow",
                )
            else:
                trigger_tokens = d.get("trigger_tokens", 0)
                target_tokens = d.get("target_tokens", 0)
                verbose_log(
                    styled(
                        "  NOTE: compaction armed for '[bold]{}[/bold]' "
                        "(window {} from {}, output limit {} from {}, trigger {}, target {})",
                        agent_name,
                        context_window,
                        d.get("context_window_source", "?"),
                        output_limit,
                        d.get("output_limit_source", "?"),
                        trigger_tokens,
                        target_tokens,
                    ),
                    style="dim",
                )

        elif t == "agent_compaction_start":
            agent_name = d.get("agent_name", "?")
            tokens_before = d.get("tokens_before", 0)
            context_window = d.get("context_window", 0) or 0
            context_window_source = d.get("context_window_source", "?")
            pct = int(tokens_before / context_window * 100) if context_window > 0 else 0
            verbose_log(
                styled(
                    "  NOTE: compacting context for '[bold]{}[/bold]' "
                    "({} tokens, {}% of {} window from {})",
                    agent_name,
                    tokens_before,
                    pct,
                    context_window,
                    context_window_source,
                ),
                style="dim blue",
            )

        elif t == "agent_compaction_complete":
            agent_name = d.get("agent_name", "?")
            if d.get("errored"):
                error_type = d.get("error_type", "Error")
                message = d.get("message", "unknown")
                verbose_log(
                    styled(
                        "  WARNING: context compaction failed for '[bold]{}[/bold]' "
                        "({}: {}) — compaction is disabled for the remainder of this run",
                        agent_name,
                        error_type,
                        message,
                    ),
                    style="yellow",
                )
            else:
                tokens_before = d.get("tokens_before", 0)
                tokens_after = d.get("tokens_after", 0)
                messages_before = d.get("messages_before", 0)
                messages_after = d.get("messages_after", 0)
                elapsed = d.get("elapsed", 0.0)
                degraded_tiers = d.get("degraded_tiers") or []
                degraded_estimators = d.get("degraded_estimators") or []
                still_over_trigger = d.get("still_over_trigger", False)
                still_over_window = d.get("still_over_window", False)
                if degraded_tiers or degraded_estimators or still_over_trigger or still_over_window:
                    reasons: list[str] = []
                    if degraded_tiers:
                        reasons.append(f"tier(s) degraded: {', '.join(degraded_tiers)}")
                    if degraded_estimators:
                        reasons.append(f"estimator(s) degraded: {', '.join(degraded_estimators)}")
                    if still_over_trigger:
                        reasons.append("history remains above the trigger")
                    if still_over_window:
                        reasons.append("history remains above the known context window")
                    verbose_log(
                        styled(
                            "  WARNING: context compacted for '[bold]{}[/bold]': "
                            "{} → {} tokens ({} → {} messages, {:.2f}s) — {}",
                            agent_name,
                            tokens_before,
                            tokens_after,
                            messages_before,
                            messages_after,
                            elapsed,
                            "; ".join(reasons),
                        ),
                        style="yellow",
                    )
                else:
                    verbose_log(
                        styled(
                            "  NOTE: context compacted for '[bold]{}[/bold]': "
                            "{} → {} tokens ({} → {} messages, {:.2f}s)",
                            agent_name,
                            tokens_before,
                            tokens_after,
                            messages_before,
                            messages_after,
                            elapsed,
                        )
                    )

        elif t == "agent_compaction_skipped":
            verbose_log(
                styled(
                    "  WARNING: compaction skipped for '[bold]{}[/bold]' ({}) — "
                    "context size could not be measured for this request",
                    d.get("agent_name", "?"),
                    d.get("reason", "unknown"),
                ),
                style="yellow",
            )

        elif t == "guidance_received":
            pending = d.get("pending", 1)
            verbose_log(
                f"  Guidance received (pending: {pending}): {d.get('text', '')}",
                style="cyan",
            )

        elif t == "guidance_applied":
            source = d.get("source", "?")
            agent_name = d.get("agent_name")
            target = f" before '{agent_name}'" if agent_name else ""
            verbose_log(
                f"  Guidance applied ({source}){target}: {d.get('text', '')}",
                style="cyan",
            )


def _validator_label(data: dict[str, Any]) -> str:
    """Build an agent label including a for-each ``item_key`` when present."""
    agent = data.get("agent_name", "?")
    item = data.get("item_key")
    return f"{agent}[{item}]" if item is not None else str(agent)


def display_usage_summary(usage_data: dict[str, Any], console: Console | None = None) -> None:
    """Display final usage summary with token counts and costs.

    Args:
        usage_data: Usage dictionary from WorkflowEngine.get_execution_summary()['usage']
        console: Optional Rich console. Uses stderr console if not provided.
    """
    from conductor.cli.app import is_verbose

    should_console = is_verbose()
    should_file = _file_console is not None

    if not should_console and not should_file:
        return

    output_console = console if console is not None else _verbose_console
    targets: list[Console] = []
    if should_console:
        targets.append(output_console)
    if _file_console is not None:
        targets.append(_file_console)

    def _print(*args: Any, **kwargs: Any) -> None:
        for t in targets:
            t.print(*args, **kwargs)

    _print()
    _print("=" * 60, style="dim")
    _print(Text.from_markup("[bold cyan]Token Usage Summary[/bold cyan]"))
    if usage_data.get("agents_scope") == "generation":
        _print(
            styled(
                "  [dim]Totals cover every generation; per-agent rows cover generation {} "
                "only.[/dim]",
                usage_data.get("generation", "?"),
            )
        )

    # Token totals
    total_input = usage_data.get("total_input_tokens", 0)
    total_output = usage_data.get("total_output_tokens", 0)
    total_tokens = usage_data.get("total_tokens", 0)

    if total_tokens > 0:
        _print(f"  Input:  {total_input:,} tokens", style="dim")
        _print(f"  Output: {total_output:,} tokens", style="dim")
        _print(f"  Total:  {total_tokens:,} tokens", style="dim")
    else:
        _print(Text.from_markup("  [dim]No token data available[/dim]"))

    # Cost breakdown
    total_cost = usage_data.get("total_cost_usd")
    agents = usage_data.get("agents", [])
    unpriced_count = usage_data.get("unpriced_agent_count", 0)
    unpriced_models = usage_data.get("unpriced_models", [])
    billing = AggregateBilling.from_wire(usage_data.get("billing"))
    billing_label = aggregate_label(billing, detailed=True)
    billing_suffix = f" ({billing_label})" if billing_label else ""
    billing_note = estimate_note(billing)
    mixed_billing = billing is not None and billing.state == "mixed"

    def _unpriced_suffix() -> str:
        """Render e.g. ' (2 agents unpriced: gpt-5.5, claude-opus-4.8)'."""
        if not unpriced_count:
            return ""
        noun = "agent" if unpriced_count == 1 else "agents"
        if unpriced_models:
            return f" ({unpriced_count} {noun} unpriced: {', '.join(unpriced_models)})"
        return f" ({unpriced_count} {noun} unpriced)"

    if total_cost is not None and total_cost > 0:
        _print()
        _print(Text.from_markup("[bold cyan]Cost Breakdown:[/bold cyan]"))

        for agent in agents:
            agent_cost = agent.get("cost_usd")
            if agent_cost is not None and agent_cost > 0:
                pct = (agent_cost / total_cost * 100) if total_cost > 0 else 0
                # A uniform state is labelled once, on the total. Only a mixed total needs
                # each row to say which of its executions is an estimate or unproven.
                row_label = (
                    mode_label(coerce_billing_mode(agent.get("billing_mode")))
                    if mixed_billing
                    else None
                )
                row_suffix = f" - {row_label}" if row_label else ""
                _print(
                    f"  {agent['agent_name']}: ${agent_cost:.4f} ({pct:.0f}%){row_suffix}",
                    style="dim",
                )

        if unpriced_count:
            # Partial total: flag it so a silently-undercounted number is not
            # presented as complete (see #265).
            _print(
                styled(
                    "  [bold]Total: ~${:.4f}{}[/bold][yellow]{}[/yellow]",
                    total_cost,
                    billing_suffix,
                    _unpriced_suffix(),
                )
            )
            _print(
                Text.from_markup(
                    "  [dim]Partial total — some agents' models had no available pricing.[/dim]"
                )
            )
        else:
            _print(styled("  [bold]Total: ${:.4f}{}[/bold]", total_cost, billing_suffix))
        if billing_note is not None:
            _print(styled("  [dim]{}[/dim]", billing_note))
    elif total_tokens > 0:
        _print()
        if unpriced_count:
            _print(styled("  [dim]Cost data unavailable{}[/dim]", _unpriced_suffix()))
        else:
            _print(Text.from_markup("  [dim]Cost data unavailable (unknown model pricing)[/dim]"))

    # The provider priced nothing this run, so every figure above that has a
    # cost came from the static table. Without this the summary prints a
    # confident number and the explanation goes only to stderr, where
    # ``--web-bg`` writes it to a temp file nobody was told to read.
    if usage_data.get("live_pricing_degraded"):
        _print(
            Text.from_markup(
                "  [yellow]Live pricing unavailable for every model this run.[/yellow]"
                "[dim] Costs shown are estimates from the static pricing table; "
                "set `cost.pricing` in the workflow to supply rates.[/dim]"
            )
        )

    _print("=" * 60, style="dim")


def parse_input_flags(raw_inputs: list[str]) -> dict[str, Any]:
    """Parse --input.<name>=<value> flags into a dictionary.

    Supports type coercion for common types:
    - "true"/"false" -> bool
    - numeric strings -> int/float
    - JSON arrays/objects -> parsed JSON
    - everything else -> string

    Args:
        raw_inputs: List of "name=value" strings from CLI.

    Returns:
        Dictionary of parsed input name-value pairs.

    Raises:
        typer.BadParameter: If input format is invalid.
    """
    inputs: dict[str, Any] = {}

    for raw in raw_inputs:
        # Split on first = only
        if "=" not in raw:
            raise typer.BadParameter(f"Invalid input format: '{raw}'. Expected format: name=value")

        name, value = raw.split("=", 1)
        name = name.strip()
        value = value.strip()

        if not name:
            raise typer.BadParameter(f"Empty input name in: '{raw}'")

        # Type coercion
        inputs[name] = coerce_value(value)

    return inputs


def parse_input_json_flags(raw_inputs: list[str]) -> dict[str, Any]:
    """Parse ``--input-json name=value`` flags, strictly JSON-decoding each value.

    This is the Fleet Manager's background-launch typed transport (hidden,
    internal-only flag): ``bg_runner.py::launch_background`` forwards
    already-declared-type-coerced values here, JSON-encoded by
    ``_serialize_input_value``, so they must be decoded with
    :func:`coerce_typed_value` (strict ``json.loads``) rather than the
    public ``--input`` heuristic in :func:`coerce_value`, which would
    reinterpret an already-typed value (e.g. re-guess a JSON-quoted string).

    Args:
        raw_inputs: List of "name=value" strings, each value JSON-encoded.

    Returns:
        Dictionary of parsed input name-value pairs.

    Raises:
        typer.BadParameter: If the format is invalid or a value is not
            valid JSON.
    """
    inputs: dict[str, Any] = {}

    for raw in raw_inputs:
        if "=" not in raw:
            raise typer.BadParameter(
                f"Invalid input-json format: '{raw}'. Expected format: name=value"
            )

        name, value = raw.split("=", 1)
        name = name.strip()

        if not name:
            raise typer.BadParameter(f"Empty input name in: '{raw}'")

        inputs[name] = coerce_typed_value(value)

    return inputs


def parse_metadata_flags(raw_metadata: list[str]) -> dict[str, str]:
    """Parse --metadata key=value flags into a dictionary.

    Unlike ``parse_input_flags``, values are kept as raw strings with no
    type coercion — metadata is opaque key-value data.

    Args:
        raw_metadata: List of "key=value" strings from CLI.

    Returns:
        Dictionary of string key-value pairs.

    Raises:
        typer.BadParameter: If metadata format is invalid.
    """
    result: dict[str, str] = {}

    for raw in raw_metadata:
        if "=" not in raw:
            raise typer.BadParameter(
                f"Invalid metadata format: '{raw}'. Expected format: key=value"
            )

        key, value = raw.split("=", 1)
        key = key.strip()
        value = value.strip()

        if not key:
            raise typer.BadParameter(f"Empty metadata key in: '{raw}'")

        result[key] = value

    return result


def parse_guidance_flags(raw_guidance: list[str]) -> list[str]:
    """Validate ``--guidance`` flags, mirroring ``POST /api/guidance``.

    ``resume --guidance`` calls :meth:`WorkflowEngine.add_user_guidance`
    directly rather than going through the HTTP endpoint, so without this it
    would skip the non-empty/length checks that endpoint enforces (issue
    #400 review). Validating here — at the CLI boundary, before any
    checkpoint restore or background-process fork — gives the same
    ``typer.BadParameter`` treatment ``--metadata`` gets rather than letting
    an empty or oversized entry reach the engine.

    Args:
        raw_guidance: List of raw ``--guidance`` values from the CLI.

    Returns:
        The stripped, validated guidance texts, in the order given.

    Raises:
        typer.BadParameter: If any entry is empty after stripping, or
            exceeds :data:`conductor.engine.guidance.MAX_GUIDANCE_CHARS`.
    """
    from conductor.engine.guidance import validate_guidance_text

    result: list[str] = []
    for raw in raw_guidance:
        try:
            result.append(validate_guidance_text(raw))
        except ValueError as e:
            raise typer.BadParameter(str(e)) from e
    return result


def coerce_value(value: str) -> Any:
    """Coerce a string value to an appropriate Python type.

    This is the public ``--input``/``--input.*`` parsing heuristic used for
    values a user types directly on the command line -- it must not change,
    since it is a public, backward-compatibility-sensitive contract (e.g.
    ``1e3``, ``NaN``, ``Infinity``, and an already-JSON-quoted string like
    ``'"true"'`` all have established meanings here that differ from strict
    JSON). The Fleet Manager's background launch path has its own strict,
    unambiguous typed transport instead of reusing this heuristic -- see
    :func:`coerce_typed_value` and ``--input-json``.

    Args:
        value: The string value to coerce.

    Returns:
        The coerced value (bool, int, float, list, dict, or str).
    """
    # Handle booleans
    if value.lower() == "true":
        return True
    if value.lower() == "false":
        return False

    # Handle null
    if value.lower() == "null":
        return None

    # Try JSON for arrays and objects
    if value.startswith(("[", "{")):
        try:
            return json.loads(value)
        except json.JSONDecodeError:
            pass

    # Try numeric conversion
    try:
        if "." in value:
            return float(value)
        return int(value)
    except ValueError:
        pass

    # Return as string
    return value


def coerce_typed_value(value: str) -> Any:
    """Strictly decode a JSON-encoded typed value.

    Used only for the Fleet Manager's background-launch input transport
    (the ``--input-json`` flag, populated by
    ``bg_runner.py::launch_background`` from already-declared-type-coerced
    values). Unlike :func:`coerce_value`'s public, user-facing heuristic,
    this never guesses: the value was JSON-encoded by the sender (see
    ``cli/bg_runner.py::_serialize_input_value``), so it is JSON-decoded
    verbatim here, with no ambiguity between e.g. the string ``"true"`` and
    the boolean ``true``.

    Args:
        value: A JSON-encoded string, e.g. ``'"true"'`` or ``'42'``.

    Returns:
        The decoded value.

    Raises:
        typer.BadParameter: If ``value`` is not valid JSON.
    """
    try:
        return json.loads(value)
    except json.JSONDecodeError as e:
        raise typer.BadParameter(f"Invalid --input-json value: {value!r} ({e})") from None


class InputCollector:
    """Collects input values from --input.* options.

    This class handles parsing of dynamic input options that follow
    the pattern --input.<name>=<value>.
    """

    INPUT_PATTERN = re.compile(r"^--input\.(.+)$")

    @classmethod
    def extract_from_args(cls, args: list[str] | None = None) -> dict[str, Any]:
        """Extract input values from command line arguments.

        Scans sys.argv (or provided args) for --input.* patterns and
        extracts their values.

        Args:
            args: Optional list of arguments to parse. Defaults to sys.argv.

        Returns:
            Dictionary of input name-value pairs.
        """
        if args is None:
            args = sys.argv[1:]

        inputs: dict[str, Any] = {}
        i = 0
        while i < len(args):
            arg = args[i]
            match = cls.INPUT_PATTERN.match(arg)

            if match:
                name = match.group(1)

                # Check for = in the argument (--input.name=value)
                if "=" in name:
                    name, value = name.split("=", 1)
                    inputs[name] = coerce_value(value)
                elif i + 1 < len(args) and not args[i + 1].startswith("-"):
                    # Next argument is the value
                    value = args[i + 1]
                    inputs[name] = coerce_value(value)
                    i += 1
                else:
                    # Boolean flag style (presence = true)
                    inputs[name] = True

            i += 1

        return inputs


async def _run_with_stop_signal(
    engine: Any,
    inputs: dict[str, Any],
    dashboard: Any | None,
) -> dict[str, Any]:
    """Run the workflow engine, racing against a dashboard kill signal.

    When the web dashboard's Kill button is clicked (``/api/kill``), the
    engine task is cancelled and an ``ExecutionError`` is raised.

    If no dashboard is present, this simply awaits ``engine.run()`` directly.

    Args:
        engine: The ``WorkflowEngine`` instance.
        inputs: Workflow input values.
        dashboard: The ``WebDashboard`` instance, or None.

    Returns:
        The workflow result dict.

    Raises:
        ExecutionError: If the workflow was killed via the dashboard.
    """
    return await _execute_with_stop_signal(engine.run(inputs), dashboard, engine=engine)


def _explicit_resume_sessions(cp: Any) -> dict[str, str]:
    """Return the checkpoint's explicit session continuity map.

    Older checkpoints also recorded automatic sessions keyed only by agent
    name. Those cannot be matched to the invocation that created them, so
    reusing one could continue the wrong conversation; they are dropped with
    one warning and the affected agents start fresh sessions. Saved workflow
    inputs and outputs are unaffected.

    Args:
        cp: The loaded checkpoint.

    Returns:
        The explicit (namespaced ``session_key``) entries.
    """
    from conductor.session_resume import partition_legacy_session_map

    explicit, discarded = partition_legacy_session_map(cp.copilot_session_ids or {})
    if discarded:
        message = (
            f"Checkpoint records {len(discarded)} automatic provider session(s) by agent "
            "name only; they cannot be matched to a specific invocation and will not be "
            "reused. Those agents start fresh sessions (saved workflow outputs are kept)."
        )
        _verbose_console.print(styled("[bold yellow]⚠ Warning:[/bold yellow] {}", message))
    return explicit


async def _resume_with_stop_signal(
    engine: Any,
    current_agent: str,
    dashboard: Any | None,
    checkpoint: Any | None = None,
) -> dict[str, Any]:
    """Resume the workflow engine, racing against a dashboard kill signal.

    Mirrors :func:`_run_with_stop_signal` but invokes ``engine.resume()``.

    Args:
        engine: The ``WorkflowEngine`` instance with restored state.
        current_agent: Name of the agent to resume from.
        dashboard: The ``WebDashboard`` instance, or None.

    Returns:
        The workflow result dict.

    Raises:
        ExecutionError: If the workflow was killed via the dashboard.
    """
    resume_call = (
        engine.resume(current_agent)
        if checkpoint is None
        else engine.resume(current_agent, checkpoint=checkpoint)
    )
    return await _execute_with_stop_signal(resume_call, dashboard, engine=engine)


async def _execute_with_stop_signal(
    engine_coro: Any,
    dashboard: Any | None,
    engine: Any | None = None,
) -> dict[str, Any]:
    """Execute an engine coroutine, racing against a dashboard kill signal.

    Args:
        engine_coro: The coroutine to execute (``engine.run()`` or
            ``engine.resume()``).
        dashboard: The ``WebDashboard`` instance, or None.
        engine: The ``WorkflowEngine`` instance backing ``engine_coro``. When a
            dashboard stop/kill cancels the engine task, this is used to write a
            best-effort checkpoint and emit ``workflow_failed`` so the run is
            never lost silently (issue #245). May be ``None`` (e.g. in unit
            tests that pass a bare coroutine), in which case the checkpoint step
            is skipped.

    Returns:
        The workflow result dict.

    Raises:
        ExecutionError: If the workflow was killed via the dashboard.
    """
    if dashboard is None:
        return await engine_coro

    engine_task = asyncio.create_task(engine_coro)
    stop_task = asyncio.create_task(dashboard.wait_for_stop())

    try:
        done, pending = await asyncio.wait(
            {engine_task, stop_task},
            return_when=asyncio.FIRST_COMPLETED,
        )
    except BaseException:
        engine_task.cancel()
        stop_task.cancel()
        # The engine owns its root deadline. Await orchestration, never its
        # quarantined resource leaves or a second cancel-ack gather.
        while not engine_task.done():
            try:
                await asyncio.wait({engine_task})
            except asyncio.CancelledError:
                continue
        if not engine_task.cancelled():
            engine_task.exception()
        raise

    # Cancel any losing task and drain it. Use ``gather(return_exceptions=True)``
    # so a non-CancelledError stored on the losing task (e.g. dashboard.stop
    # raised, or engine raised right as the kill button fired) does not abort
    # the cleanup loop and leak an un-awaited task.
    for task in pending:
        task.cancel()
    if pending:
        session = getattr(engine, "_execution_session", None)
        if isinstance(session, ExecutionResolverSession) and session.managed:
            while not engine_task.done():
                try:
                    await asyncio.wait({engine_task})
                except asyncio.CancelledError:
                    continue
            if not stop_task.done():
                await asyncio.wait(
                    {stop_task},
                    timeout=max(
                        0,
                        (session.cleanup_deadline or asyncio.get_running_loop().time())
                        - asyncio.get_running_loop().time(),
                    ),
                )
        else:
            await asyncio.gather(*pending, return_exceptions=True)

    if engine_task in done:
        return engine_task.result()

    # Stop/kill won the race. The engine task was in ``pending`` and we just
    # cancelled + drained it. Three outcomes are possible:
    #
    #   * It actually cancelled (``engine_task.cancelled()``) — the engine's
    #     ``except asyncio.CancelledError`` arm ran, which intentionally emits
    #     no ``workflow_failed`` and saves no checkpoint. Give the run a
    #     best-effort checkpoint + terminal event here so progress isn't lost.
    #   * It completed with its own exception (e.g. ``InterruptError`` from a
    #     pause -> Kill that raised inside the loop just as Stop fired). In that
    #     case the engine already emitted ``workflow_failed`` and saved a
    #     checkpoint, so re-raise that exception untouched — do not double-handle.
    #   * It completed with a *result* (swallowed the cancellation and returned).
    #     Unreachable today since ``run``/``resume`` re-raise ``CancelledError``,
    #     but guard against a future refactor by returning that result rather
    #     than emitting a spurious ``workflow_failed`` after ``workflow_completed``.
    if not engine_task.cancelled():
        exc = engine_task.exception()
        if exc is not None:
            raise exc
        return engine_task.result()

    # Single source of truth for the user-facing stop reason: it feeds both the
    # engine's checkpoint/``workflow_failed`` message and the raised exception.
    stop_message = "Workflow stopped by user via dashboard"
    if engine is not None:
        engine.handle_dashboard_stop(stop_message)

    from conductor.exceptions import ExecutionError

    raise ExecutionError(stop_message)


def _emit_loaded_instructions_debug(start_dir: Path | None, enabled: bool) -> None:
    """Discover-and-print the workspace instructions list when the debug flag
    is enabled and auto-discovery actually ran.

    Extracted from :func:`run_workflow_async` so the branch is directly
    testable without spinning up the full workflow runner. ``start_dir`` must
    be the same path that :func:`build_instructions_preamble` was given as
    ``auto_discover_dir`` — sharing the path is what guarantees the printed
    list cannot drift from what was actually loaded.

    Args:
        start_dir: The auto-discovery start directory used by the loader, or
            ``None`` when auto-discovery did not run. ``None`` short-circuits
            so the debug print is a no-op (matching the contract that this
            flag is "meaningful only when --workspace-instructions is set").
        enabled: Whether ``--print-loaded-instructions`` was passed on the
            CLI. ``False`` short-circuits.
    """
    if not enabled or start_dir is None:
        return
    from conductor.config.instructions import discover_workspace_instructions_detailed

    detailed = discover_workspace_instructions_detailed(start_dir)
    _print_loaded_instructions(detailed)


def _print_loaded_instructions(detailed: list[DiscoveredInstruction]) -> None:
    """Emit a human-readable summary of discovered workspace instruction files
    to stderr.

    Format:

    .. code-block:: text

        [workspace-instructions] 4 file(s) loaded from CWD:
          AGENTS.md
            source=AGENTS.md  reason=file-convention
          .github/instructions/csharp-coding-standards.instructions.md
            source=.github/instructions  reason=scope-overlap  applyTo='**/*.cs'
          ...

    Goes to stderr (not stdout) so it doesn't pollute JSON output. Uses a
    plain-print rather than the rich console so it's reliably available in
    background/non-TTY launchers.

    ``DiscoveredInstruction`` is imported under ``TYPE_CHECKING`` only: this
    module has ``from __future__ import annotations``, so the annotation is
    never evaluated at import time, and the lazy import inside
    :func:`_emit_loaded_instructions_debug` is what actually keeps the
    discovery code path out of the module graph when the flag is unused.
    """
    import sys

    from conductor.config.instructions import ALWAYS_ON_SCOPE

    if not detailed:
        # Plain strings on the builtin ``print``: this goes to stderr as a
        # grep label, not through a Rich console. Wrapping it in
        # ``Text.from_markup`` would delete the ``[workspace-instructions]``
        # prefix outright — it starts with a lowercase letter, so Rich reads
        # it as a style tag, and ``print`` then renders the Text's plain form.
        print("[workspace-instructions] 0 files discovered from CWD.", file=sys.stderr)
        return
    print(
        f"[workspace-instructions] {len(detailed)} file(s) discovered from CWD:",
        file=sys.stderr,
    )
    for d in detailed:
        print(f"  {d.path}", file=sys.stderr)
        scope_part = f"  applyTo={d.scope!r}" if d.scope and d.scope != ALWAYS_ON_SCOPE else ""
        print(
            f"    source={d.source}  reason={d.reason}{scope_part}",
            file=sys.stderr,
        )


def _derive_run_mode(*, web: bool, bg_mode: bool) -> RunMode:
    """Derive the fleet run-record ``mode`` field from the web flag and bg mode.

    *bg_mode* is the same value used elsewhere in this module to configure
    ``WebDashboard`` and ``RunContext.bg_mode`` (the ``web_bg`` CLI flag OR
    the captured ``CONDUCTOR_WEB_BG`` launcher marker), so a run is never
    ``"fg-web"`` from the dashboard's perspective but ``"bg"`` from the run
    record's.

    Returns:
        ``"bg"`` for a background run (D1 never prompts for stop
        confirmation on these), ``"fg-web"`` for a foreground run with a
        dashboard, or ``"fg"`` for a plain foreground run.
    """
    if bg_mode:
        return "bg"
    return "fg-web" if web else "fg"


def _write_run_record_for_current_process(
    *,
    event_log_subscriber: Any,
    dashboard: Any,
    workflow_path: Path,
    web: bool,
    bg_mode: bool,
) -> None:
    """Write (or replace) this process's Fleet Manager run record.

    Called from both ``run_workflow_async`` and ``resume_workflow_async``
    (Fleet Manager E2 — see
    ``docs/projects/fleet-manager/fleet-manager.design.md``) once
    ``run_id``, ``event_log_path``, and the dashboard's actual port (if
    any) are all known, so every execution path — foreground, foreground
    with a dashboard, background, and resumed — produces a discoverable
    record, closing the design's blocking problem that only ``--web-bg``
    runs used to be visible.

    A resumed run reuses ``event_log_subscriber.run_id`` (the checkpoint's
    ``existing_run_id`` when available), so calling this again for the
    same ``run_id`` *replaces* the prior record (``write_run_record``'s
    ``os.replace``) rather than creating a second one.

    ``workflow_name`` is derived from ``workflow_path.stem`` rather than
    the YAML-declared ``config.workflow.name`` — the two can differ, and
    ``CheckpointManager`` names checkpoint files after the workflow file's
    stem (``engine/checkpoint.py`` uses ``workflow_path.stem`` for both
    the checkpoint filename prefix and the periodic-checkpoint glob), so a
    fleet consumer resolving *this run's* checkpoints via
    ``workflow_name`` + ``run_id`` needs the same stem or the lookup silently
    finds nothing.

    Never raises: a failure to write this diagnostic/discovery record must
    not abort the workflow it describes.
    """
    from conductor.cli.self_run import SELF_RUN_ID_ENV
    from conductor.engine.checkpoint import CheckpointManager
    from conductor.fleet.records import RunRecord, write_run_record

    # Export the id so descendants inherit it. This is what makes `stop`'s
    # self-exclusion signal 1 work for a *foreground* run: signal 2 is
    # bg-only by definition and signal 3 walks `/proc`, so without this a fg
    # run has no self-detection at all off Linux, and an agent step running
    # `conductor stop --all` terminates its own workflow (issue #399). Set
    # before the write so it holds even if the write fails.
    os.environ[SELF_RUN_ID_ENV] = event_log_subscriber.run_id

    try:
        write_run_record(
            RunRecord(
                run_id=event_log_subscriber.run_id,
                pid=os.getpid(),
                workflow_path=str(workflow_path),
                workflow_name=workflow_path.stem,
                started_at=datetime.now(UTC).isoformat(),
                event_log_path=str(event_log_subscriber.path),
                port=(dashboard.port if dashboard is not None else None),
                mode=_derive_run_mode(web=web, bg_mode=bg_mode),
                checkpoint_dir=str(CheckpointManager.get_checkpoints_dir()),
            )
        )
    except Exception as exc:
        logger.warning("Failed to write fleet run record", exc_info=True)
        # Conductor installs no logging handlers, so the line above reaches
        # `logging.lastResort` as unattributed stderr. Without the record
        # this run is invisible to `stop`/`status`/`fleet list`, i.e.
        # silently back to the bug the run record exists to fix, so say so
        # where the user will see it. (Under --web-bg the child's stderr is
        # itself a temp log the parent captures -- this exact warning line
        # is what the parent's `bg_runner._finalize_background_launch`
        # points at via `_tail_log` when its own run-record poll times out.
        # That gate no longer fails the launch over a missing record --
        # issue #435 downgraded it to a warning, surfaced via
        # `cli/app.py::_print_web_bg_no_run_record_notice` -- because the
        # child may be executing perfectly normally; this line is what
        # actually carries the underlying cause into the captured bg
        # stderr log for the user to find.)
        #
        # Guarded with BaseException, not Exception: rich turns a broken
        # pipe into `SystemExit` (`Console._on_broken_pipe`), which would
        # sail past every `except Exception` between here and the top of
        # `conductor run` and kill the workflow this diagnostic describes --
        # breaking this function's "never raises" contract. A full disk
        # triggers both halves at once: the record write fails *and* the
        # stderr write fails.
        try:
            make_console(stderr=True).print(
                styled(
                    "[bold yellow]Warning:[/bold yellow] could not write this run's fleet "
                    "record ({}). It will not appear in `conductor status` / `fleet list` "
                    "and cannot be stopped with `conductor stop`; use Ctrl-C or `kill {}`.",
                    exc,
                    os.getpid(),
                )
            )
        except BaseException:  # noqa: BLE001 - a diagnostic must not kill the run
            logger.debug("Could not print the run-record warning", exc_info=True)


def _remove_run_record_for_current_process_safe() -> None:
    """Remove this process's Fleet Manager run record, tolerating failure.

    Wraps ``conductor.fleet.records.remove_run_record_for_current_process``
    so a failure while scanning/removing the record (e.g. a permission
    error creating/reading ``run_records_dir()``) cannot abort the rest of
    the caller's ``finally`` block — stopping the dashboard, closing the
    event log, and closing file logging must still happen even when this
    diagnostic/discovery cleanup step fails.
    """
    from conductor.fleet.records import remove_run_record_for_current_process

    try:
        remove_run_record_for_current_process()
    except Exception:
        logger.warning("Failed to remove fleet run record", exc_info=True)


def _scrub_exception_fields(exc: BaseException, redactor: RunRedactor) -> BaseException:
    """Scrub registered secret values from the fields a CLI error render reads.

    ``print_error`` renders exception args and structured ``ConductorError``
    fields, while ``OSError.__str__`` reads its structured filename and error
    attributes instead of rebuilt args. This runs at the run/resume boundary
    *before* the redactor is cleared, so the same escaping exception object
    cannot carry plaintext into the later CLI renderer. Ordinary exceptions keep
    their identity and classification. Group messages are immutable, so only
    affected group wrappers are rebuilt, retaining their ordinary child objects.
    """
    if not redactor.active:
        return exc

    from conductor.exceptions import ConductorError

    seen: dict[int, BaseException] = {}

    def scrub_nested(error: BaseException) -> None:
        if id(error) in seen:
            return
        seen[id(error)] = error
        if isinstance(error, BaseExceptionGroup):
            for child in error.exceptions:
                scrub_nested(child)
        if error.__cause__ is not None:
            scrub_nested(error.__cause__)
        if error.__context__ is not None:
            scrub_nested(error.__context__)
        if hasattr(error, "__notes__"):
            error.__notes__ = [redactor.scrub(note) for note in error.__notes__]
        error.args = tuple(redactor.scrub(arg) for arg in error.args)
        if isinstance(error, ConductorError):
            for attribute in ("suggestion", "file_path", "field_path"):
                value = getattr(error, attribute, None)
                if isinstance(value, (str, bytes)):
                    setattr(error, attribute, redactor.scrub(value))
        if isinstance(error, OSError):
            for attribute in ("strerror", "filename", "filename2"):
                value = getattr(error, attribute, None)
                if isinstance(value, (str, bytes)):
                    setattr(error, attribute, redactor.scrub(value))

    scrub_nested(exc)
    replacements: dict[int, BaseException] = {}

    def rebuild(error: BaseException) -> BaseException:
        if id(error) in replacements:
            return replacements[id(error)]
        safe = error
        if isinstance(error, BaseExceptionGroup):
            children = [rebuild(child) for child in error.exceptions]
            message = redactor.scrub(error.message)
            if message != error.message or any(
                child is not original
                for child, original in zip(children, error.exceptions, strict=True)
            ):
                safe = BaseExceptionGroup(message, children).with_traceback(error.__traceback__)
                safe.__suppress_context__ = error.__suppress_context__
                if hasattr(error, "__notes__"):
                    safe.__notes__ = list(error.__notes__)
        replacements[id(error)] = safe
        return safe

    for error in seen.values():
        rebuild(error)
    for error in seen.values():
        safe = replacements[id(error)]
        if error.__cause__ is not None:
            safe.__cause__ = replacements[id(error.__cause__)]
        if error.__context__ is not None:
            safe.__context__ = replacements[id(error.__context__)]
    return replacements[id(exc)]


def _scrub_workflow_terminated(
    exc: WorkflowTerminated,
    redactor: RunRedactor | None,
) -> WorkflowTerminated:
    """Re-create a ``WorkflowTerminated`` with its rendered fields scrubbed.

    ``message`` / ``output`` / ``reason`` / ``suggestion`` are all
    Jinja-rendered from the workflow context and may carry a declared secret
    value (Oracle R2-NF3) — and the CLI's terminate handler prints exactly
    these fields to stdout. The scrubbed exception is therefore built as a
    copy at this boundary (the CLI print sites stay out of the diff);
    ``terminated_by`` is a step name, never rendered from context, and is
    preserved verbatim. Identity passthrough when the redactor is missing or
    inactive (byte parity for secret-less runs); the original exception is
    never mutated.
    """
    if redactor is None or not redactor.active:
        return exc
    return WorkflowTerminated(
        redactor.scrub(exc.args[0] if exc.args else ""),
        output=redactor.scrub_event_data(exc.output),
        reason=redactor.scrub(exc.reason),
        terminated_by=exc.terminated_by,
        suggestion=redactor.scrub(exc.suggestion) if exc.suggestion is not None else None,
    )


def _write_terminal_record_for_current_process(
    *,
    event_log_subscriber: Any,
    workflow_path: Path | None,
    started_at: str,
    status: str,
    output: dict[str, Any],
    error_type: str | None,
    error_message: str | None,
    engine: WorkflowEngine | None,
    bg_stderr_log: str | None = None,
    bg_stdout_log: str | None = None,
    service_metadata: dict[str, str] | None = None,
) -> None:
    """Write this run's Fleet Manager *terminal* run record (MCP server plan E2).

    Called from the ``finally`` block of both ``run_workflow_async`` and
    ``resume_workflow_async``, immediately before
    :func:`_remove_run_record_for_current_process_safe` removes the *live*
    record — so a completed run remains resolvable by ``run_id`` after this
    process exits (the design's "one genuinely new artifact"). A resumed
    run reuses its predecessor's ``run_id``, so this replaces the earlier
    terminal record rather than creating a second one, exactly as
    ``write_run_record`` already does for the live record.

    No-op when ``event_log_subscriber`` is ``None``: without one, no
    ``run_id`` was ever established for this process (e.g. a failure
    before the JSONL subscriber was even constructed), so there is no live
    record for this to replace and nothing to key a terminal record by.
    ``workflow_path`` is likewise permitted to be ``None`` (``resume``'s
    ``resolved_workflow_path`` is not assigned until after checkpoint
    resolution succeeds) but is only ever dereferenced once
    ``event_log_subscriber`` has already been confirmed non-``None``, since
    the JSONL subscriber is always constructed after the workflow path is
    resolved on every call path.

    Token/cost totals are read from ``engine.get_execution_summary()``
    *unconditionally* — not gated on ``config.workflow.cost.show_summary``
    the way the console usage-summary display is — because a terminal
    record that silently omits cost for every run where that display
    happens to be off is worse than one that omits cost never. ``engine``
    may itself be ``None`` (a failure before ``WorkflowEngine`` was
    constructed), in which case the totals are left ``None``/``0``.

    ``bg_stderr_log``/``bg_stdout_log`` are the launcher-handoff values the
    caller captured at entry; the environment no longer holds them.

    ``service_metadata`` is the caller's already-scrubbed snapshot of the
    reserved ``conductor_service*`` metadata (ownership, occurrence), so Fleet
    can group and retain a service pass without reading its event log. Other
    workflow metadata, of any type, is never copied here.

    Never raises: a diagnostic write must not break the dashboard/event-log
    cleanup that runs immediately after this in the same ``finally`` block.
    """
    if event_log_subscriber is None:
        return
    if workflow_path is None:
        # Defensive only: every call path constructs `event_log_subscriber`
        # strictly after resolving its workflow path, so this should be
        # unreachable in practice -- but a diagnostic write must not raise
        # an `AttributeError` on `workflow_path.stem` below if it somehow
        # is.
        logger.warning("Terminal run record skipped: no workflow_path available")
        return

    from conductor.fleet.records import TerminalRunRecord, write_terminal_record

    total_tokens: int | None = None
    total_cost_usd: float | None = None
    unpriced_agent_count = 0
    billing: AggregateBilling | None = None
    if engine is not None:
        try:
            usage = engine.get_execution_summary().get("usage")
        except Exception:
            logger.warning("Failed to read usage summary for terminal run record", exc_info=True)
            usage = None
        if usage is not None:
            total_tokens = usage.get("total_tokens")
            total_cost_usd = usage.get("total_cost_usd")
            unpriced_agent_count = usage.get("unpriced_agent_count", 0)
            # Non-strict: the value is engine-built and this writer must never raise.
            billing = AggregateBilling.from_wire(usage.get("billing"))

    try:
        write_terminal_record(
            TerminalRunRecord(
                run_id=event_log_subscriber.run_id,
                workflow_path=str(workflow_path),
                workflow_name=workflow_path.stem,
                started_at=started_at,
                ended_at=datetime.now(UTC).isoformat(),
                status=status,
                output=output,
                error_type=error_type,
                error_message=error_message,
                total_tokens=total_tokens,
                total_cost_usd=total_cost_usd,
                unpriced_agent_count=unpriced_agent_count,
                event_log_path=str(event_log_subscriber.path),
                bg_stderr_log=bg_stderr_log,
                bg_stdout_log=bg_stdout_log,
                billing=billing,
                service=service_metadata or None,
            )
        )
    except Exception:
        logger.warning("Failed to write terminal run record", exc_info=True)


def _service_metadata_snapshot(config: Any, redactor: RunRedactor | None) -> dict[str, str]:
    """The run's reserved service metadata, scrubbed, for its terminal record.

    Never raises: a diagnostic enrichment must not affect the run's outcome.
    """
    try:
        from conductor.service.metadata import service_metadata_snapshot

        snapshot = service_metadata_snapshot(config.workflow.metadata)
        if redactor is not None and redactor.active:
            snapshot = {key: redactor.scrub(value) for key, value in snapshot.items()}
        return snapshot
    except Exception:
        logger.warning("Failed to snapshot service metadata", exc_info=True)
        return {}


def _resume_service_metadata(checkpoint: CheckpointData) -> dict[str, str]:
    from conductor.fleet.records import read_terminal_record
    from conductor.fleet.summary import stream_event_log
    from conductor.service.metadata import service_metadata_snapshot

    snapshot = service_metadata_snapshot(checkpoint.service_metadata)
    if snapshot:
        return snapshot
    if checkpoint.run_id:
        try:
            terminal = read_terminal_record(checkpoint.run_id)
            snapshot = service_metadata_snapshot(terminal.service if terminal else None)
            if snapshot:
                return snapshot
        except Exception:
            logger.warning("Failed to recover service metadata from terminal record", exc_info=True)
    if checkpoint.event_log_path:
        try:
            for event in stream_event_log(
                Path(checkpoint.event_log_path), keep_types=frozenset({"workflow_started"})
            ):
                data = event.get("data")
                if event.get("type") != "workflow_started" or not isinstance(data, dict):
                    continue
                if data.get("subworkflow_path"):
                    continue
                return service_metadata_snapshot(data.get("metadata"))
        except OSError:
            logger.warning("Failed to recover service metadata from event log", exc_info=True)
    return {}


async def run_workflow_async(
    workflow_path: Path,
    inputs: dict[str, Any],
    provider_override: str | None = None,
    skip_gates: bool = False,
    log_file: Path | None = None,
    no_interactive: bool = False,
    *,
    web: bool = False,
    web_port: int = 0,
    web_bg: bool = False,
    metadata: dict[str, str] | None = None,
    workspace_instructions: bool = False,
    cli_instructions: list[str] | None = None,
    print_loaded_instructions: bool = False,
    environment: str | None = None,
    oci_files: OciWorkflowFiles | None = None,
    gates: str | None = None,
    exit_on_completion: bool = False,
) -> dict[str, Any]:
    """Execute a workflow asynchronously.

    Args:
        workflow_path: Path to the workflow YAML file.
        inputs: Workflow input values.
        provider_override: Optional provider name to override workflow config.
        skip_gates: If True, auto-selects first option at human gates.
        log_file: Optional path to write full debug output to a file.
        no_interactive: If True, disables the keyboard interrupt listener.
        web: If True, start a real-time web dashboard.
        web_port: Port for the web dashboard (0 = auto-select).
        web_bg: If True, auto-shutdown dashboard after workflow + client disconnect.
        metadata: Optional CLI metadata to merge on top of YAML-declared metadata.
        workspace_instructions: If True, auto-discover workspace instruction files.
        cli_instructions: Optional list of instruction file paths from CLI.
        print_loaded_instructions: If True, print the resolved instruction file
            list (with scope and inclusion reason) to stderr before running.
            No-op unless ``workspace_instructions`` is also True.
        environment: Optional execution environment name or path to an
            environment document, resolved against the workflow file's
            directory and handed to the engine as ``execution_environment``.
        gates: Explicit gate policy (``fail``/``skip``/``wait``); ``None``
            leaves it to ``skip_gates``.
        exit_on_completion: Skip the post-execution dashboard wait so the
            process ends (and writes its terminal record) as soon as the
            workflow does, even with connected dashboard clients.

    Returns:
        The workflow output as a dictionary.

    Raises:
        ConductorError: If workflow execution fails.
    """
    from conductor.events import WorkflowEventEmitter

    # First, before any setup can spawn a process that would inherit them.
    handoff = _consume_launcher_handoff()
    bg_mode = handoff.bg_mode(web_bg)
    dashboard_failure_is_fatal = _is_scoped_bg_child(web_bg, web_port, handoff)

    start_time = time.time()
    # Captured once, up front, so the terminal run record (MCP server plan
    # E2) reports the same start time regardless of which exit path below
    # actually writes it.
    started_at_iso = datetime.now(UTC).isoformat()

    # Initialize file logging if requested
    if log_file is not None:
        try:
            init_file_logging(log_file)
        except OSError as e:
            _verbose_console.print(
                styled(
                    "[bold yellow]Warning:[/bold yellow] Cannot open log file {}: {}", log_file, e
                )
            )

    # Always create event emitter and JSONL log subscriber
    emitter = WorkflowEventEmitter()
    event_log_subscriber: Any = None
    telemetry_subscriber: Any = None
    dashboard: Any = None

    # Terminal-outcome locals (MCP server plan E2): populated on every exit
    # path below -- clean completion, an explicit `WorkflowTerminated`, or
    # an unexpected exception -- so the `finally` block can write a
    # terminal run record describing whichever outcome actually occurred,
    # even when it happens before the engine is ever constructed.
    terminal_status = "failed"
    terminal_output: dict[str, Any] = {}
    terminal_error_type: str | None = None
    terminal_error_message: str | None = None
    engine: WorkflowEngine | None = None
    config: Any = None
    # Secret machinery owned by the CLI: created in ``_prepare_run_secrets``
    # and injected into the engine constructor, so the engine's session is
    # non-owning and never clears it. The outermost finally clears both and
    # restores the redaction contextvar after the run's final sinks drain.
    secret_cache: SecretValueCache | None = None
    secret_redactor: RunRedactor | None = None
    redaction_token: Token[RunRedactor | None] | None = None

    if web:
        from conductor.web.server import WebDashboard

        dashboard = WebDashboard(
            emitter,
            host="127.0.0.1",
            port=web_port,
            bg=bg_mode,
            workflow_root=Path(workflow_path).resolve().parent,
        )

    try:
        # Log workflow loading
        verbose_log(f"Loading workflow: {workflow_path}")

        if oci_files is None:
            # A registry-cached path must carry its declared requirements
            # before anything loads or runs; repair it at its recorded SHA.
            from conductor.registry.cache import ensure_cached_workflow

            workflow_path = await asyncio.to_thread(ensure_cached_workflow, Path(workflow_path))

        # Load configuration
        load_start = time.time()
        config = (
            ConfigLoader(oci_files=oci_files).load(workflow_path)
            if oci_files is not None
            else load_config(workflow_path)
        )
        if oci_files is None:
            await asyncio.to_thread(_prepare_subworkflow_sources, config, Path(workflow_path))
        verbose_log_timing("Configuration loaded", time.time() - load_start)

        # Merge CLI metadata on top of YAML-declared metadata
        if metadata:
            config.workflow.metadata.update(metadata)

        # Log workflow details
        verbose_log(f"Workflow: {config.workflow.name}")
        verbose_log(f"Entry point: {config.workflow.entry_point}")
        verbose_log(f"Agents: {len(config.agents)}")

        # Start the dashboard only after config validation succeeds — never
        # before. Binding the port before ``load_config`` meant a workflow
        # that fails to even parse still left a live socket that
        # ``--web-bg``'s launcher (and a concurrent ``conductor status``)
        # would read as "started" (issue #410). Deliberately placed here
        # rather than after ``_build_mcp_servers`` / plugin prefetch below:
        # those can take tens of seconds (git clone), and the launcher's own
        # port-reachability probe must not have to wait them out.
        if dashboard is not None:
            try:
                await dashboard.start()
                from conductor.cli.app import is_verbose

                if is_verbose():
                    _verbose_console.print(
                        styled("[bold cyan]Dashboard:[/bold cyan] {}", dashboard.url)
                    )
            except Exception as e:
                # Never leave ``dashboard`` pointing at one whose ``start()``
                # failed — set this *before* the bg_mode branch below so the
                # unconditional ``finally: dashboard.stop()`` further down
                # can't await a serve task that never came up. Awaiting it
                # would re-raise the same underlying failure (or worse, a
                # bare ``SystemExit`` from uvicorn's own bind-failure path,
                # which isn't even an ``Exception`` and would escape the
                # CLI's error handler) and silently replace the informative
                # RuntimeError below with that raw exception instead.
                dashboard = None
                if dashboard_failure_is_fatal:
                    # In a ``--web-bg`` child, silently continuing without a
                    # dashboard would leave the port never reachable, which
                    # the launcher's own probe (``bg_runner._wait_for_server``)
                    # interprets as either a false success (fast workflow) or
                    # a reason to kill an otherwise-healthy long-running
                    # workflow (issue #410) — neither of which reports the
                    # real cause. Propagate instead so the child exits
                    # non-zero and the launcher's existing "process exited"
                    # path surfaces this actual error via the stderr log.
                    raise RuntimeError(f"Dashboard failed to start: {e}") from e
                _verbose_console.print(
                    styled(
                        "[bold yellow]Warning:[/bold yellow] Dashboard failed to "
                        "start: {}. Continuing without dashboard.",
                        e,
                    )
                )

        # Start JSONL event log subscriber (always-on structured diagnostics)
        from conductor.engine.event_log import EventLogSubscriber

        event_log_subscriber = EventLogSubscriber(
            config.workflow.name, fallback_run_id=handoff.run_id
        )
        emitter.subscribe(event_log_subscriber.on_event)

        from conductor.telemetry.setup import init_tracer_provider
        from conductor.telemetry.subscriber import TelemetrySubscriber

        telemetry_subscriber = TelemetrySubscriber(
            init_tracer_provider(
                run_id=event_log_subscriber.run_id,
            )
        )
        emitter.subscribe(telemetry_subscriber.on_event)

        # Write the Fleet Manager run record (E2): this is the first point
        # where run_id, event_log_path, and the already-started dashboard's
        # port (dashboard.start() ran earlier, above, before this try block)
        # are all available.
        _write_run_record_for_current_process(
            event_log_subscriber=event_log_subscriber,
            dashboard=dashboard,
            workflow_path=workflow_path,
            web=web,
            bg_mode=bg_mode,
        )

        # Opportunistic event-log retention sweep (E5 — D3). Best-effort and
        # settings-driven (enabled by default, keep_last = 200): never
        # raises, and the design measured a full 1522-file scan at
        # ~0.136s, so this cannot meaningfully delay a run.
        from conductor.fleet.retention import maybe_prune_event_logs

        maybe_prune_event_logs()

        # Subscribe console output to the event emitter
        console_subscriber = ConsoleEventSubscriber()
        emitter.subscribe(console_subscriber.on_event)

        # Resolve the execution environment and prepare the run's secret
        # machinery up front — BEFORE the inputs print below and BEFORE
        # ``_build_mcp_servers``: an input value equal to a declared secret
        # must never reach the console / ``--log-file`` / bg capture logs
        # before the redactor exists, and a broken reference must fail here,
        # before any network or plugin-fetch work, through the CLI's existing
        # error printer (the engine would otherwise compile the same manifest
        # and index at construction, mid-setup).
        resolved_environment = None
        # ``is not None``, not truthiness: an explicitly empty selection
        # (``--environment ""``, e.g. an unset variable forwarded as
        # ``--environment "$ENVIRONMENT"``) must reach ``resolve_environment``
        # and fail clearly, not silently fall back to the built-in
        # environment — matching ``conductor validate``.
        if environment is not None:
            from conductor.config.environment import resolve_environment

            resolved_environment = resolve_environment(
                environment,
                workflow_dir=Path.cwd() if oci_files is not None else workflow_path.parent,
            )

        secret_cache, secret_redactor, secret_uses = _prepare_run_secrets(
            config, resolved_environment, emitter
        )
        # The contextvar token is captured BEFORE any sink below can emit
        # (inputs print, MCP build, engine events) and is restored in the
        # outermost finally — token discipline, never ``set_current(None)``.
        redaction_token = redaction.set_current(secret_redactor)

        if inputs:
            # ``ensure_ascii=False`` so the panel shows real non-ASCII input values
            # rather than ``\uXXXX`` escapes (issue #356). The active run
            # redactor scrubs the *inputs* before serialization — scrubbing
            # the serialized string instead would miss any secret containing
            # quotes, backslashes, or newlines, which JSON escaping rewrites
            # (identity passthrough when no secrets are registered, so a
            # secret-less run is byte-identical, and the inputs mapping
            # itself is never mutated).
            verbose_log_section(
                "Workflow Inputs",
                json.dumps(secret_redactor.scrub_event_data(inputs), indent=2, ensure_ascii=False),
            )

        # Apply provider override if specified.
        # Reassigning ``runtime.provider`` to a string re-triggers the
        # before-validator on ``RuntimeConfig`` and coerces it back to a
        # ``ProviderSettings`` with default fields, intentionally
        # discarding any structured provider config from YAML.
        _apply_provider_override(config, provider_override)

        # Build workspace instructions preamble
        instructions_preamble: str | None = None
        if workspace_instructions or cli_instructions or config.workflow.instructions:
            from conductor.config.instructions import build_instructions_preamble

            # Compute the auto-discovery start dir once and share it between
            # the loader and the --print-loaded-instructions debug dump. If
            # these diverged (e.g. the cwd changed between the two calls, or
            # one was passed a different path), the printed list would no
            # longer reflect what was actually loaded — defeating the whole
            # purpose of the debug flag.
            start_dir = Path.cwd() if workspace_instructions else None

            instructions_preamble = build_instructions_preamble(
                auto_discover_dir=start_dir,
                yaml_instructions=config.workflow.instructions or None,
                cli_instruction_paths=cli_instructions,
            )
            if instructions_preamble:
                verbose_log(
                    f"Workspace instructions loaded ({len(instructions_preamble)} chars)",
                    style="cyan",
                )

            # --print-loaded-instructions: dump the resolved discovery list to
            # stderr for debugging. Only meaningful when auto-discovery ran,
            # and must use the same start_dir as the loader above so the
            # printed list cannot silently drift from what was loaded.
            _emit_loaded_instructions_debug(start_dir, print_loaded_instructions)

        # Convert MCP servers from workflow config to SDK format
        mcp_servers = await _build_mcp_servers(config, secrets=secret_uses)

        # Acquire declared plugin sources before anything runs, so a cold
        # cache costs a visible startup step rather than a stalled agent.
        plugin_marketplaces = (
            await _prefetch_plugin_sources(config, workflow_path) if oci_files is None else {}
        )

        # Check if workflow uses multiple providers (has per-agent provider overrides)
        uses_multi_provider = any(
            isinstance(agent, AgentDef) and agent.provider is not None for agent in config.agents
        )

        if uses_multi_provider:
            verbose_log("Multi-provider mode: agents use different providers", style="cyan")
        else:
            verbose_log(
                f"Single provider mode: {_describe_provider(config.workflow.runtime.provider)}"
            )

        # Use ProviderRegistry for multi-provider support
        async with ProviderRegistry(config, mcp_servers=mcp_servers) as registry:
            # Create and run workflow engine
            verbose_log("Starting workflow execution...")

            # Set up interrupt listener if interactive mode is enabled
            # Disabled in --web mode since the CLI isn't used for interaction
            interrupt_event: asyncio.Event | None = None
            listener = None
            if not no_interactive and not web and sys.stdin.isatty():
                from conductor.interrupt.listener import KeyboardListener

                interrupt_event = asyncio.Event()
                listener = KeyboardListener(interrupt_event=interrupt_event)
            elif web:
                # In --web mode: no keyboard listener, but still need interrupt_event
                # so POST /api/stop can interrupt the running agent mid-execution
                interrupt_event = asyncio.Event()

            from conductor.engine.workflow import RunContext

            engine = WorkflowEngine(
                config,
                registry=registry,
                skip_gates=skip_gates,
                gates=gates,
                workflow_path=workflow_path,
                interrupt_event=interrupt_event,
                event_emitter=emitter,
                keyboard_listener=listener,
                web_dashboard=dashboard,
                instructions_preamble=instructions_preamble,
                plugin_marketplaces=plugin_marketplaces,
                execution_environment=resolved_environment,
                oci_files=oci_files,
                oci_provider_override=(provider_override or None)
                if oci_files is not None
                else None,
                secret_cache=secret_cache,
                redactor=secret_redactor,
                run_context=RunContext(
                    run_id=event_log_subscriber.run_id if event_log_subscriber else "",
                    log_file=str(event_log_subscriber.path) if event_log_subscriber else "",
                    dashboard_port=(dashboard.port if dashboard is not None else None),
                    bg_mode=bg_mode,
                    bg_stderr_log=handoff.bg_stderr_log,
                    bg_stdout_log=handoff.bg_stdout_log,
                ),
            )

            # Share interrupt_event with dashboard so POST /api/stop can abort agents
            if dashboard is not None and interrupt_event is not None:
                dashboard.set_interrupt_event(interrupt_event)

            # Share the guidance sink with the dashboard so POST /api/guidance
            # can push mid-run text into the engine (issue #400). Unlike
            # set_interrupt_event this doesn't need interrupt_event -- a plain
            # --web run with no keyboard listener still accepts guidance.
            if dashboard is not None:
                dashboard.set_guidance_sink(engine.submit_guidance)

            terminate_exc: WorkflowTerminated | None = None
            try:
                if listener is not None:
                    await listener.start()
                    _verbose_console.print(
                        Text.from_markup("[dim]Press Esc to interrupt and provide guidance[/dim]")
                    )

                result = await _run_with_stop_signal(engine, inputs, dashboard)
            except WorkflowTerminated as exc:
                # Explicit `type: terminate status: failed` is an intentional
                # outcome, not a crash — defer the raise so the dashboard
                # stays alive for the same post-execution lifecycle as a
                # successful run. Without this deferral the dashboard dies
                # immediately and a `--web` / `--web-bg` user cannot see the
                # rendered TerminateNode / red "Workflow Terminated" banner.
                # Resume hint is still suppressed: explicit terminations are
                # not resumable (defense-in-depth — see issue #219).
                terminate_exc = exc
                result = exc.output
            except BaseException:
                _print_resume_instructions(engine)
                raise
            finally:
                if listener is not None:
                    await listener.stop()

            # Capture the terminal outcome for the Fleet Manager terminal
            # run record (MCP server plan E2) -- both a clean completion
            # and an explicit `type: terminate` reach this point, so this
            # is the one place that covers both.
            terminal_output = result
            if terminate_exc is None:
                terminal_status = "success"
            else:
                terminal_status = "failed"
                terminal_error_type = "WorkflowTerminated"
                terminal_error_message = terminate_exc.reason

            # Log completion
            verbose_log_timing("Total workflow execution", time.time() - start_time)
            if terminate_exc is None:
                verbose_log("Workflow completed successfully", style="green")
            else:
                verbose_log(
                    f"Workflow terminated explicitly at '{terminate_exc.terminated_by}'",
                    style="yellow",
                )

            # Display usage summary if cost tracking is enabled
            if config.workflow.cost.show_summary:
                summary = engine.get_execution_summary()
                if "usage" in summary:
                    display_usage_summary(summary["usage"])

            # Post-execution dashboard lifecycle — runs for both clean exits
            # and explicit-terminate failures so the user can observe the
            # final dashboard state in either case.
            if dashboard is not None and not exit_on_completion:
                # Auto-shutdown if either --web-bg was passed directly or
                # this is a background child process (captured launcher marker)
                if bg_mode:
                    await dashboard.wait_for_clients_disconnect()
                else:
                    from conductor.cli.app import is_verbose

                    if is_verbose():
                        banner = (
                            Text.from_markup("[bold yellow]Workflow terminated.[/bold yellow]")
                            if terminate_exc is not None
                            else Text.from_markup("[bold green]Workflow complete.[/bold green]")
                        )
                        _verbose_console.print(
                            styled(
                                "\n{} Dashboard still running at {} — press "
                                "[bold]Ctrl+C[/bold] to exit.",
                                banner,
                                dashboard.url,
                            )
                        )
                    with contextlib.suppress(asyncio.CancelledError):
                        await asyncio.Event().wait()

            if terminate_exc is not None:
                # Re-raise so the CLI handler emits the non-zero exit code
                # and prints the structured termination message/output. The
                # exception is re-created with scrubbed rendered fields —
                # the CLI's terminate printer reads message/output/reason/
                # suggestion verbatim, so the scrub happens here at the
                # boundary rather than at the print sites.
                raise _scrub_workflow_terminated(terminate_exc, secret_redactor)
            if secret_redactor is not None and secret_redactor.active:
                # Final stdout sink: app.py prints the returned dict (normal
                # and --silent paths alike), so the boundary returns a
                # scrubbed copy — the engine-produced dict is never mutated.
                return secret_redactor.scrub_event_data(result)
            return result
    except BaseException as exc:
        if not isinstance(exc, WorkflowTerminated):
            # An unexpected failure -- either a setup error before the
            # engine ever ran (config load, plugin prefetch, dashboard
            # startup, ...) or one that escaped the inner try/except above.
            # `WorkflowTerminated` is excluded: its terminal outcome was
            # already captured where it was raised, above, and re-raising
            # it here must not clobber that with a generic "failed"/no
            # message (MCP server plan E2).
            escaping = exc
            if secret_redactor is not None and secret_redactor.active:
                # The escaping exception reaches ``cli.app.print_error``
                # AFTER the redactor is cleared below, so the fields the
                # error renderer reads are scrubbed here at the boundary.
                escaping = _scrub_exception_fields(exc, secret_redactor)
            terminal_status = "failed"
            terminal_error_type = type(escaping).__name__
            terminal_error_message = str(escaping)
            if escaping is not exc:
                raise escaping from None
        raise
    finally:
        session = getattr(engine, "_execution_session", None)
        if isinstance(session, ExecutionResolverSession):
            session.retain_registry_cleanup()
        try:
            # Scrub the terminal-record copies while the redactor still holds
            # the registered values: the CLI-owned pair is cleared only in
            # the inner finally below, after these sinks drain. The redactor
            # copies — the terminal locals above keep the engine-produced
            # values untouched (Oracle R1-B7).
            record_output = terminal_output
            record_error_type = terminal_error_type
            record_error_message = terminal_error_message
            if secret_redactor is not None and secret_redactor.active:
                record_output = secret_redactor.scrub_event_data(terminal_output)
                record_error_type = (
                    None
                    if terminal_error_type is None
                    else secret_redactor.scrub(terminal_error_type)
                )
                record_error_message = (
                    None
                    if terminal_error_message is None
                    else secret_redactor.scrub(terminal_error_message)
                )

            # Write the terminal run record (MCP server plan E2) before
            # removing the live one below, so a completed run remains
            # resolvable by run_id after this process exits. Never raises --
            # see the helper's own docstring.
            _write_terminal_record_for_current_process(
                event_log_subscriber=event_log_subscriber,
                workflow_path=workflow_path,
                started_at=started_at_iso,
                status=terminal_status,
                output=record_output,
                error_type=record_error_type,
                error_message=record_error_message,
                engine=engine,
                bg_stderr_log=handoff.bg_stderr_log,
                bg_stdout_log=handoff.bg_stdout_log,
                service_metadata=(
                    _service_metadata_snapshot(config, secret_redactor)
                    if config is not None
                    else None
                ),
            )

            # Clean up the Fleet Manager run record on every exit path (E2 —
            # normal completion, an explicit WorkflowTerminated re-raise, or an
            # unexpected exception all funnel through this finally). Unlike the
            # legacy PID file (removed only by a background child), this runs
            # unconditionally: foreground and foreground-with-dashboard runs now
            # write a record too and must remove it on exit just the same.
            # Guarded (never raises) so a failure here cannot prevent the
            # dashboard/event-log/file-logging cleanup below from running.
            _remove_run_record_for_current_process_safe()

            if dashboard is not None:
                try:
                    session = getattr(engine, "_execution_session", None)
                    if isinstance(session, ExecutionResolverSession):
                        await session.close_cli_resource(dashboard.stop())
                    else:
                        await dashboard.stop()
                except Exception:  # noqa: BLE001 -- teardown must preserve the workflow outcome.
                    logger.warning(
                        "Failed to stop dashboard during workflow cleanup", exc_info=True
                    )

            if telemetry_subscriber is not None:
                # Spans still open here never saw a terminal workflow event
                # (interrupt/cancellation escaping the engine) — mark them
                # failed rather than let them read as clean completions.
                # ``telemetry_closed`` is written outside the emitter, so the
                # scrubbed copies above are the arguments it receives.
                telemetry_subscriber.close(
                    failed=terminal_status != "success",
                    error_type=record_error_type,
                    error_message=record_error_message,
                )

            # Close JSONL event log and report path
            if event_log_subscriber is not None:
                try:
                    event_log_subscriber.close()
                    _verbose_console.print(
                        styled("[dim]Event log written to: {}[/dim]", event_log_subscriber.path)
                    )
                except Exception:  # noqa: BLE001 -- teardown must preserve the workflow outcome.
                    logger.warning("Failed to close workflow event log", exc_info=True)

            # Report log file path to stderr and close file logging
            if log_file is not None and _file_console is not None:
                _verbose_console.print(styled("[dim]Log written to: {}[/dim]", log_file))
            try:
                close_file_logging()
            except Exception:  # noqa: BLE001 -- teardown must preserve the workflow outcome.
                logger.warning("Failed to close workflow file logging", exc_info=True)
        finally:
            # Secret cleanup is the CLI's responsibility (the injected pair
            # makes the engine's session non-owning) and runs only here —
            # after the terminal record, telemetry close, and event-log close
            # above have drained, so their scrubbed copies could still
            # resolve values while they were being written.
            session = getattr(engine, "_execution_session", None)
            quarantined = isinstance(session, ExecutionResolverSession) and session.quarantined
            if secret_cache is not None and not quarantined:
                secret_cache.clear()
            if secret_redactor is not None and not quarantined:
                secret_redactor.clear()
            if redaction_token is not None:
                redaction.reset_current(redaction_token)
            # Provider shutdown occurs after the listener's inner ``finally``
            # and may itself touch the controlling TTY. Reapply the process
            # baseline at the outermost boundary so normal exit, Ctrl+C, and a
            # later cleanup failure all return a sane terminal to the shell.
            from conductor.interrupt.listener import restore_terminal_baseline

            restore_terminal_baseline(clear=True)


def format_routes(routes: list[dict[str, Any]], *, arrow: str = "\u2192") -> Text:
    """Format routes for display in the dry-run table.

    Args:
        routes: List of route dictionaries with 'to', 'when', and 'is_conditional' keys.
        arrow: Glyph used to denote a route target. Defaults to the Unicode
            arrow for historical one-argument callers; ``display_execution_plan``
            resolves and passes an ASCII-safe substitute when the output
            console's stream cannot encode it (issue #505).

    Returns:
        Formatted representation of routes.
    """
    if not routes:
        return Text.from_markup("[dim]$end[/dim]")

    parts = []
    for route in routes:
        if route.get("is_conditional"):
            condition = route.get("when", "?")
            # Truncate long conditions
            if len(condition) > 40:
                condition = condition[:37] + "..."
            parts.append(styled("{} {} [dim](if {})[/dim]", arrow, route["to"], condition))
        else:
            parts.append(styled("{} {}", arrow, route["to"]))
    # ``parts`` cannot be empty: ``routes`` is non-empty past the guard above
    # and every iteration appends.
    return join("\n", parts)


def display_execution_plan(plan: ExecutionPlan, console: Console | None = None) -> None:
    """Display execution plan with Rich formatting.

    Renders a formatted view of the execution plan including workflow
    metadata, agent sequence with models, and routing information.

    Args:
        plan: The execution plan to display.
        console: Optional Rich console. Creates one if not provided.
    """
    output_console = console if console is not None else make_console()

    # Resolved once against the actual output console rather than probed per
    # row: a legacy stream (e.g. Windows cp1252) cannot encode these glyphs,
    # and rich hands a rendered line straight to the stream's write() with no
    # encoding check of its own, so an unresolved arrow or marker would crash
    # the render mid-table instead of degrading to ASCII (issue #505).
    arrow = select_console_glyph(output_console, "\u2192", "->")
    parallel_marker = select_console_glyph(output_console, "\u26a1", "*")

    # Header panel with workflow metadata
    timeout_display = f"{plan.timeout_seconds}s" if plan.timeout_seconds else "unlimited"
    header_content = styled(
        "[bold]Workflow:[/bold] {}\n[bold]Entry Point:[/bold] "
        "{}\n[bold]Max Iterations:[/bold] {}\n[bold]Timeout:[/bold] {}",
        plan.workflow_name,
        plan.entry_point,
        plan.max_iterations,
        timeout_display,
    )
    output_console.print(
        Panel(header_content, title=Text.from_markup("[cyan]Execution Plan (Dry Run)[/cyan]"))
    )

    # Steps table
    table = Table(title="Agent Sequence", show_lines=True)
    table.add_column("Step", style="cyan", justify="right", width=6)
    table.add_column("Agent", style="green")
    table.add_column("Type", width=12)
    table.add_column("Model", width=20)
    table.add_column("Routes")

    for i, step in enumerate(plan.steps, 1):
        routes_str = format_routes(step.routes, arrow=arrow)
        # Interpolated via ``styled`` rather than an f-string at the two call
        # sites below: an f-string renders a ``Text`` as its plain form, which
        # would silently drop the yellow that makes a loop target stand out
        # from the agent names around it (#406).
        loop_marker = (
            Text.from_markup(" [yellow](loop target)[/yellow]") if step.is_loop_target else ""
        )

        # Handle parallel groups differently
        if step.agent_type == "parallel_group":
            # Show parallel group with failure mode
            failure_mode_display = step.failure_mode or "fail_fast"
            model_info = styled("[dim]{}[/dim]", failure_mode_display)

            table.add_row(
                str(i),
                styled("{}{}", step.agent_name, loop_marker),
                step.agent_type,
                model_info,
                routes_str,
            )

            # Add a detail row showing which agents execute in parallel
            if step.parallel_agents:
                agents_display = join(
                    ", ", (styled("[cyan]{}[/cyan]", agent) for agent in step.parallel_agents)
                )
                table.add_row(
                    "",
                    styled("[dim]  {} {}[/dim]", parallel_marker, agents_display),
                    "",
                    "",
                    "",
                )
        else:
            table.add_row(
                str(i),
                styled("{}{}", step.agent_name, loop_marker),
                step.agent_type,
                step.model or Text.from_markup("[dim]default[/dim]"),
                routes_str,
            )

    output_console.print(table)

    # Print summary
    output_console.print()
    parallel_group_count = sum(1 for s in plan.steps if s.agent_type == "parallel_group")
    total_parallel_agents = sum(
        len(s.parallel_agents or []) for s in plan.steps if s.agent_type == "parallel_group"
    )

    summary_parts = [
        styled("[dim]Total steps:[/dim] {}", len(plan.steps)),
        styled("[dim]Loop targets:[/dim] {}", sum(1 for s in plan.steps if s.is_loop_target)),
    ]

    if parallel_group_count > 0:
        summary_parts.append(styled("[dim]Parallel groups:[/dim] {}", parallel_group_count))
        summary_parts.append(styled("[dim]Parallel agents:[/dim] {}", total_parallel_agents))

    output_console.print(join(" | ", summary_parts))


def build_dry_run_plan(
    workflow_path: Path,
    *,
    environment: str | None = None,
    oci_files: OciWorkflowFiles | None = None,
) -> ExecutionPlan:
    """Build an execution plan for dry-run mode.

    Loads the workflow configuration and builds an execution plan
    without creating a provider or executing any agents.

    Args:
        workflow_path: Path to the workflow YAML file.
        environment: Optional execution environment name or path, resolved
            against the workflow file's directory. When set, the plan's mock
            engine compiles the run manifest at construction — the same
            fail-fast preflight as a real run — but the rendered plan output
            is unchanged.

    Returns:
        ExecutionPlan showing the workflow structure.
    """
    # Load configuration
    config = (
        ConfigLoader(oci_files=oci_files).load(workflow_path)
        if oci_files is not None
        else load_config(workflow_path)
    )

    # Mirror the real run's up-front resolution so a bad ``--environment``
    # fails the dry run before any plan output is produced.
    resolved_environment = None
    # ``is not None``, not truthiness — parity with ``run_workflow_async``:
    # an explicitly empty selection must fail in ``resolve_environment``
    # rather than silently resolve against the built-in environment.
    if environment is not None:
        from conductor.config.environment import resolve_environment

        resolved_environment = resolve_environment(
            environment, workflow_dir=Path.cwd() if oci_files is not None else workflow_path.parent
        )

    # Create engine without provider (we won't execute anything)
    # We need a dummy provider for the constructor, but we won't use it
    # Instead, we'll create a minimal WorkflowEngine-like object
    # Actually, let's refactor to allow None provider for dry-run

    # For now, we'll create a minimal engine setup
    from conductor.engine.context import WorkflowContext
    from conductor.engine.limits import LimitEnforcer
    from conductor.engine.router import Router
    from conductor.executor.template import TemplateRenderer

    # Create a partial engine with just what we need for plan building
    class _DryRunEngine:
        def __init__(self, cfg: Any) -> None:
            self.config = cfg
            self.context = WorkflowContext()
            self.renderer = TemplateRenderer()
            self.router = Router()
            self.limits = LimitEnforcer(
                max_iterations=cfg.workflow.limits.max_iterations,
                timeout_seconds=cfg.workflow.limits.timeout_seconds,
            )

        def _find_agent(self, name: str) -> Any:
            return next((a for a in self.config.agents if a.name == name), None)

    # Use a real WorkflowEngine but with a mock provider
    from conductor.exceptions import ProviderError
    from conductor.providers.base import AgentOutput, AgentProvider, EventCallback

    class _MockProvider(AgentProvider, abstract=True):
        async def execute(
            self,
            agent: AgentDef,
            context: dict[str, Any],
            rendered_prompt: str,
            *,
            tools: list[str] | None = None,
            interrupt_signal: asyncio.Event | None = None,
            event_callback: EventCallback | None = None,
            skill_directories: list[str] | None = None,
            custom_agents: list[dict[str, Any]] | None = None,
            extra_mcp_servers: dict[str, Any] | None = None,
            continuation_state: object | None = None,
            suppress_mcp_servers: bool = False,
            managed_workspace: ManagedWorkspaceContext | None = None,
        ) -> AgentOutput:
            if managed_workspace is not None:
                raise ProviderError(
                    "Dry-run provider does not support managed local workspaces",
                    is_retryable=False,
                )
            del suppress_mcp_servers  # Dry run: nothing executes, no MCP surface.
            return AgentOutput(content={}, raw_response="")

        async def validate_connection(self) -> bool:
            return True

        async def close(self) -> None:
            pass

    engine = WorkflowEngine(
        config,
        provider=_MockProvider(),
        workflow_path=workflow_path,
        execution_environment=resolved_environment,
        oci_files=oci_files,
    )
    return engine.build_execution_plan()


def _print_resume_instructions(engine: WorkflowEngine) -> None:
    """Print checkpoint path and resume instructions to stderr.

    Called after ``engine.run()`` raises. Only prints if the engine
    successfully saved a checkpoint (``_last_checkpoint_path`` is set).

    Args:
        engine: The workflow engine that failed.
    """
    checkpoint_path = engine._last_checkpoint_path
    if checkpoint_path is None:
        return

    _verbose_console.print()
    _verbose_console.print(
        styled("[bold yellow]Workflow state saved to:[/bold yellow] {}", checkpoint_path)
    )
    identity = engine.oci_identity
    windows_oci = identity is not None and sys.platform == "win32"
    if windows_oci:
        # Escape interpolation and both straight and typographic double quotes.
        literal_path = re.sub(r'[`$"“”„‟]', r"`\g<0>", str(checkpoint_path))
        quoted_path = f'"{literal_path}"'
    elif identity is not None:
        quoted_path = shlex.quote(str(checkpoint_path))
    else:
        quoted_path = str(checkpoint_path)
    _verbose_console.print(
        styled(
            "[bold yellow]Resume with{}:[/bold yellow] conductor resume --from {}",
            " (PowerShell)" if windows_oci else "",
            quoted_path,
        ),
        soft_wrap=identity is not None,
    )
    if engine.workflow_path is not None and identity is None:
        _verbose_console.print(
            styled(
                "[dim]Or resume latest checkpoint:[/dim] conductor resume {}", engine.workflow_path
            )
        )
    _verbose_console.print(
        Text.from_markup(
            '[dim]Add guidance for the resumed run with:[/dim] --guidance "correction text"'
        )
    )
    _verbose_console.print()


def _restore_oci_environment(
    checkpoint: CheckpointData, selection: str | None
) -> ResolvedEnvironment:
    """Resolve the operator's compatible environment and restore its original provenance."""
    from conductor.config.environment import builtin_local_environment, resolve_environment
    from conductor.exceptions import CheckpointError

    contract = checkpoint.resume_contract
    assert contract is not None  # Required when loading an OCI checkpoint.
    selector = selection if selection is not None else contract["environment_path"]
    environment = (
        builtin_local_environment()
        if selector is None
        else resolve_environment(selector, workflow_dir=Path.cwd())
    )
    if (environment.name, environment.digest) != (
        contract["environment_name"],
        contract["environment_digest"],
    ):
        raise CheckpointError("OCI checkpoint environment name or digest does not match.")
    return replace(environment, source=contract["environment_source"])


async def resume_workflow_async(
    workflow_path: Path | None = None,
    checkpoint_path: Path | None = None,
    provider_override: str | None = None,
    skip_gates: bool = False,
    log_file: Path | None = None,
    no_interactive: bool = False,
    *,
    web: bool = False,
    web_port: int = 0,
    web_bg: bool = False,
    metadata: dict[str, str] | None = None,
    guidance: list[str] | None = None,
    environment: str | None = None,
    workflow_selector: str | None = None,
    expected_oci_identity: OciWorkflowIdentity | None = None,
    gates: str | None = None,
    exit_on_completion: bool = False,
) -> dict[str, Any]:
    """Resume a workflow from a checkpoint.

    Loads a checkpoint file, reconstructs workflow state, and resumes
    execution from the failed agent.

    Args:
        workflow_path: Path to the workflow YAML file. Used to find
            the latest checkpoint if ``checkpoint_path`` is not provided.
        checkpoint_path: Explicit path to a checkpoint file. Takes
            precedence over ``workflow_path``.
        provider_override: Optional provider name to override workflow config
            for the resumed run.
        skip_gates: If True, auto-selects first option at human gates.
        log_file: Optional path to write full debug output to a file.
        no_interactive: If True, disables the keyboard interrupt listener.
        web: If True, start a real-time web dashboard for the resumed run.
            The dashboard is seeded with the original timeline by replaying
            the JSONL event log captured during the previous run (or by
            synthesising minimal events from the restored ``WorkflowContext``
            when the log file is unavailable), so previously completed
            agents remain visible alongside live events from the resumed
            run.
        web_port: Port for the web dashboard (0 = auto-select).
        web_bg: If True, auto-shutdown dashboard after workflow + client
            disconnect.
        metadata: Optional CLI metadata to merge on top of YAML-declared
            metadata for the resumed run.
        guidance: Optional mid-run guidance text(s) applied to the restored
            context before the resumed agent runs (issue #400). Applied via
            ``engine.add_user_guidance(text, source="cli")`` for each entry,
            in order, before the dashboard's ``workflow_started`` is
            prepended so the seeded history reflects the applied guidance.
        environment: Optional execution environment name or path to an
            environment document (run/resume parity), resolved against the
            resumed workflow file's directory. A resumed run re-resolves the
            environment from scratch — nothing is compared against the
            original run's manifest.
        gates: Explicit gate policy (run/resume parity).
        exit_on_completion: Skip the post-execution dashboard wait (run/resume
            parity).

    Returns:
        The workflow output as a dictionary.

    Raises:
        CheckpointError: If the checkpoint cannot be loaded or is invalid.
        ConductorError: If workflow execution fails.
    """
    from conductor.engine.checkpoint import CheckpointManager
    from conductor.engine.context import WorkflowContext
    from conductor.engine.limits import LimitEnforcer
    from conductor.events import WorkflowEventEmitter
    from conductor.exceptions import CheckpointError

    # First, before any setup can spawn a process that would inherit them.
    handoff = _consume_launcher_handoff()
    bg_mode = handoff.bg_mode(web_bg)
    dashboard_failure_is_fatal = _is_scoped_bg_child(web_bg, web_port, handoff)

    start_time = time.time()
    # Captured once, up front, so the terminal run record (MCP server plan
    # E2) reports the same start time regardless of which exit path below
    # actually writes it. Note this is the *resume* start time, not the
    # original run's -- the checkpoint's own timestamps are preserved
    # separately in the checkpoint file itself.
    started_at_iso = datetime.now(UTC).isoformat()

    # Initialize file logging if requested
    if log_file is not None:
        try:
            init_file_logging(log_file)
        except OSError as e:
            _verbose_console.print(
                styled(
                    "[bold yellow]Warning:[/bold yellow] Cannot open log file {}: {}", log_file, e
                )
            )

    # Always create event emitter and JSONL log subscriber (parity with run)
    emitter = WorkflowEventEmitter()
    event_log_subscriber: Any = None
    telemetry_subscriber: Any = None
    dashboard: Any = None

    # Terminal-outcome locals (MCP server plan E2), mirroring
    # `run_workflow_async`: populated on every exit path below so the
    # `finally` block can write a terminal run record describing whichever
    # outcome actually occurred, even when it happens before
    # `resolved_workflow_path`/the engine are ever established.
    terminal_status = "failed"
    terminal_output: dict[str, Any] = {}
    terminal_error_type: str | None = None
    terminal_error_message: str | None = None
    engine: WorkflowEngine | None = None
    config: Any = None
    resolved_workflow_path: Path | None = None
    # CLI-owned secret machinery, mirroring ``run_workflow_async``: cleared
    # with the contextvar restored in the outermost finally, after the
    # resumed run's final sinks have drained.
    secret_cache: SecretValueCache | None = None
    secret_redactor: RunRedactor | None = None
    redaction_token: Token[RunRedactor | None] | None = None

    try:
        # Resolve checkpoint file
        if checkpoint_path is not None:
            verbose_log(f"Loading checkpoint: {checkpoint_path}")
            cp = CheckpointManager.load_checkpoint(checkpoint_path)
        elif workflow_selector is not None and workflow_selector.startswith("oci://"):
            matches = CheckpointManager.list_checkpoint_metadata(oci_ref=workflow_selector)
            if not matches:
                raise CheckpointError("No OCI checkpoints match the requested workflow selector.")
            cp = CheckpointManager.load_checkpoint(matches[0].file_path)
        elif workflow_path is not None:
            verbose_log(f"Finding latest checkpoint for: {workflow_path}")
            latest = CheckpointManager.find_latest_checkpoint(workflow_path)
            if latest is None:
                raise CheckpointError(
                    f"No checkpoints found for workflow: {workflow_path.name}",
                    suggestion=f"Run the workflow first: conductor run {workflow_path}",
                )
            verbose_log(f"Found checkpoint: {latest}")
            cp = CheckpointManager.load_checkpoint(latest)
        else:
            raise CheckpointError(
                "Either workflow path or --from checkpoint path is required",
                suggestion="Use: conductor resume workflow.yaml "
                "or conductor resume --from <checkpoint.json>",
            )

        if expected_oci_identity is not None and cp.workflow_source != expected_oci_identity:
            raise CheckpointError("OCI background identity does not match the checkpoint.")
        if (
            cp.workflow_source is not None
            and expected_oci_identity is None
            and web
            and _is_scoped_bg_child(False, web_port, handoff)
        ):
            raise CheckpointError("Missing OCI background workflow identity.")

        oci_files = None
        if cp.workflow_source is not None:
            from conductor.bundle.oci_source import OciWorkflowFiles, restore_oci_source

            identity = cp.workflow_source
            if workflow_path is not None or (
                workflow_selector is not None
                and workflow_selector not in (identity.authored_ref, identity.pinned_ref)
            ):
                raise CheckpointError("Workflow selector does not match the OCI checkpoint.")
            oci_files = OciWorkflowFiles(restore_oci_source(identity))
            resolved_workflow_path = oci_files.entrypoint
            _, entry = oci_files.declared.file(identity.entrypoint)
            if entry.digest != cp.workflow_hash:
                raise CheckpointError("OCI checkpoint workflow hash does not match the entrypoint.")
        else:
            if workflow_selector is not None and workflow_selector.startswith("oci://"):
                raise CheckpointError("Workflow selector does not match the legacy checkpoint.")
            if cp.required_default_provider is not None:
                if provider_override not in (None, cp.required_default_provider):
                    raise CheckpointError(
                        "This checkpoint requires 'apple' as the default provider.",
                        suggestion="Omit --provider or start a new run to switch providers.",
                    )
                provider_override = cp.required_default_provider
            if workflow_path is None and workflow_selector is not None:
                from conductor.registry.cache import resolve_and_fetch
                from conductor.registry.resolver import resolve_ref

                ref = resolve_ref(workflow_selector)
                workflow_path = (
                    ref.path.resolve() if ref.path is not None else resolve_and_fetch(ref)
                )
            resolved_workflow_path = workflow_path or Path(cp.workflow_path)
            # Restore a registry-cached workflow (and its declared
            # requirements) at the SHA recorded in its cache metadata before
            # the existence check, hash comparison, and config load.
            from conductor.registry.cache import ensure_cached_workflow

            resolved_workflow_path = await asyncio.to_thread(
                ensure_cached_workflow, resolved_workflow_path
            )
        if not resolved_workflow_path.exists():
            raise CheckpointError(
                f"Workflow file not found: {resolved_workflow_path}",
                suggestion="Ensure the workflow file exists at the original path",
                checkpoint_path=str(cp.file_path),
            )

        # Compare workflow hashes — warn if different
        if (
            oci_files is None
            and CheckpointManager.compute_workflow_hash(resolved_workflow_path) != cp.workflow_hash
        ):
            _verbose_console.print(
                Text.from_markup(
                    "[bold yellow]⚠ Warning:[/bold yellow] "
                    "Workflow file has changed since checkpoint was created. "
                    "Resume may produce unexpected results."
                )
            )

        # Log checkpoint details
        verbose_log(f"Resuming from agent: {cp.current_agent}")
        verbose_log(
            f"Checkpoint created: {cp.created_at} (failed at: {cp.failure.get('agent', 'unknown')})"
        )

        # Load workflow config first — needed both to construct the dashboard
        # (workflow_root) and to seed the synthetic replay fallback.
        config = (
            ConfigLoader(oci_files=oci_files).load(resolved_workflow_path)
            if oci_files is not None
            else load_config(resolved_workflow_path)
        )
        if oci_files is None:
            await asyncio.to_thread(_prepare_subworkflow_sources, config, resolved_workflow_path)

        # Merge CLI metadata on top of YAML-declared metadata (parity with run)
        if metadata:
            config.workflow.metadata.update(metadata)
        config.workflow.metadata.update(_resume_service_metadata(cp))

        # Apply provider override if specified (parity with run).
        # See ``run_workflow_async`` for why we re-validate via assignment.
        if oci_files is not None:
            assert cp.resume_contract is not None
            recorded_override = cp.resume_contract["provider_override"]
            if provider_override is not None and (provider_override or None) != recorded_override:
                raise CheckpointError("Provider override does not match the OCI checkpoint.")
            provider_override = recorded_override
        _apply_provider_override(config, provider_override)

        # Resolve the execution environment up front (parity with run): the
        # engine compiles the run manifest at construction, so an
        # unresolvable name or a profile reference that misses every document
        # must fail before the resumed engine is ever built.
        resolved_environment = None
        # ``is not None``, not truthiness — parity with ``run_workflow_async``:
        # an explicitly empty selection must fail in ``resolve_environment``
        # rather than silently resolve against the built-in environment.
        if oci_files is not None:
            resolved_environment = _restore_oci_environment(cp, environment)
        elif environment is not None:
            from conductor.config.environment import resolve_environment

            resolved_environment = resolve_environment(
                environment, workflow_dir=resolved_workflow_path.parent
            )

        # Secret prepare (parity with run) — STRICTLY BEFORE ``--guidance``
        # application, the dashboard seeding (replay or synthetic), and the
        # resume-generation ``workflow_started`` written directly to the
        # JSONL log: every one of those is a sink a declared value could
        # otherwise reach before the redactor exists.
        secret_cache, secret_redactor, secret_uses = _prepare_run_secrets(
            config, resolved_environment, emitter
        )
        redaction_token = redaction.set_current(secret_redactor)

        # Verify the current_agent exists in the workflow
        agent_names = {a.name for a in config.agents}
        parallel_names = {g.name for g in config.parallel} if config.parallel else set()
        for_each_names = {g.name for g in config.for_each} if config.for_each else set()
        all_names = agent_names | parallel_names | for_each_names
        if cp.current_agent not in all_names:
            raise CheckpointError(
                f"Agent '{cp.current_agent}' from checkpoint not found in workflow",
                suggestion=(
                    "The workflow may have been modified. "
                    "Check that the agent still exists, or re-run the workflow."
                ),
                checkpoint_path=str(cp.file_path),
            )

        # Reconstruct state from checkpoint
        try:
            restored_context = WorkflowContext.from_dict(cp.context)
            restored_limits = LimitEnforcer.from_dict(
                cp.limits,
                timeout_seconds=config.workflow.limits.timeout_seconds,
                budget_usd=config.workflow.limits.budget_usd,
                budget_mode=config.workflow.limits.budget_mode,
            )
        except ValueError as exc:
            raise CheckpointError(
                f"Checkpoint state is malformed: {exc}",
                checkpoint_path=str(cp.file_path),
            ) from exc
        if cp.generation > 1:
            verbose_log(f"Resuming generation {cp.generation} ({cp.trigger} checkpoint)")

        # Construct the web dashboard early (subscribes to the emitter on
        # construction) but defer ``dashboard.start()`` until after we have
        # seeded ``_event_history`` with the current-config
        # ``workflow_started`` event plus the original run's replay. That
        # way the very first ``GET /api/state`` and the first WebSocket
        # client both see a fully populated, topology-correct history —
        # no race window where a client connects mid-replay.
        if web:
            from conductor.web.server import WebDashboard

            dashboard = WebDashboard(
                emitter,
                host="127.0.0.1",
                port=web_port,
                bg=bg_mode,
                workflow_root=resolved_workflow_path.resolve().parent,
            )
            # Replay seeding (JSONL replay + synthetic fallback) appends
            # straight to dashboard history, bypassing the emitter's scrub —
            # hand the dashboard the run redactor so each replayed payload is
            # scrubbed before the history-append (identity passthrough when
            # inactive, so a secret-less resume stays byte-identical).
            dashboard.set_redactor(secret_redactor)

        # Build MCP servers config (same as run_workflow_async)
        mcp_servers = await _build_mcp_servers(config, secrets=secret_uses)

        # Same acquisition step as run: the checkpoint records no plugin
        # state, so a resumed run resolves its sources exactly as a fresh
        # one does. A floating ref may therefore have moved since the
        # original run — pin a SHA if that matters.
        plugin_marketplaces = (
            await _prefetch_plugin_sources(config, resolved_workflow_path)
            if oci_files is None
            else {}
        )

        # Create engine and restore state
        async with ProviderRegistry(config, mcp_servers=mcp_servers) as registry:
            verbose_log("Starting resumed workflow execution...")

            # Only explicit ``session_key`` continuity is restored from the
            # legacy session map. Automatic sessions are restored per
            # invocation by ``engine.resume(checkpoint=...)``.
            explicit_sessions = _explicit_resume_sessions(cp)
            if explicit_sessions:
                registry.set_resume_session_ids(explicit_sessions)

            # Set up interrupt listener if interactive mode is enabled
            # Disabled in --web mode since the CLI isn't used for interaction
            interrupt_event: asyncio.Event | None = None
            listener = None
            if not no_interactive and not web and sys.stdin.isatty():
                from conductor.interrupt.listener import KeyboardListener

                interrupt_event = asyncio.Event()
                listener = KeyboardListener(interrupt_event=interrupt_event)
            elif web:
                # In --web mode: no keyboard listener, but still need interrupt_event
                # so POST /api/stop can interrupt the running agent mid-execution
                interrupt_event = asyncio.Event()

            from conductor.engine.workflow import RunContext

            # Resume-mode log path: append to the original log when available
            # so a multi-resume session produces one continuous file and
            # ``run_id`` stays stable across resume generations.
            existing_log_path: Path | None = None
            if cp.event_log_path:
                candidate = Path(cp.event_log_path)
                if candidate.exists() and candidate.is_file():
                    existing_log_path = candidate

            # Build the JSONL subscriber BEFORE the engine so RunContext
            # carries the resolved ``run_id`` and ``log_file`` (used by
            # the engine to populate the ``workflow_started`` event payload).
            # Reuse the checkpoint run id when replacing a missing log too;
            # the launcher handoff is only a fallback for older checkpoints.
            from conductor.engine.event_log import EventLogSubscriber

            event_log_subscriber = EventLogSubscriber(
                config.workflow.name,
                existing_path=existing_log_path,
                existing_run_id=cp.run_id or None,
                fallback_run_id=(cp.run_id if is_valid_run_id(cp.run_id) else handoff.run_id),
            )
            emitter.subscribe(event_log_subscriber.on_event)

            from conductor.telemetry.setup import init_tracer_provider
            from conductor.telemetry.subscriber import TelemetrySubscriber

            telemetry_subscriber = TelemetrySubscriber(
                init_tracer_provider(
                    run_id=event_log_subscriber.run_id,
                ),
                resumed=True,
            )
            emitter.subscribe(telemetry_subscriber.on_event)

            # Write the Fleet Manager run record immediately, before any
            # further setup (dashboard seeding, engine construction) that
            # could take an arbitrary amount of time. `existing_log_path`
            # was just reopened in append mode above, so it must be marked
            # live as soon as possible -- otherwise a concurrent process's
            # retention sweep (E5) could see it as an unreferenced,
            # possibly-old event log and delete it out from under this
            # resume. The final call below (after the dashboard's actual
            # port is known) replaces this record rather than duplicating it.
            _write_run_record_for_current_process(
                event_log_subscriber=event_log_subscriber,
                dashboard=dashboard,
                workflow_path=resolved_workflow_path,
                web=web,
                bg_mode=bg_mode,
            )

            # Subscribe console output to the event emitter (parity with run)
            console_subscriber = ConsoleEventSubscriber()
            emitter.subscribe(console_subscriber.on_event)

            engine = WorkflowEngine(
                config,
                registry=registry,
                skip_gates=skip_gates,
                gates=gates,
                workflow_path=resolved_workflow_path,
                interrupt_event=interrupt_event,
                event_emitter=emitter,
                keyboard_listener=listener,
                web_dashboard=dashboard,
                instructions_preamble=cp.instructions_preamble,
                plugin_marketplaces=plugin_marketplaces,
                execution_environment=resolved_environment,
                oci_files=oci_files,
                oci_provider_override=provider_override if oci_files is not None else None,
                secret_cache=secret_cache,
                redactor=secret_redactor,
                run_context=RunContext(
                    run_id=event_log_subscriber.run_id,
                    log_file=str(event_log_subscriber.path),
                    dashboard_port=(dashboard.port if dashboard is not None else None),
                    bg_mode=bg_mode,
                    bg_stderr_log=handoff.bg_stderr_log,
                    bg_stdout_log=handoff.bg_stdout_log,
                ),
            )
            engine.set_context(restored_context)
            engine.set_limits(restored_limits)
            # Restore cumulative accounting (continuation-enabled checkpoints)
            # before the dashboard is seeded or anything executes, so lifetime
            # cost and budget safeguards never reset on resume.
            engine.restore_accounting(cp.accounting)

            # Seed the dashboard with the original timeline so previously
            # completed agents remain visible. Order matters:
            #   1. Prepend a fresh ``workflow_started`` built from the
            #      current config so historical events apply to the
            #      correct topology.
            #   2. Replay the original JSONL log (root-level lifecycle
            #      events are filtered to keep frontend ``wfDepth`` balanced).
            #   3. If no JSONL is available, fall back to synthesised
            #      events from the restored context.
            #   4. Suppress the engine's own ``workflow_started`` emit on
            #      resume — without this the dashboard would see two root
            #      starts and treat the live run as a child workflow.
            if dashboard is not None:
                if oci_files is not None and oci_files.source.composition is not None:
                    engine.check_oci_composition()
                workflow_started_data = await engine.build_workflow_started_data()
                # The three sinks below — dashboard history prepend, the
                # direct JSONL write, and the direct telemetry write — all
                # bypass the emitter, so the emitter's scrub never reaches
                # them, and the payload rendered from the restored context
                # can carry a declared secret value. Scrub one copy up
                # front: the redactor never mutates the dict the engine
                # built (Oracle R1-B7).
                if secret_redactor is not None and secret_redactor.active:
                    workflow_started_data = secret_redactor.scrub_event_data(workflow_started_data)
                dashboard.prepend_workflow_started(workflow_started_data)
                # Persist a resume-generation marker directly to the JSONL
                # log. The engine's own `workflow_started` emit is
                # suppressed below (so the live dashboard doesn't see a
                # duplicate root start) -- but that means a web-backed
                # resume's *persisted* log would otherwise never record
                # that a new execution attempt began here, leaving
                # History's stale-terminal-state reset (E14 review round 1)
                # unable to see it for a dashboard-backed resume (E14
                # review round 2). Written directly to the subscriber,
                # bypassing the emitter, so the dashboard is not handed a
                # second copy of the same event.
                from conductor.events import WorkflowEvent

                event_log_subscriber.on_event(
                    WorkflowEvent(
                        type="workflow_started", timestamp=time.time(), data=workflow_started_data
                    )
                )
                telemetry_subscriber.on_event(
                    WorkflowEvent(
                        type="workflow_started", timestamp=time.time(), data=workflow_started_data
                    )
                )
                replayed = 0
                try:
                    cp_ts: float | None = datetime.fromisoformat(cp.created_at).timestamp()
                except (TypeError, ValueError):
                    cp_ts = None
                # A log with timed gates is bounded to the selected checkpoint so
                # later presentations, deadlines and timeouts the checkpoint does
                # not contain are not shown as history; the engine publishes
                # the restored live prompt itself, with a fresh token.
                bound_gate_replay = cp.active_gate is not None or _has_gate_timeouts(config)
                if existing_log_path is not None:
                    if config.uses_continuation:
                        # Seed only the checkpoint's generation, up to its own
                        # recovery boundary: an explicit older ``--from`` must not
                        # show later events, and earlier generations' completion
                        # events must not be summed on top of the lifetime
                        # baseline carried by that generation's run_continued.
                        replayed = dashboard.replay_events_from_jsonl(
                            existing_log_path,
                            generation=cp.generation,
                            until_timestamp=cp_ts,
                            checkpoint_path=cp.file_path,
                        )
                    elif bound_gate_replay:
                        replayed = dashboard.replay_events_from_jsonl(
                            existing_log_path, until_timestamp=cp_ts
                        )
                    else:
                        replayed = dashboard.replay_events_from_jsonl(existing_log_path)
                if replayed == 0:
                    replayed = dashboard.replay_synthetic_from_context(
                        restored_context, config, checkpoint_timestamp=cp_ts
                    )
                verbose_log(f"Seeded dashboard with {replayed} prior event(s)")
                engine.suppress_workflow_started_emit()

                if cp.accounting is not None:
                    dashboard.seed_accounting(
                        engine._lifetime_usage_fields(engine.usage_tracker.get_summary()),
                        generation=cp.generation,
                    )

            # Resume guidance belongs after historical markers, which clear guidance.
            for guidance_text in guidance or []:
                engine.add_user_guidance(guidance_text, source="cli")

            if dashboard is not None:
                try:
                    await dashboard.start()
                    from conductor.cli.app import is_verbose

                    if is_verbose():
                        _verbose_console.print(
                            styled("[bold cyan]Dashboard:[/bold cyan] {}", dashboard.url)
                        )
                except Exception as e:
                    # Drop the dashboard everywhere it's been wired up
                    # *before* deciding whether to raise or warn — the
                    # engine + DialogHandler captured it at construction
                    # time and would otherwise block waiting on a never-
                    # running WebSocket for human gates / dialogs. This
                    # also ensures the unconditional
                    # ``finally: dashboard.stop()`` further down can't await
                    # a serve task that never came up, which would re-raise
                    # the same underlying failure (or a bare ``SystemExit``
                    # from uvicorn's bind-failure path) and silently replace
                    # the informative RuntimeError below with that instead.
                    engine.clear_web_dashboard()
                    dashboard = None
                    if dashboard_failure_is_fatal:
                        # Same reasoning as run_workflow_async: silently
                        # continuing without a dashboard in a ``--web-bg``
                        # child leaves the port never reachable, which the
                        # launcher's probe reads as either a false success
                        # or a reason to kill an otherwise-healthy resumed
                        # workflow (issue #410). Propagate so the child
                        # exits non-zero with the real cause.
                        raise RuntimeError(f"Dashboard failed to start: {e}") from e
                    _verbose_console.print(
                        styled(
                            "[bold yellow]Warning:[/bold yellow] Dashboard failed to "
                            "start: {}. Continuing without dashboard.",
                            e,
                        )
                    )

            # Re-write the Fleet Manager run record (E2) now that the
            # dashboard's actual resolved port (dashboard.start() — or its
            # failure — has just been handled above) is known. An earlier
            # call right after opening the event log subscriber already
            # marked this run live (see the retention-race comment there);
            # this one replaces that record with the final port value,
            # rather than creating a second one for the same run.
            _write_run_record_for_current_process(
                event_log_subscriber=event_log_subscriber,
                dashboard=dashboard,
                workflow_path=resolved_workflow_path,
                web=web,
                bg_mode=bg_mode,
            )

            # Opportunistic event-log retention sweep (E5 — D3), mirroring
            # run_workflow_async. Best-effort and settings-driven (enabled
            # by default, keep_last = 200): never raises, and cannot
            # meaningfully delay a resumed run.
            from conductor.fleet.retention import maybe_prune_event_logs

            maybe_prune_event_logs()

            # Share interrupt_event with dashboard so POST /api/stop can abort agents
            if dashboard is not None and interrupt_event is not None:
                dashboard.set_interrupt_event(interrupt_event)

            # Share the guidance sink with the dashboard so POST /api/guidance
            # can push mid-run text into the engine (issue #400). Unlike
            # set_interrupt_event this doesn't need interrupt_event -- a plain
            # --web run with no keyboard listener still accepts guidance.
            if dashboard is not None:
                dashboard.set_guidance_sink(engine.submit_guidance)

            terminate_exc: WorkflowTerminated | None = None
            try:
                if listener is not None:
                    await listener.start()
                    _verbose_console.print(
                        Text.from_markup("[dim]Press Esc to interrupt and provide guidance[/dim]")
                    )

                result = await _resume_with_stop_signal(
                    engine, cp.current_agent, dashboard, checkpoint=cp
                )
            except WorkflowTerminated as exc:
                # Mirror of the matching arm in `run_workflow_async`: defer
                # the raise so the dashboard stays alive for
                # explicit-terminate failures the same as it does for
                # successful runs. Resume hints stay suppressed because
                # explicit terminations are not resumable (see issue #219).
                terminate_exc = exc
                result = exc.output
            except BaseException:
                _print_resume_instructions(engine)
                raise
            finally:
                if listener is not None:
                    await listener.stop()

            # Capture the terminal outcome for the Fleet Manager terminal
            # run record (MCP server plan E2) -- mirrors the equivalent
            # block in `run_workflow_async`.
            terminal_output = result
            if terminate_exc is None:
                terminal_status = "success"
            else:
                terminal_status = "failed"
                terminal_error_type = "WorkflowTerminated"
                terminal_error_message = terminate_exc.reason

            # Log completion
            verbose_log_timing("Total resumed execution", time.time() - start_time)
            if terminate_exc is None:
                verbose_log("Workflow resumed successfully", style="green")
            else:
                verbose_log(
                    f"Resumed workflow terminated explicitly at '{terminate_exc.terminated_by}'",
                    style="yellow",
                )

            # Display usage summary if cost tracking is enabled
            if config.workflow.cost.show_summary:
                summary = engine.get_execution_summary()
                if "usage" in summary:
                    display_usage_summary(summary["usage"])

            # Cleanup checkpoint after the resumed run finishes. Both clean
            # completion and explicit termination are terminal outcomes — the
            # checkpoint we resumed from is no longer needed in either case.
            CheckpointManager.cleanup(cp.file_path)
            verbose_log(f"Checkpoint cleaned up: {cp.file_path}", style="dim")

            # Post-execution dashboard lifecycle (parity with run) — kept
            # alive for both clean exits and explicit-terminate failures.
            if dashboard is not None and not exit_on_completion:
                if bg_mode:
                    await dashboard.wait_for_clients_disconnect()
                else:
                    from conductor.cli.app import is_verbose

                    if is_verbose():
                        banner = (
                            Text.from_markup("[bold yellow]Workflow terminated.[/bold yellow]")
                            if terminate_exc is not None
                            else Text.from_markup("[bold green]Workflow complete.[/bold green]")
                        )
                        _verbose_console.print(
                            styled(
                                "\n{} Dashboard still running at {} — press "
                                "[bold]Ctrl+C[/bold] to exit.",
                                banner,
                                dashboard.url,
                            )
                        )
                    with contextlib.suppress(asyncio.CancelledError):
                        await asyncio.Event().wait()

            if terminate_exc is not None:
                # Mirror of the matching arm in `run_workflow_async`: the
                # re-raise carries scrubbed rendered fields for the CLI's
                # terminate printer.
                raise _scrub_workflow_terminated(terminate_exc, secret_redactor)
            if secret_redactor is not None and secret_redactor.active:
                # Final stdout sink — parity with run_workflow_async.
                return secret_redactor.scrub_event_data(result)
            return result
    except BaseException as exc:
        if not isinstance(exc, WorkflowTerminated):
            # Mirror of the matching arm in `run_workflow_async`: capture
            # any failure that didn't already flow through the
            # `WorkflowTerminated` branch above -- a setup error before the
            # engine ever ran (checkpoint resolution, config load, ...) or
            # one that escaped the inner try/except (MCP server plan E2).
            escaping = exc
            if secret_redactor is not None and secret_redactor.active:
                escaping = _scrub_exception_fields(exc, secret_redactor)
            terminal_status = "failed"
            terminal_error_type = type(escaping).__name__
            terminal_error_message = str(escaping)
            if escaping is not exc:
                raise escaping from None
        raise
    finally:
        session = getattr(engine, "_execution_session", None)
        if isinstance(session, ExecutionResolverSession):
            session.retain_registry_cleanup()
        try:
            # Scrubbed terminal-record copies — mirrors run_workflow_async:
            # the redactor still holds the registered values here (cleanup
            # runs only in the inner finally below), and the copies leave the
            # captured terminal locals untouched.
            record_output = terminal_output
            record_error_type = terminal_error_type
            record_error_message = terminal_error_message
            if secret_redactor is not None and secret_redactor.active:
                record_output = secret_redactor.scrub_event_data(terminal_output)
                record_error_type = (
                    None
                    if terminal_error_type is None
                    else secret_redactor.scrub(terminal_error_type)
                )
                record_error_message = (
                    None
                    if terminal_error_message is None
                    else secret_redactor.scrub(terminal_error_message)
                )

            # Write the terminal run record (MCP server plan E2) before
            # removing the live one below -- mirrors run_workflow_async. A
            # resumed run reuses its predecessor's run_id, so this call
            # replaces the earlier terminal record rather than duplicating it.
            # Never raises -- see the helper's own docstring.
            _write_terminal_record_for_current_process(
                event_log_subscriber=event_log_subscriber,
                workflow_path=resolved_workflow_path,
                started_at=started_at_iso,
                status=terminal_status,
                output=record_output,
                error_type=record_error_type,
                error_message=record_error_message,
                engine=engine,
                bg_stderr_log=handoff.bg_stderr_log,
                bg_stdout_log=handoff.bg_stdout_log,
                service_metadata=(
                    _service_metadata_snapshot(config, secret_redactor)
                    if config is not None
                    else None
                ),
            )

            # Clean up the Fleet Manager run record on every exit path (E2 —
            # mirrors run_workflow_async so a resumed run's record is removed
            # the same way a fresh run's is). Guarded (never raises) so a
            # failure here cannot prevent the dashboard/event-log/file-logging
            # cleanup below from running.
            _remove_run_record_for_current_process_safe()

            if dashboard is not None:
                try:
                    session = getattr(engine, "_execution_session", None)
                    if isinstance(session, ExecutionResolverSession):
                        await session.close_cli_resource(dashboard.stop())
                    else:
                        await dashboard.stop()
                except Exception:  # noqa: BLE001 -- teardown must preserve the workflow outcome.
                    logger.warning("Failed to stop dashboard during resume cleanup", exc_info=True)

            if telemetry_subscriber is not None:
                # Spans still open here never saw a terminal workflow event
                # (interrupt/cancellation escaping the engine) — mark them
                # failed rather than let them read as clean completions.
                # ``telemetry_closed`` is written outside the emitter, so the
                # scrubbed copies above are the arguments it receives.
                telemetry_subscriber.close(
                    failed=terminal_status != "success",
                    error_type=record_error_type,
                    error_message=record_error_message,
                )

            # Close JSONL event log and report path
            if event_log_subscriber is not None:
                try:
                    event_log_subscriber.close()
                    _verbose_console.print(
                        styled("[dim]Event log written to: {}[/dim]", event_log_subscriber.path)
                    )
                except Exception:  # noqa: BLE001 -- teardown must preserve the workflow outcome.
                    logger.warning("Failed to close resumed workflow event log", exc_info=True)

            # Report log file path to stderr and close file logging
            if log_file is not None and _file_console is not None:
                _verbose_console.print(styled("[dim]Log written to: {}[/dim]", log_file))
            try:
                close_file_logging()
            except Exception:  # noqa: BLE001 -- teardown must preserve the workflow outcome.
                logger.warning("Failed to close resumed workflow file logging", exc_info=True)
        finally:
            # CLI-owned secret cleanup — same discipline as
            # ``run_workflow_async``: only after the terminal record,
            # telemetry close, and event-log close above have drained.
            session = getattr(engine, "_execution_session", None)
            quarantined = isinstance(session, ExecutionResolverSession) and session.quarantined
            if secret_cache is not None and not quarantined:
                secret_cache.clear()
            if secret_redactor is not None and not quarantined:
                secret_redactor.clear()
            if redaction_token is not None:
                redaction.reset_current(redaction_token)
            # Keep resume teardown parity with ``run_workflow_async``.
            from conductor.interrupt.listener import restore_terminal_baseline

            restore_terminal_baseline(clear=True)


def _prepare_subworkflow_sources(config: WorkflowConfig, workflow_path: Path) -> None:
    """Acquire static child workflows and their requirements before offline engine preflight."""
    from conductor.bundle.collector import MAX_SUBWORKFLOW_DEPTH, _Collector
    from conductor.bundle.errors import BundleCycleError, BundleError

    if not any(_Collector._workflow_steps(config)):
        return

    resolver = _Collector(workflow_path, None, True, lambda message: logger.warning("%s", message))

    def walk(
        config: WorkflowConfig,
        path: Path,
        depth: int,
        chain: tuple[tuple[int, int], ...],
        names: tuple[str, ...],
    ) -> None:
        for step in resolver._workflow_steps(config):
            if depth >= MAX_SUBWORKFLOW_DEPTH:
                raise BundleError(
                    f"Sub-workflow depth cap ({MAX_SUBWORKFLOW_DEPTH}) exceeded at "
                    f"{step.workflow!r}. Reduce workflow nesting."
                )
            child, _resolved = resolver._resolve_subworkflow(step.workflow, path.parent)
            info = child.stat()
            identity = (info.st_dev, info.st_ino)
            if identity in chain:
                cycle = " -> ".join((*names, child.name))
                raise BundleCycleError(f"Circular sub-workflow reference detected: {cycle}")
            walk(
                load_config(child),
                child,
                depth + 1,
                (*chain, identity),
                (*names, child.name),
            )

    path = workflow_path.resolve()
    info = path.stat()
    walk(config, path, 0, ((info.st_dev, info.st_ino),), (path.name,))


async def _prefetch_plugin_sources(config: Any, workflow_path: Path) -> dict[str, Any]:
    """Acquire ``runtime.plugin_sources`` before the engine starts.

    Up front rather than lazily, for three reasons: a cold cache means a
    ``git clone``, which would otherwise stall the first agent that
    happens to reference the plugin; a failure is a configuration problem
    and should be reported as one rather than as an agent error; and
    resolving every source together lets them be fetched concurrently
    instead of one round trip at a time.

    Runs in a thread because acquisition shells out to ``git``. Blocking
    the event loop here would be harmless (nothing else is running yet)
    but the same helper is reached from a sub-workflow spawn, where it
    would not be.

    Args:
        config: The workflow configuration.
        workflow_path: Path to the workflow file, anchoring relative
            local sources.

    Returns:
        Marketplaces keyed by the name a ``plugin@marketplace`` entry
        references. Empty when the workflow declares no sources.

    Raises:
        PluginError: If a source cannot be acquired or is unusable.
    """
    declared = config.workflow.runtime.plugin_sources
    if not declared:
        return {}

    from conductor.plugins.resolution import marketplaces_from, resolve_plugin_sources

    verbose_log(f"Resolving {len(declared)} plugin source(s): {', '.join(sorted(declared))}")
    try:
        resolved = await asyncio.to_thread(
            resolve_plugin_sources,
            declared,
            base_dir=workflow_path.resolve().parent,
            on_warning=lambda message: verbose_log(f"  Plugin sources: {message}", style="yellow"),
        )
    except OSError as exc:
        # The plugin cache is created here, so an unwritable home or a full
        # disk arrives as a bare errno naming only a random temp directory.
        from conductor.plugins.errors import PluginFetchError
        from conductor.plugins.fetch import get_plugin_cache_base

        raise PluginFetchError(
            f"Plugin sources could not be acquired into {get_plugin_cache_base()}: {exc}"
        ) from exc
    for name, entry in resolved.items():
        detail = entry.source.describe()
        if entry.sha:
            detail = f"{detail} @ {entry.sha[:12]}"
        if entry.fetched:
            detail = f"{detail} (fetched)"
        if entry.stale:
            # This line says the run used a plugin version nobody could
            # verify, so it gets the marker rather than reading as one more
            # startup progress line. Assembled in one ``styled`` call: an
            # f-string would render the Text as its plain form and drop the
            # yellow that makes it stand out.
            verbose_log(
                styled(
                    "  {}: {} [yellow]⚠ cached; ref not re-checked[/yellow] — {} plugin(s)",
                    name,
                    detail,
                    len(entry.marketplace.plugins),
                )
            )
        else:
            verbose_log(f"  {name}: {detail} — {len(entry.marketplace.plugins)} plugin(s)")
    return marketplaces_from(resolved)


def _prepare_run_secrets(
    config: WorkflowConfig,
    resolved_environment: ResolvedEnvironment | None,
    emitter: WorkflowEventEmitter,
) -> tuple[SecretValueCache, RunRedactor, SecretUseIndex]:
    """Prepare the run-scoped secret machinery owned by the CLI.

    Creates the run redactor and value-cache pair, attaches the redactor to
    the event emitter, and eagerly indexes the root config's declared secret
    uses so an unknown reference, an ``allow``-policy violation, or an unset
    source variable fails here — before MCP servers are built or plugin
    sources are fetched — through the CLI's existing error printer.

    The pair is injected into the engine constructor, so the engine's
    session marks itself as non-owning and never clears it: cleanup after
    the run's final sinks have drained (terminal record, telemetry close)
    is the CLI's responsibility.

    Args:
        config: The loaded workflow configuration (root; sub-workflow configs
            are indexed lazily by their own engines over the same cache).
        resolved_environment: The ``--environment`` resolution, or ``None``
            for the built-in environment.
        emitter: The run's event emitter — scrubbed from this point on.

    Returns:
        The ``(cache, redactor, uses)`` triple: the engine constructor
        consumes the first two; ``_build_mcp_servers`` consumes the third.

    Raises:
        ConfigurationError: If any declared secret reference fails to
            resolve (unknown ref, disallowed consumer class, unset or empty
            source variable, or a secret-less environment). Messages name
            the reference, source variable, and consumer — never a value.
    """
    from conductor.config.environment import builtin_local_environment

    redactor = RunRedactor()
    cache = SecretValueCache(resolved_environment or builtin_local_environment(), redactor)
    emitter.set_redactor(redactor)
    uses = index_config(config, cache)
    return cache, redactor, uses


async def _build_mcp_servers(
    config: Any,
    secrets: SecretUseIndex | None = None,
) -> dict[str, Any] | None:
    """Build MCP server configurations from workflow config.

    Extracted from ``run_workflow_async`` for reuse in ``resume_workflow_async``.

    Args:
        config: The workflow configuration.
        secrets: The root config's resolved secret-use index, threading
            declared secret deliveries into server resolution. ``None``
            preserves the legacy translation byte-identically (used by
            callers that never indexed the config).

    Returns:
        MCP server configurations dict, or None if none configured.
    """
    if not config.workflow.runtime.mcp_servers:
        return None

    from conductor.providers._apple import policy as apple_policy
    from conductor.providers.resolution import effective_mcp_consumer_providers

    if "apple" in effective_mcp_consumer_providers(config):
        for name, server in config.workflow.runtime.mcp_servers.items():
            apple_policy.check_delivery(name, server)

    mcp_servers: dict[str, Any] = {}
    for name, server in config.workflow.runtime.mcp_servers.items():
        if server.secrets and secrets is None:
            raise ConfigurationError(
                f"MCP server '{name}' declares secret references, but no resolved secret-use "
                "index was provided.",
                suggestion="Prepare the workflow's secrets before building MCP servers.",
            )
        if server.type in ("http", "sse"):
            server_config: dict[str, Any] = {
                "type": server.type,
                "url": server.url,
                "tools": server.tools,
            }
            if server.headers:
                server_config["headers"] = server.headers
        else:
            server_config = {
                "type": "stdio",
                "command": server.command,
                "args": server.args,
                "tools": server.tools,
            }
            if server.env:
                server_config["env"] = server.env
        if server.timeout:
            server_config["timeout"] = server.timeout
        mcp_servers[name] = await resolve_mcp_server_config(
            name, server_config, secret_uses=secrets
        )
    verbose_log(f"MCP servers configured: {list(mcp_servers.keys())}")
    return mcp_servers
