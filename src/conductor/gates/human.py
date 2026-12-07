"""Human gate handler for interactive workflow decisions.

This module implements human-in-the-loop gates that pause workflow execution
for user selection via Rich interactive prompts.
"""

from __future__ import annotations

import asyncio
import sys
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime
from typing import TYPE_CHECKING, Any

from rich.markdown import Markdown as RichMarkdown
from rich.panel import Panel
from rich.prompt import IntPrompt, Prompt
from rich.text import Text

from conductor.console import MarkupFreeConsole, join, make_console, styled
from conductor.exceptions import HumanGateError
from conductor.executor.linkify import linkify_markdown
from conductor.executor.template import TemplateRenderer
from conductor.gates import input as gate_input

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from conductor.config.schema import GateOption, HumanGateStepDef


MULTILINE_SENTINEL = "."
"""Line that terminates a multi-line answer when typed on its own."""

DIALOG_SUBMIT_SENTINEL = "/send"
"""Line that submits a multi-line dialog turn.

Distinct from :data:`MULTILINE_SENTINEL` because a lone ``.`` is likelier to
be an ordinary line of prose in a conversational reply than in a gate answer.
"""


def _eof_key_hint() -> str:
    """Return the platform-appropriate EOF keystroke for display."""
    return "Ctrl-Z then Enter" if sys.platform == "win32" else "Ctrl-D"


def read_multiline_lines(
    console: MarkupFreeConsole,
    *,
    sentinel: str,
    read_line: Callable[[], str] | None = None,
) -> tuple[str, bool]:
    """Read a multi-line answer from stdin (blocking; call on a thread).

    Terminates on a line whose stripped text equals ``sentinel`` or on EOF.
    Internal newlines are preserved; trailing empty lines are dropped, but a
    trailing line of whitespace is kept verbatim -- a real strip would eat the
    meaningful indentation of a pasted code block.

    Args:
        console: Console to print the input hint to.
        sentinel: Line that, typed alone, submits the accumulated text.
            Keyword-only and required: the two gates use different sentinels,
            so a caller states which one it means.
        read_line: Line source; defaults to the builtin ``input``. A timed
            prompt passes a cooperative reader so the whole read stops when
            another channel wins (it raises ``InputCancelled``).

    Returns:
        ``(text, hit_eof)`` -- the collected text and whether the read ended at
        EOF rather than at the sentinel. Callers need the distinction because
        an EOF that yielded no text is a deliberate dismissal (Ctrl-D at an
        empty prompt), whereas the sentinel with no text is merely an empty
        submission.
    """
    console.print(
        styled(
            "  [dim]Enter your answer. Finish with '{}' on its own line (or {}).[/dim]",
            sentinel,
            _eof_key_hint(),
        )
    )
    next_line = read_line if read_line is not None else input
    lines: list[str] = []
    hit_eof = False
    while True:
        try:
            line = next_line()
        except EOFError:
            # The only end-of-input a real stdin produces here: an exhausted
            # or non-tty stream raises EOFError, a closed one ValueError.
            # StopIteration is deliberately *not* caught -- input() would only
            # relay it from a contrived stdin replacement, and treating it as
            # EOF would submit a truncated turn as if the user had pressed
            # Ctrl-D. A test double that runs past what it supplied is a bug
            # in the test, so it must surface rather than read as a dismissal.
            hit_eof = True
            break
        if line.strip() == sentinel:
            break
        lines.append(line)
    return "\n".join(lines).rstrip("\n"), hit_eof


async def read_on_daemon_thread[T](
    fn: Callable[[], T],
    *,
    cancel_event: threading.Event | None = None,
    on_result: Callable[[T], None] | None = None,
) -> T:
    """Run a blocking stdin read on a daemon thread and await its result.

    ``asyncio.to_thread`` would be simpler, but cancelling the returned task
    does not stop the worker: it stays blocked in ``input()`` holding a slot in
    the *shared default* executor. The gate flow cancels the losing CLI arm on
    every dashboard-answered prompt, and a ``questions`` node does that once per
    question — so the default executor's slots drain away, every unrelated
    ``asyncio.to_thread`` in the process eventually blocks forever with no
    error, and ``loop.shutdown_default_executor()`` hangs on exit joining them.

    A dedicated daemon thread holds no shared slot and does not keep the
    interpreter alive. Same reasoning as ``interrupt/listener.py``.

    Without ``cancel_event`` a cancelled read is abandoned, still blocked in
    ``input()``. With it, ``fn`` must be a cooperative read that honors the
    event (see :mod:`conductor.gates.input`): cancellation sets the event,
    waits (bounded) for the reader to exit and discards the abandoned partial
    line, so no reader competes for stdin afterwards.

    Args:
        fn: The blocking callable to run.
        cancel_event: Cancellation flag ``fn`` honors, for cooperative reads.
        on_result: Called in the reader thread before notifying the event loop.

    Returns:
        Whatever ``fn`` returns.
    """
    gate_input.ensure_stdin_available()

    def _read() -> T:
        result = fn()
        if on_result is not None:
            on_result(result)
        return result

    if cancel_event is not None:
        return await gate_input.run_cancellable(lambda _flag: _read(), cancel_event=cancel_event)

    loop = asyncio.get_running_loop()
    future: asyncio.Future[T] = loop.create_future()

    def _settle_result(value: T) -> None:
        if not future.done():
            future.set_result(value)

    def _settle_error(exc: BaseException) -> None:
        if not future.done():
            future.set_exception(exc)

    def _runner() -> None:
        try:
            result = _read()
        except BaseException as exc:  # noqa: BLE001 — relayed to the awaiter
            loop.call_soon_threadsafe(_settle_error, exc)
        else:
            loop.call_soon_threadsafe(_settle_result, result)

    threading.Thread(target=_runner, daemon=True, name="conductor-gate-stdin").start()
    return await future


def option_for_value(agent: HumanGateStepDef, value: str) -> GateOption:
    """Map a response value back to a gate agent's declared option.

    Lives at module level because routing belongs to whoever owns the
    workflow graph — both the handler and the engine need this mapping, and
    neither should reach into the other for it.

    Args:
        agent: The human_gate agent definition.
        value: The selected choice value.

    Returns:
        The matching GateOption.

    Raises:
        HumanGateError: If no option carries that value.
    """
    for option in agent.options or []:
        if option.value == value:
            return option
    raise HumanGateError(
        f"Gate response value '{value}' does not match any option for gate '{agent.name}'",
        suggestion="Check the option values in the workflow YAML",
    )


@dataclass(frozen=True)
class GateChoice:
    """One selectable choice in a human prompt.

    Deliberately has no ``route`` — routing is a workflow-graph concern, not
    an interaction concern. Callers that route (``human_gate``) keep their own
    ``value -> route`` map; callers that merely record an answer
    (``questions``) would otherwise be forced to invent a meaningless
    sentinel route for every synthesized choice.
    """

    label: str
    """Display text for the choice."""

    value: str
    """Value reported back when this choice is selected."""

    prompt_for: str | None = None
    """Optional field name to collect free text for after selection."""

    multiline: bool = False
    """Whether that free-text collection accepts multi-line input."""


@dataclass(frozen=True)
class GateTimeout:
    """The deadline and fallback of a timed prompt, for display and resolution."""

    deadline: float
    """Absolute Unix time at which the fallback applies."""

    activation_id: str
    """Identity of the gate activation; constant across a questions step."""

    description: str
    """Human-readable fallback, e.g. ``selects "Approve"``."""

    fallback_value: str | None = None
    """Choice value applied on timeout (``human_gate``); ``None`` for questions."""

    fallback_label: str | None = None
    """Label of ``fallback_value``."""

    fallback_input: dict[str, str] = field(default_factory=dict)
    """Rendered ``additional_input`` recorded with the fallback."""


def format_deadline(deadline: float, now: float | None = None) -> str:
    """Render an absolute deadline as local wall time plus the time remaining."""
    now = time.time() if now is None else now
    try:
        moment = datetime.fromtimestamp(deadline)
        today = datetime.fromtimestamp(now).date()
    except (OverflowError, OSError, ValueError):
        return "at an unrepresentable time"
    clock = moment.strftime("%H:%M:%S" if moment.date() == today else "%Y-%m-%d %H:%M:%S")
    return f"at {clock} (in {format_remaining(deadline - now)})"


def format_remaining(seconds: float) -> str:
    """Render a nonnegative duration compactly, e.g. ``1h 05m`` or ``42s``."""
    total = max(0, int(seconds + 0.999))
    hours, rest = divmod(total, 3600)
    minutes, secs = divmod(rest, 60)
    if hours:
        return f"{hours}h {minutes:02d}m"
    if minutes:
        return f"{minutes}m {secs:02d}s"
    return f"{secs}s"


@dataclass(frozen=True)
class GatePrompt:
    """A single human prompt, independent of any workflow graph.

    This is the unit both ``human_gate`` and ``questions`` present. It carries
    only what an interaction needs: who is asking, the rendered text, the
    choices, and the two policy knobs that differ between callers.
    """

    name: str
    """Agent name this prompt is attributed to.

    The name the dashboard and ``conductor gate respond`` address a waiting
    prompt by. A ``questions`` node reuses its node name for every question,
    which is why ``prompt_id`` exists.
    """

    prompt: str
    """Prompt text, already rendered and linkified by the caller."""

    choices: list[GateChoice]
    """Choices to present, in display order."""

    prompt_id: str | None = None
    """Staleness token distinguishing successive prompts under one name.

    ``None`` for a standalone gate, which is never presented back-to-back
    under the same name.
    """

    auto_select: str | None = None
    """Choice value to select under ``--skip-gates``.

    Callers for which auto-selecting would fabricate a human answer (rather
    than take a declared default path) must not reach the prompt at all under
    ``--skip-gates``; they short-circuit instead of setting this.
    """

    timeout: GateTimeout | None = None
    """Deadline and fallback, when the author configured a timeout."""

    cooperative_input: bool = False
    """Read the terminal cooperatively so another channel can stop the read.

    Set by the engine whenever the terminal races the dashboard or a
    deadline; a plain terminal-only prompt keeps the blocking reader.
    """

    on_submit: Callable[[GateResponse], None] | None = field(
        default=None, compare=False, repr=False
    )
    """Claim a complete answer in the reader thread before event-loop delivery."""

    validate_response: Callable[[GateResponse], str | None] | None = field(
        default=None, compare=False, repr=False
    )
    """Thread-safe validator returning a rejection reason, or ``None`` if valid."""


@dataclass(frozen=True)
class GateResponse:
    """A human's answer to a single :class:`GatePrompt`."""

    value: str
    """The selected choice's value."""

    label: str
    """The selected choice's label."""

    additional_input: dict[str, str] = field(default_factory=dict)
    """Free text collected via the choice's ``prompt_for``, if any."""

    prompt_id: str | None = None
    """Echo of the prompt's staleness token."""

    resolved_by: str | None = None
    """Which channel decided: ``terminal``, ``web``, ``timeout``, ``skip_gates``
    or ``restored`` (a winner recovered from a checkpoint)."""


@dataclass
class GateResult:
    """Result of a human gate interaction.

    Contains the selected option, the route to take, and any additional
    input collected via prompt_for.
    """

    selected_option: GateOption
    """The option that was selected."""

    route: str
    """The route to take next."""

    additional_input: dict[str, str] = field(default_factory=dict)
    """Any additional text input collected via prompt_for."""

    resolved_by: str | None = None
    """Which channel decided (see :attr:`GateResponse.resolved_by`)."""

    prompt_id: str | None = None
    """Presentation token of the prompt that was resolved."""


class HumanGateHandler:
    """Handles human-in-the-loop gate interactions.

    This class displays options to the user via Rich-formatted prompts
    and collects their selection. It also supports --skip-gates mode
    for automation testing.

    Example:
        >>> handler = HumanGateHandler()
        >>> result = await handler.handle_gate(agent, context)
        >>> print(f"User selected: {result.selected_option.label}")
        >>> print(f"Routing to: {result.route}")
    """

    def __init__(
        self,
        console: MarkupFreeConsole | None = None,
        skip_gates: bool = False,
    ) -> None:
        """Initialize the HumanGateHandler.

        Args:
            console: Rich console for output. Creates one if not provided.
            skip_gates: If True, resolve a prompt without asking, by selecting
                its ``auto_select`` value. Prompts that set no ``auto_select``
                (auto-selecting would invent an answer) are still presented,
                so such callers must short-circuit before reaching here.
        """
        self.console = console or make_console()
        self.skip_gates = skip_gates
        self.renderer = TemplateRenderer()

    async def handle_gate(
        self,
        agent: HumanGateStepDef,
        context: dict[str, Any],
        base_dir: Path | None = None,
    ) -> GateResult:
        """Handle a human gate interaction.

        Displays the prompt and options to the user, collects their selection,
        and optionally prompts for additional text input.

        Args:
            agent: The human_gate agent definition.
            context: Current workflow context for template rendering.
            base_dir: Optional directory for resolving relative file paths
                in the rendered prompt into clickable markdown links.

        Returns:
            GateResult with selected option, route, and any additional input.

        Raises:
            HumanGateError: If gate has no options or interaction fails.
        """
        if not agent.options:
            raise HumanGateError(
                f"Human gate '{agent.name}' has no options defined",
                suggestion="Add 'options' list to the human_gate agent",
            )

        gate_prompt = self.build_gate_prompt(agent, context, base_dir=base_dir)
        response = await self.prompt(gate_prompt)

        selected = option_for_value(agent, response.value)
        return GateResult(
            selected_option=selected,
            route=selected.route,
            additional_input=response.additional_input,
        )

    def build_gate_prompt(
        self,
        agent: HumanGateStepDef,
        context: dict[str, Any],
        base_dir: Path | None = None,
    ) -> GatePrompt:
        """Render a ``human_gate`` agent into a graph-agnostic prompt.

        Args:
            agent: The human_gate agent definition.
            context: Current workflow context for template rendering.
            base_dir: Optional directory for resolving relative file paths
                in the rendered prompt into clickable markdown links.

        Returns:
            A GatePrompt whose ``auto_select`` is the first option, matching
            ``--skip-gates`` behavior for gates. That is a declared route on a
            real gate, not an invented human answer.
        """
        prompt_text = self.renderer.render(agent.prompt, context)
        prompt_text = linkify_markdown(prompt_text, base_dir=base_dir)
        options = agent.options or []
        return GatePrompt(
            name=agent.name,
            prompt=prompt_text,
            choices=[
                GateChoice(
                    label=o.label,
                    value=o.value,
                    prompt_for=o.prompt_for,
                    multiline=o.multiline,
                )
                for o in options
            ],
            auto_select=options[0].value if options else None,
        )

    async def prompt(self, gate_prompt: GatePrompt) -> GateResponse:
        """Present one prompt to the user and collect their answer.

        Knows nothing about the workflow graph — no routes, no agent
        definitions. Both ``human_gate`` and ``questions`` funnel through
        here so terminal behavior stays identical between them.

        Args:
            gate_prompt: The prompt to present.

        Returns:
            GateResponse with the selected value, label, and any free text.

        Raises:
            HumanGateError: If the prompt has no choices.
        """
        if not gate_prompt.choices:
            raise HumanGateError(
                f"Human prompt '{gate_prompt.name}' has no choices to present",
                suggestion="Provide at least one selectable choice",
            )

        if self.skip_gates and gate_prompt.auto_select is not None:
            return self._auto_select_choice(gate_prompt)

        def _submit(selected: GateChoice, additional_input: dict[str, str]) -> None:
            if gate_prompt.on_submit is not None:
                response = GateResponse(
                    value=selected.value,
                    label=selected.label,
                    additional_input=additional_input,
                    prompt_id=gate_prompt.prompt_id,
                    resolved_by="terminal",
                )
                if (
                    gate_prompt.validate_response is None
                    or gate_prompt.validate_response(response) is None
                ):
                    gate_prompt.on_submit(response)

        def _select(selected: GateChoice) -> None:
            if not selected.prompt_for:
                _submit(selected, {})

        cooperative = gate_prompt.cooperative_input and gate_input.supports_cancellable_input()
        while True:
            selected = await self._display_and_select(
                gate_prompt.prompt,
                gate_prompt.choices,
                timeout=gate_prompt.timeout,
                cooperative=cooperative,
                on_select=_select,
            )

            additional_input: dict[str, str] = {}
            if selected.prompt_for:
                additional_input = await self._collect_additional_input(
                    selected.prompt_for,
                    multiline=selected.multiline,
                    cooperative=cooperative,
                    timed=gate_prompt.timeout is not None,
                    on_input=lambda value, selected=selected: _submit(selected, value),
                )

            response = GateResponse(
                value=selected.value,
                label=selected.label,
                additional_input=additional_input,
                prompt_id=gate_prompt.prompt_id,
                resolved_by="terminal",
            )
            rejection = (
                gate_prompt.validate_response(response)
                if gate_prompt.validate_response is not None
                else None
            )
            if rejection is None:
                return response
            self.console.print(styled("[red]{}[/red]", rejection))

    def auto_select_response(self, gate_prompt: GatePrompt) -> GateResponse:
        """Resolve ``gate_prompt`` under ``--skip-gates`` without any input channel.

        Args:
            gate_prompt: The prompt; its ``auto_select`` must be set.

        Returns:
            GateResponse for the auto-selected choice.
        """
        return self._auto_select_choice(gate_prompt)

    def announce_timeout(self, gate_prompt: GatePrompt) -> None:
        """Tell the terminal user that the deadline decided this prompt."""
        timeout = gate_prompt.timeout
        description = timeout.description if timeout is not None else "applied its fallback"
        self.console.print(
            styled("\n[yellow]⏱ Timed out:[/yellow] '{}' {}.", gate_prompt.name, description)
        )

    def announce_rejected(self, gate_prompt: GatePrompt, reason: str) -> None:
        """Tell the terminal user their answer lost (another channel or the deadline won)."""
        self.console.print(
            styled(
                "\n[yellow]Your answer for '{}' was not used:[/yellow] {}", gate_prompt.name, reason
            )
        )

    def _display_timeout_notice(self, timeout: GateTimeout) -> None:
        self.console.print(
            styled(
                "\n[yellow]⏱ Times out {}: then it {}.[/yellow]",
                format_deadline(timeout.deadline),
                timeout.description,
            )
        )
        self.console.print(
            Text.from_markup(
                "[dim]  Only a fully submitted answer counts: choosing an option or "
                "typing feedback does not extend the deadline.[/dim]"
            )
        )

    def _auto_select_choice(self, gate_prompt: GatePrompt) -> GateResponse:
        """Resolve a prompt without user interaction (``--skip-gates``).

        Args:
            gate_prompt: The prompt being auto-resolved. Its ``auto_select``
                must be set.

        Returns:
            GateResponse for the auto-selected choice.

        Raises:
            HumanGateError: If ``auto_select`` names no known choice.
        """
        for choice in gate_prompt.choices:
            if choice.value == gate_prompt.auto_select:
                self.console.print(
                    styled("\n[dim]Auto-selecting: {} (--skip-gates)[/dim]", choice.label)
                )
                return GateResponse(
                    value=choice.value,
                    label=choice.label,
                    additional_input={},  # No input collection in skip mode
                    prompt_id=gate_prompt.prompt_id,
                    resolved_by="skip_gates",
                )
        raise HumanGateError(
            f"auto_select value '{gate_prompt.auto_select}' does not match any "
            f"choice for prompt '{gate_prompt.name}'",
            suggestion="This is an internal error; please report it",
        )

    async def _display_and_select(
        self,
        prompt_text: str,
        choices: list[GateChoice],
        *,
        timeout: GateTimeout | None = None,
        cooperative: bool = False,
        on_select: Callable[[GateChoice], None] | None = None,
    ) -> GateChoice:
        """Display prompt and get user selection.

        Uses Rich for beautiful terminal UI with numbered options.

        Args:
            prompt_text: The rendered prompt to display.
            choices: List of choices to select from.
            timeout: Deadline and fallback to announce, if any.
            cooperative: Read with the cancellable reader.
            on_select: Called in the reader thread for a valid selection.

        Returns:
            The selected GateChoice.
        """
        # Display the prompt in a styled panel (render as Markdown for rich formatting)
        self.console.print()
        self.console.print(
            Panel(
                RichMarkdown(prompt_text),
                title=Text.from_markup("[bold cyan]Decision Required[/bold cyan]"),
                border_style="cyan",
            )
        )

        # Display options as numbered list
        self.console.print()
        self.console.print(Text.from_markup("[bold]Options:[/bold]"))
        for i, choice in enumerate(choices, 1):
            self.console.print(styled("  [cyan][{}][/cyan] {}", i, choice.label))
        if timeout is not None:
            self._display_timeout_notice(timeout)

        # Get user selection — run in thread to avoid blocking the event loop
        # (blocking here prevents the web dashboard from updating)
        valid_choices = [str(i) for i in range(1, len(choices) + 1)]

        def _selected(value: str) -> None:
            if on_select is not None and value.strip() in valid_choices:
                on_select(choices[int(value.strip()) - 1])

        while True:
            if cooperative:
                choice_input = await self._ask_cooperatively(
                    join(
                        "",
                        [
                            Text.from_markup("\n[bold]Select option[/bold] "),
                            styled(
                                "[bold magenta]{}[/bold magenta]: ", f"[{'/'.join(valid_choices)}]"
                            ),
                        ],
                    ),
                    on_result=_selected,
                )
                if choice_input.strip() not in valid_choices:
                    self.console.print(
                        Text.from_markup("[red]Please select one of the available options[/red]")
                    )
                    continue
                choice_input = choice_input.strip()
            else:

                def _ask_choice() -> str:
                    return Prompt.ask(
                        Text.from_markup("\n[bold]Select option[/bold]"),
                        choices=valid_choices,
                        show_choices=True,
                    )

                choice_input = await read_on_daemon_thread(_ask_choice, on_result=_selected)
            try:
                index = int(choice_input) - 1
                if 0 <= index < len(choices):
                    selected = choices[index]
                    self.console.print(styled("\n[green]Selected:[/green] {}", selected.label))
                    return selected
            except ValueError:
                pass
            self.console.print(Text.from_markup("[red]Invalid selection. Please try again.[/red]"))

    async def _ask_cooperatively(
        self, prompt: Text, *, on_result: Callable[[str], None] | None = None
    ) -> str:
        """Print ``prompt`` and read one line with the cancellable reader."""
        cancel = threading.Event()
        reader = gate_input.CooperativeReader(cancel)

        def _ask() -> str:
            self.console.print(prompt, end="")
            self.console.file.flush()
            return reader()

        return await read_on_daemon_thread(_ask, cancel_event=cancel, on_result=on_result)

    async def _collect_additional_input(
        self,
        field_name: str,
        multiline: bool = False,
        *,
        cooperative: bool = False,
        timed: bool = False,
        on_input: Callable[[dict[str, str]], None] | None = None,
    ) -> dict[str, str]:
        """Collect additional text input from user.

        Prompts the user for additional text input as specified by the
        prompt_for field on the selected option.

        Args:
            field_name: The name of the field to prompt for.
            multiline: If True and stdin is a TTY, read until a lone ``.``
                or EOF instead of stopping at the first newline.

            cooperative: Read with the cancellable reader.
            timed: Remind the user that the deadline still applies.
            on_input: Called in the reader thread with the complete feedback.

        Returns:
            Dictionary with the field name and collected value.
        """
        self.console.print()
        self.console.print(styled("[bold]Please provide {}:[/bold]", field_name))
        if timed:
            self.console.print(
                Text.from_markup(
                    "[yellow]  The deadline still applies: submit before it passes or the "
                    "timeout choice is used instead.[/yellow]"
                )
            )

        def _submitted(value: str) -> None:
            if on_input is not None:
                on_input({field_name: value})

        if cooperative:
            if multiline and sys.stdin.isatty():
                cancel = threading.Event()
                reader = gate_input.CooperativeReader(cancel)

                def _read_lines() -> str:
                    text, _ = read_multiline_lines(
                        self.console, sentinel=MULTILINE_SENTINEL, read_line=reader
                    )
                    return text

                value = await read_on_daemon_thread(
                    _read_lines, cancel_event=cancel, on_result=_submitted
                )
                return {field_name: value}
            value = await self._ask_cooperatively(
                styled("  {}: ", field_name), on_result=_submitted
            )
            return {field_name: value}

        # Without a TTY, fall back: _read_multiline treats EOF as "submit" and
        # would return "" instantly on a DEVNULL stdin, letting the CLI arm win
        # the race in _resolve_human_prompt with an empty answer.
        if multiline and sys.stdin.isatty():
            value = await read_on_daemon_thread(self._read_multiline, on_result=_submitted)
            return {field_name: value}

        def _ask_value() -> str:
            # ``field_name`` comes from the workflow YAML, and ``Prompt``
            # parses its prompt with ``Text.from_markup`` regardless of the
            # console's ``markup=False`` -- so this has to be a ``Text``.
            return Prompt.ask(styled("  {}", field_name))

        value = await read_on_daemon_thread(_ask_value, on_result=_submitted)
        return {field_name: value}

    def _read_multiline(self) -> str:
        """Read a multi-line answer from stdin (blocking; call in a thread).

        Delegates to the shared :func:`read_multiline_lines` with this gate's
        historical ``.`` sentinel.

        Returns:
            The collected text, with trailing empty lines dropped and internal
            newlines preserved.
        """
        text, _ = read_multiline_lines(self.console, sentinel=MULTILINE_SENTINEL)
        return text


@dataclass
class MaxIterationsPromptResult:
    """Result of a max iterations limit prompt.

    Contains whether to continue execution and how many additional
    iterations to allow.
    """

    continue_execution: bool
    """Whether to continue execution with additional iterations."""

    additional_iterations: int
    """Number of additional iterations to allow (0 if stopping)."""


class MaxIterationsHandler:
    """Handles max iterations limit prompts.

    When a workflow reaches its max iterations limit, this handler displays
    an interactive prompt allowing the user to specify additional iterations
    or stop execution. In skip_gates mode, it auto-stops without prompting.

    Example:
        >>> handler = MaxIterationsHandler()
        >>> result = await handler.handle_limit_reached(10, 10, ["agent1", "agent2"])
        >>> if result.continue_execution:
        ...     print(f"Continuing with {result.additional_iterations} more iterations")
        ... else:
        ...     print("Stopping workflow")
    """

    def __init__(
        self,
        console: MarkupFreeConsole | None = None,
        skip_gates: bool = False,
    ) -> None:
        """Initialize the MaxIterationsHandler.

        Args:
            console: Rich console for output. Creates one if not provided.
            skip_gates: If True, auto-stops without prompting (for automation).
        """
        self.console = console or make_console()
        self.skip_gates = skip_gates

    async def handle_limit_reached(
        self,
        current_iteration: int,
        max_iterations: int,
        agent_history: list[str],
    ) -> MaxIterationsPromptResult:
        """Prompt user when max iterations limit is reached.

        Displays the current workflow state and prompts the user to specify
        how many additional iterations to allow. If skip_gates is enabled,
        returns immediately with continue_execution=False.

        Args:
            current_iteration: Current number of iterations executed.
            max_iterations: The configured maximum iterations limit.
            agent_history: Ordered list of agent names that were executed.

        Returns:
            MaxIterationsPromptResult with user's decision.
        """
        # In skip_gates mode, auto-stop without prompting
        if self.skip_gates:
            self.console.print(
                Text.from_markup(
                    "\n[dim]Max iterations reached. Auto-stopping (--skip-gates)[/dim]"
                )
            )
            return MaxIterationsPromptResult(
                continue_execution=False,
                additional_iterations=0,
            )

        # Display the max iterations panel
        self._display_limit_reached_panel(current_iteration, max_iterations, agent_history)

        # Prompt for additional iterations
        additional = await self._prompt_for_additional_iterations()

        if additional > 0:
            self.console.print(
                styled("\n[green]Continuing with {} additional iteration(s)[/green]", additional)
            )
            return MaxIterationsPromptResult(
                continue_execution=True,
                additional_iterations=additional,
            )
        else:
            self.console.print(Text.from_markup("\n[yellow]Stopping workflow execution[/yellow]"))
            return MaxIterationsPromptResult(
                continue_execution=False,
                additional_iterations=0,
            )

    def _display_limit_reached_panel(
        self,
        current_iteration: int,
        max_iterations: int,
        agent_history: list[str],
    ) -> None:
        """Display the max iterations reached panel.

        Shows the current iteration state and recent agent execution history
        to help the user understand if there's a loop issue.

        Args:
            current_iteration: Current number of iterations executed.
            max_iterations: The configured maximum iterations limit.
            agent_history: Ordered list of agent names that were executed.
        """
        # Build content for the panel
        content_lines = [
            f"Workflow has reached the iteration limit ({current_iteration}/{max_iterations})",
            "",
        ]

        # Show last N agents executed
        last_n = 5
        if agent_history:
            recent_agents = agent_history[-last_n:]
            content_lines.append(f"Last {len(recent_agents)} agents executed:")
            for i, agent_name in enumerate(recent_agents, 1):
                content_lines.append(f"  {i}. {agent_name}")
            content_lines.append("")

        # Check for potential loop (same agent repeated)
        if len(agent_history) >= 3:
            last_agents = agent_history[-3:]
            if len(set(last_agents)) <= 2:
                content_lines.append(
                    Text.from_markup("[yellow]This may indicate a loop between agents.[/yellow]")
                )

        # Create and display the panel
        self.console.print()
        self.console.print(
            Panel(
                join("\n", content_lines),
                title=Text.from_markup("[bold yellow]Max Iterations Reached[/bold yellow]"),
                border_style="yellow",
            )
        )

    async def _prompt_for_additional_iterations(self) -> int:
        """Prompt the user for additional iterations.

        Returns:
            Number of additional iterations to allow (0 to stop).
        """
        self.console.print()
        try:

            def _ask_int() -> int:
                return IntPrompt.ask(
                    Text.from_markup(
                        "[bold]How many more iterations would you like to allow?[/bold]"
                    ),
                    default=0,
                )

            value = await read_on_daemon_thread(_ask_int)
            return max(0, value)  # Ensure non-negative
        except (ValueError, KeyboardInterrupt, EOFError):
            # EOFError fires when stdin is not a TTY (CI, ``< /dev/null``,
            # containers without an attached terminal). Treat it as
            # "stop" — same as the user typing 0 — so the dashboard's
            # iteration_limit_resolved event still fires (issue #134).
            return 0
