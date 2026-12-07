"""Unit tests for HumanGateHandler with mocked terminal input."""

from __future__ import annotations

import contextlib
from unittest.mock import MagicMock, patch

import pytest

from conductor.config.schema import AgentDef, GateOption, HumanGateStepDef
from conductor.exceptions import HumanGateError
from conductor.gates.human import (
    DIALOG_SUBMIT_SENTINEL,
    MULTILINE_SENTINEL,
    GateResult,
    HumanGateHandler,
    read_multiline_lines,
)


@pytest.fixture
def mock_console() -> MagicMock:
    """Create a mock Rich console."""
    return MagicMock()


@pytest.fixture
def sample_options() -> list[GateOption]:
    """Create sample gate options."""
    return [
        GateOption(
            label="Approve and continue",
            value="approved",
            route="next_agent",
        ),
        GateOption(
            label="Request changes",
            value="changes_requested",
            route="revision_agent",
        ),
        GateOption(
            label="Reject",
            value="rejected",
            route="$end",
        ),
    ]


@pytest.fixture
def sample_options_with_prompt_for() -> list[GateOption]:
    """Create sample gate options with prompt_for field."""
    return [
        GateOption(
            label="Approve with feedback",
            value="approved_with_feedback",
            route="next_agent",
            prompt_for="feedback",
        ),
        GateOption(
            label="Reject",
            value="rejected",
            route="$end",
        ),
    ]


@pytest.fixture
def human_gate_agent(sample_options: list[GateOption]) -> AgentDef:
    """Create a sample human_gate agent."""
    return HumanGateStepDef(
        name="approval_gate",
        prompt="Please review the following content:\n\n{{ agent1.output }}",
        options=sample_options,
    )


@pytest.fixture
def human_gate_agent_with_prompt_for(
    sample_options_with_prompt_for: list[GateOption],
) -> AgentDef:
    """Create a sample human_gate agent with prompt_for option."""
    return HumanGateStepDef(
        name="feedback_gate",
        prompt="Please provide your feedback:",
        options=sample_options_with_prompt_for,
    )


@pytest.fixture
def human_gate_agent_no_options() -> AgentDef:
    """Create an invalid human_gate agent without options."""
    # We need to bypass the validator for testing error handling
    agent = AgentDef.__new__(AgentDef)
    object.__setattr__(agent, "name", "bad_gate")
    object.__setattr__(agent, "type", "human_gate")
    object.__setattr__(agent, "prompt", "This should fail")
    object.__setattr__(agent, "options", None)
    object.__setattr__(agent, "description", None)
    object.__setattr__(agent, "model", None)
    object.__setattr__(agent, "input", [])
    object.__setattr__(agent, "tools", None)
    object.__setattr__(agent, "system_prompt", None)
    object.__setattr__(agent, "output", None)
    object.__setattr__(agent, "routes", [])
    return agent


class TestGateResult:
    """Tests for the GateResult dataclass."""

    def test_gate_result_creation(self, sample_options: list[GateOption]) -> None:
        """Test creating a GateResult."""
        result = GateResult(
            selected_option=sample_options[0],
            route="next_agent",
            additional_input={"feedback": "Looks good!"},
        )
        assert result.selected_option == sample_options[0]
        assert result.route == "next_agent"
        assert result.additional_input == {"feedback": "Looks good!"}

    def test_gate_result_default_additional_input(self, sample_options: list[GateOption]) -> None:
        """Test GateResult with default additional_input."""
        result = GateResult(
            selected_option=sample_options[0],
            route="next_agent",
        )
        assert result.additional_input == {}


class TestHumanGateHandler:
    """Tests for the HumanGateHandler class."""

    def test_init_defaults(self) -> None:
        """Test handler initialization with defaults."""
        handler = HumanGateHandler()
        assert handler.skip_gates is False
        assert handler.console is not None

    def test_init_with_skip_gates(self) -> None:
        """Test handler initialization with skip_gates=True."""
        handler = HumanGateHandler(skip_gates=True)
        assert handler.skip_gates is True

    def test_init_with_console(self, mock_console: MagicMock) -> None:
        """Test handler initialization with custom console."""
        handler = HumanGateHandler(console=mock_console)
        assert handler.console is mock_console


class TestHumanGateHandlerSkipGates:
    """Tests for --skip-gates mode (auto-selection)."""

    @pytest.mark.asyncio
    async def test_skip_gates_auto_selects_first_option(
        self,
        mock_console: MagicMock,
        human_gate_agent: AgentDef,
        sample_options: list[GateOption],
    ) -> None:
        """Test that skip_gates mode auto-selects the first option."""
        handler = HumanGateHandler(console=mock_console, skip_gates=True)
        context = {"agent1": {"output": "Test output"}}

        result = await handler.handle_gate(human_gate_agent, context)

        assert result.selected_option == sample_options[0]
        assert result.route == "next_agent"
        assert result.additional_input == {}
        # Verify console output indicates auto-selection
        mock_console.print.assert_called()

    @pytest.mark.asyncio
    async def test_skip_gates_does_not_collect_prompt_for(
        self,
        mock_console: MagicMock,
        human_gate_agent_with_prompt_for: AgentDef,
    ) -> None:
        """Test that skip_gates mode does not collect additional input."""
        handler = HumanGateHandler(console=mock_console, skip_gates=True)
        context = {}

        result = await handler.handle_gate(human_gate_agent_with_prompt_for, context)

        # Should auto-select first option but not collect additional input
        assert result.selected_option.value == "approved_with_feedback"
        assert result.additional_input == {}  # No input collected in skip mode


class TestHumanGateHandlerInteractive:
    """Tests for interactive mode with mocked terminal input."""

    @pytest.mark.asyncio
    async def test_handle_gate_no_options_raises_error(
        self,
        mock_console: MagicMock,
        human_gate_agent_no_options: AgentDef,
    ) -> None:
        """Test that gate without options raises HumanGateError."""
        handler = HumanGateHandler(console=mock_console)
        context = {}

        with pytest.raises(HumanGateError) as exc_info:
            await handler.handle_gate(human_gate_agent_no_options, context)

        assert "no options defined" in str(exc_info.value)

    @pytest.mark.asyncio
    async def test_display_and_select_option_1(
        self,
        mock_console: MagicMock,
        human_gate_agent: AgentDef,
        sample_options: list[GateOption],
    ) -> None:
        """Test selecting option 1 via Prompt.ask."""
        handler = HumanGateHandler(console=mock_console, skip_gates=False)
        context = {"agent1": {"output": "Review this content"}}

        with patch("conductor.gates.human.Prompt.ask", return_value="1"):
            result = await handler.handle_gate(human_gate_agent, context)

        assert result.selected_option == sample_options[0]
        assert result.route == "next_agent"

    @pytest.mark.asyncio
    async def test_display_and_select_option_2(
        self,
        mock_console: MagicMock,
        human_gate_agent: AgentDef,
        sample_options: list[GateOption],
    ) -> None:
        """Test selecting option 2 via Prompt.ask."""
        handler = HumanGateHandler(console=mock_console, skip_gates=False)
        context = {"agent1": {"output": "Review this content"}}

        with patch("conductor.gates.human.Prompt.ask", return_value="2"):
            result = await handler.handle_gate(human_gate_agent, context)

        assert result.selected_option == sample_options[1]
        assert result.route == "revision_agent"

    @pytest.mark.asyncio
    async def test_display_and_select_option_3_routes_to_end(
        self,
        mock_console: MagicMock,
        human_gate_agent: AgentDef,
        sample_options: list[GateOption],
    ) -> None:
        """Test selecting option 3 which routes to $end."""
        handler = HumanGateHandler(console=mock_console, skip_gates=False)
        context = {"agent1": {"output": "Review this content"}}

        with patch("conductor.gates.human.Prompt.ask", return_value="3"):
            result = await handler.handle_gate(human_gate_agent, context)

        assert result.selected_option == sample_options[2]
        assert result.route == "$end"

    @pytest.mark.asyncio
    async def test_collect_additional_input(
        self,
        mock_console: MagicMock,
        human_gate_agent_with_prompt_for: AgentDef,
    ) -> None:
        """Test collecting additional input via prompt_for."""
        handler = HumanGateHandler(console=mock_console, skip_gates=False)
        context = {}

        # First call returns option selection, second returns feedback text
        with patch(
            "conductor.gates.human.Prompt.ask",
            side_effect=["1", "This is my feedback"],
        ):
            result = await handler.handle_gate(human_gate_agent_with_prompt_for, context)

        assert result.selected_option.value == "approved_with_feedback"
        assert result.additional_input == {"feedback": "This is my feedback"}

    @pytest.mark.asyncio
    async def test_prompt_rendered_with_context(
        self,
        mock_console: MagicMock,
        human_gate_agent: AgentDef,
    ) -> None:
        """Test that prompt template is rendered with context."""
        handler = HumanGateHandler(console=mock_console, skip_gates=False)
        context = {"agent1": {"output": "Generated content here"}}

        with (
            patch("conductor.gates.human.Prompt.ask", return_value="1"),
            patch("conductor.gates.human.Panel") as mock_panel,
        ):
            await handler.handle_gate(human_gate_agent, context)

            # Verify Panel was called with rendered content wrapped in RichMarkdown
            mock_panel.assert_called()
            panel_args = mock_panel.call_args
            # First positional arg should be a RichMarkdown instance
            rendered_prompt = panel_args[0][0]
            from rich.markdown import Markdown as RichMarkdown

            assert isinstance(rendered_prompt, RichMarkdown)
            assert "Generated content here" in rendered_prompt.markup


class TestMaxIterationsPromptResult:
    """Tests for MaxIterationsPromptResult dataclass."""

    def test_prompt_result_continue(self) -> None:
        """Test creating a result that continues execution."""
        from conductor.gates.human import MaxIterationsPromptResult

        result = MaxIterationsPromptResult(
            continue_execution=True,
            additional_iterations=10,
        )
        assert result.continue_execution is True
        assert result.additional_iterations == 10

    def test_prompt_result_stop(self) -> None:
        """Test creating a result that stops execution."""
        from conductor.gates.human import MaxIterationsPromptResult

        result = MaxIterationsPromptResult(
            continue_execution=False,
            additional_iterations=0,
        )
        assert result.continue_execution is False
        assert result.additional_iterations == 0


class TestMaxIterationsHandler:
    """Tests for MaxIterationsHandler class."""

    def test_init_defaults(self) -> None:
        """Test handler initialization with defaults."""
        from conductor.gates.human import MaxIterationsHandler

        handler = MaxIterationsHandler()
        assert handler.skip_gates is False
        assert handler.console is not None

    def test_init_with_skip_gates(self) -> None:
        """Test handler initialization with skip_gates=True."""
        from conductor.gates.human import MaxIterationsHandler

        handler = MaxIterationsHandler(skip_gates=True)
        assert handler.skip_gates is True

    def test_init_with_console(self, mock_console: MagicMock) -> None:
        """Test handler initialization with custom console."""
        from conductor.gates.human import MaxIterationsHandler

        handler = MaxIterationsHandler(console=mock_console)
        assert handler.console is mock_console


class TestMaxIterationsHandlerSkipGates:
    """Tests for --skip-gates mode (auto-stop)."""

    @pytest.mark.asyncio
    async def test_skip_gates_auto_stops(self, mock_console: MagicMock) -> None:
        """Test that skip_gates mode auto-stops without prompting."""
        from conductor.gates.human import MaxIterationsHandler

        handler = MaxIterationsHandler(console=mock_console, skip_gates=True)

        result = await handler.handle_limit_reached(
            current_iteration=10,
            max_iterations=10,
            agent_history=["agent1", "agent2", "agent3"],
        )

        assert result.continue_execution is False
        assert result.additional_iterations == 0
        # Verify console output indicates auto-stop
        mock_console.print.assert_called()

    @pytest.mark.asyncio
    async def test_skip_gates_with_empty_history(self, mock_console: MagicMock) -> None:
        """Test skip_gates mode with empty agent history."""
        from conductor.gates.human import MaxIterationsHandler

        handler = MaxIterationsHandler(console=mock_console, skip_gates=True)

        result = await handler.handle_limit_reached(
            current_iteration=5,
            max_iterations=5,
            agent_history=[],
        )

        assert result.continue_execution is False
        assert result.additional_iterations == 0


class TestMaxIterationsHandlerInteractive:
    """Tests for interactive mode with mocked terminal input."""

    @pytest.mark.asyncio
    async def test_user_enters_positive_number(self, mock_console: MagicMock) -> None:
        """Test that user entering positive number continues execution."""
        from conductor.gates.human import MaxIterationsHandler

        handler = MaxIterationsHandler(console=mock_console, skip_gates=False)

        # Mock IntPrompt.ask to return 5
        with patch("conductor.gates.human.IntPrompt.ask", return_value=5):
            result = await handler.handle_limit_reached(
                current_iteration=10,
                max_iterations=10,
                agent_history=["agent1", "agent2"],
            )

        assert result.continue_execution is True
        assert result.additional_iterations == 5

    @pytest.mark.asyncio
    async def test_user_enters_zero(self, mock_console: MagicMock) -> None:
        """Test that user entering 0 stops execution."""
        from conductor.gates.human import MaxIterationsHandler

        handler = MaxIterationsHandler(console=mock_console, skip_gates=False)

        # Mock IntPrompt.ask to return 0
        with patch("conductor.gates.human.IntPrompt.ask", return_value=0):
            result = await handler.handle_limit_reached(
                current_iteration=10,
                max_iterations=10,
                agent_history=["agent1", "agent2"],
            )

        assert result.continue_execution is False
        assert result.additional_iterations == 0

    @pytest.mark.asyncio
    async def test_user_enters_negative_number(self, mock_console: MagicMock) -> None:
        """Test that user entering negative number stops execution."""
        from conductor.gates.human import MaxIterationsHandler

        handler = MaxIterationsHandler(console=mock_console, skip_gates=False)

        # Mock IntPrompt.ask to return -5 (should be treated as 0)
        with patch("conductor.gates.human.IntPrompt.ask", return_value=-5):
            result = await handler.handle_limit_reached(
                current_iteration=10,
                max_iterations=10,
                agent_history=["agent1", "agent2"],
            )

        assert result.continue_execution is False
        assert result.additional_iterations == 0

    @pytest.mark.asyncio
    async def test_panel_displays_iteration_info(self, mock_console: MagicMock) -> None:
        """Test that panel displays iteration information."""
        from conductor.gates.human import MaxIterationsHandler

        handler = MaxIterationsHandler(console=mock_console, skip_gates=False)

        with (
            patch("conductor.gates.human.IntPrompt.ask", return_value=0),
            patch("conductor.gates.human.Panel") as mock_panel,
        ):
            await handler.handle_limit_reached(
                current_iteration=10,
                max_iterations=10,
                agent_history=["agent1", "agent2", "agent3"],
            )

            # Verify Panel was called with iteration info
            mock_panel.assert_called()
            panel_args = mock_panel.call_args
            panel_content = str(panel_args[0][0])
            assert "10/10" in panel_content or "10" in panel_content

    @pytest.mark.asyncio
    async def test_panel_shows_agent_history(self, mock_console: MagicMock) -> None:
        """Test that panel shows recent agent history."""
        from conductor.gates.human import MaxIterationsHandler

        handler = MaxIterationsHandler(console=mock_console, skip_gates=False)

        with (
            patch("conductor.gates.human.IntPrompt.ask", return_value=0),
            patch("conductor.gates.human.Panel") as mock_panel,
        ):
            await handler.handle_limit_reached(
                current_iteration=5,
                max_iterations=5,
                agent_history=["agent1", "agent2", "agent3", "agent2", "agent3"],
            )

            # Verify Panel was called with agent history
            mock_panel.assert_called()
            panel_args = mock_panel.call_args
            panel_content = str(panel_args[0][0])
            assert "agent" in panel_content.lower()

    @pytest.mark.asyncio
    async def test_detects_potential_loop(self, mock_console: MagicMock) -> None:
        """Test that handler warns about potential loops."""
        from conductor.gates.human import MaxIterationsHandler

        handler = MaxIterationsHandler(console=mock_console, skip_gates=False)

        # Create a repeating pattern that suggests a loop
        with (
            patch("conductor.gates.human.IntPrompt.ask", return_value=0),
            patch("conductor.gates.human.Panel") as mock_panel,
        ):
            await handler.handle_limit_reached(
                current_iteration=6,
                max_iterations=6,
                agent_history=["loop_agent", "loop_agent", "loop_agent"],
            )

            # Verify Panel was called with loop warning
            mock_panel.assert_called()
            panel_args = mock_panel.call_args
            panel_content = str(panel_args[0][0])
            assert "loop" in panel_content.lower()


class TestGatePromptMarkdownRendering:
    """Tests that gate prompts are rendered as Rich Markdown in the terminal."""

    @pytest.mark.asyncio
    async def test_prompt_wrapped_in_rich_markdown(
        self,
        mock_console: MagicMock,
        sample_options: list[GateOption],
    ) -> None:
        """Verify Panel receives a RichMarkdown object, not a bare string."""
        from rich.markdown import Markdown as RichMarkdown

        agent = HumanGateStepDef(
            name="md_gate",
            prompt="## Review\n\n- [plan](./plan.md)\n- **bold** text",
            options=sample_options,
        )
        handler = HumanGateHandler(console=mock_console, skip_gates=False)

        with (
            patch("conductor.gates.human.Prompt.ask", return_value="1"),
            patch("conductor.gates.human.Panel") as mock_panel,
        ):
            await handler.handle_gate(agent, {})

            mock_panel.assert_called()
            rendered = mock_panel.call_args[0][0]
            assert isinstance(rendered, RichMarkdown)
            # Verify the original markdown text is preserved in the markup
            assert "## Review" in rendered.markup
            assert "[plan](./plan.md)" in rendered.markup
            assert "**bold**" in rendered.markup

    @pytest.mark.asyncio
    async def test_skip_gates_auto_selects_without_panel(
        self,
        mock_console: MagicMock,
        sample_options: list[GateOption],
    ) -> None:
        """Verify that skip_gates mode auto-selects without displaying the Panel."""
        agent = HumanGateStepDef(
            name="skip_md_gate",
            prompt="# Auto-review\nPlain text here.",
            options=sample_options,
        )
        handler = HumanGateHandler(console=mock_console, skip_gates=True)

        result = await handler.handle_gate(agent, {})

        # skip_gates auto-selects the first option
        assert result.selected_option == sample_options[0]
        assert result.route == "next_agent"


class TestMultilineAdditionalInput:
    """Multi-line prompt_for input (issue #376).

    ``GateOption.multiline`` is opt-in, so the default single-line path must
    stay byte-identical — that is covered by the untouched tests above.
    """

    @pytest.fixture
    def multiline_agent(self) -> AgentDef:
        """A gate whose only option collects multi-line feedback."""
        return HumanGateStepDef(
            name="review_gate",
            prompt="Review it",
            options=[
                GateOption(
                    label="Approve with feedback",
                    value="approved",
                    route="next_agent",
                    prompt_for="feedback",
                    multiline=True,
                )
            ],
        )

    def test_multiline_defaults_to_false(self) -> None:
        """Existing gates keep single-line behavior without opting in."""
        option = GateOption(label="Approve", value="ok", route="next", prompt_for="why")
        assert option.multiline is False

    @pytest.mark.asyncio
    async def test_sentinel_terminates_and_preserves_internal_newlines(
        self, mock_console: MagicMock, multiline_agent: AgentDef
    ) -> None:
        """A lone '.' ends input; newlines inside the answer survive."""
        handler = HumanGateHandler(console=mock_console, skip_gates=False)

        with (
            patch("conductor.gates.human.Prompt.ask", return_value="1"),
            patch("conductor.gates.human.sys.stdin.isatty", return_value=True),
            patch("builtins.input", side_effect=["line one", "line two", ".", "unreachable"]),
        ):
            result = await handler.handle_gate(multiline_agent, {})

        assert result.additional_input == {"feedback": "line one\nline two"}

    @pytest.mark.asyncio
    async def test_eof_terminates(self, mock_console: MagicMock, multiline_agent: AgentDef) -> None:
        """Ctrl-D (EOFError from input()) ends input without losing content."""
        handler = HumanGateHandler(console=mock_console, skip_gates=False)

        with (
            patch("conductor.gates.human.Prompt.ask", return_value="1"),
            patch("conductor.gates.human.sys.stdin.isatty", return_value=True),
            patch("builtins.input", side_effect=["only line", EOFError()]),
        ):
            result = await handler.handle_gate(multiline_agent, {})

        assert result.additional_input == {"feedback": "only line"}

    @pytest.mark.asyncio
    async def test_immediate_sentinel_yields_empty_string(
        self, mock_console: MagicMock, multiline_agent: AgentDef
    ) -> None:
        """Submitting nothing is allowed and is not an error."""
        handler = HumanGateHandler(console=mock_console, skip_gates=False)

        with (
            patch("conductor.gates.human.Prompt.ask", return_value="1"),
            patch("conductor.gates.human.sys.stdin.isatty", return_value=True),
            patch("builtins.input", side_effect=["."]),
        ):
            result = await handler.handle_gate(multiline_agent, {})

        assert result.additional_input == {"feedback": ""}

    @pytest.mark.asyncio
    async def test_trailing_blank_lines_stripped(
        self, mock_console: MagicMock, multiline_agent: AgentDef
    ) -> None:
        """Blank lines typed before the sentinel are not kept."""
        handler = HumanGateHandler(console=mock_console, skip_gates=False)

        with (
            patch("conductor.gates.human.Prompt.ask", return_value="1"),
            patch("conductor.gates.human.sys.stdin.isatty", return_value=True),
            patch("builtins.input", side_effect=["answer", "", "", "."]),
        ):
            result = await handler.handle_gate(multiline_agent, {})

        assert result.additional_input == {"feedback": "answer"}

    @pytest.mark.asyncio
    async def test_non_tty_falls_back_to_single_line(
        self, mock_console: MagicMock, multiline_agent: AgentDef
    ) -> None:
        """Without a TTY the single-line path is used, unchanged.

        Multi-line editing is meaningless on a pipe, and the single-line
        path's EOFError-on-closed-stdin behavior is what
        ``_handle_gate_with_web`` is built around.
        """
        handler = HumanGateHandler(console=mock_console, skip_gates=False)

        with (
            patch(
                "conductor.gates.human.Prompt.ask",
                side_effect=["1", "piped answer"],
            ) as mock_ask,
            patch("conductor.gates.human.sys.stdin.isatty", return_value=False),
            patch("builtins.input", side_effect=AssertionError("must not read raw stdin")),
        ):
            result = await handler.handle_gate(multiline_agent, {})

        assert result.additional_input == {"feedback": "piped answer"}
        assert mock_ask.call_count == 2


class TestDaemonThreadReader:
    """Abandoned stdin reads must not exhaust the shared executor (issue #376).

    The gate flow cancels the losing CLI arm on every dashboard-answered
    prompt, and a questions node does that once per question.
    """

    @pytest.mark.asyncio
    async def test_cancelled_reads_leave_the_default_executor_usable(self) -> None:
        """A cancelled read must not hold a slot in the shared pool.

        With ``asyncio.to_thread`` the abandoned worker keeps its slot, so
        after enough prompts every unrelated ``to_thread`` in the process
        blocks forever with no error.
        """
        import asyncio
        import threading

        from conductor.gates.human import read_on_daemon_thread

        blocker = threading.Event()
        try:
            for _ in range(12):
                task = asyncio.create_task(read_on_daemon_thread(blocker.wait))
                await asyncio.sleep(0)
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task

            result = await asyncio.wait_for(asyncio.to_thread(lambda: "usable"), timeout=5)
            assert result == "usable"

            leaked = [t for t in threading.enumerate() if t.name == "conductor-gate-stdin"]
            # Daemon threads are abandoned harmlessly; non-daemon ones would
            # hang loop.shutdown_default_executor() at interpreter exit.
            assert leaked
            assert all(t.daemon for t in leaked)
        finally:
            blocker.set()

    @pytest.mark.asyncio
    async def test_exceptions_are_relayed_to_the_awaiter(self) -> None:
        """A blocking read that raises must surface, not hang."""
        import asyncio

        from conductor.gates.human import read_on_daemon_thread

        def _boom() -> str:
            raise EOFError("no stdin")

        with pytest.raises(EOFError, match="no stdin"):
            await asyncio.wait_for(read_on_daemon_thread(_boom), timeout=5)

    @pytest.mark.asyncio
    async def test_returns_the_value(self) -> None:
        """The happy path still returns normally."""
        import asyncio

        from conductor.gates.human import read_on_daemon_thread

        assert await asyncio.wait_for(read_on_daemon_thread(lambda: "ok"), timeout=5) == "ok"


class TestReadMultilineLines:
    """Regression tests for the extracted module-level multi-line reader."""

    def test_read_multiline_lines_preserves_internal_newlines(self) -> None:
        """Extracting the helper must not change behavior or drop newlines."""
        with patch(
            "builtins.input",
            side_effect=["line one", "line two", "line three", "."],
        ):
            result, hit_eof = read_multiline_lines(MagicMock(), sentinel=MULTILINE_SENTINEL)

        assert result == "line one\nline two\nline three"
        assert hit_eof is False

    def test_read_multiline_lines_custom_sentinel(self) -> None:
        """A lone '.' is not a submit under a custom sentinel."""
        with patch("builtins.input", side_effect=[".", "still going", "/send"]):
            result, hit_eof = read_multiline_lines(MagicMock(), sentinel="/send")

        assert result == ".\nstill going"
        assert hit_eof is False

    def test_read_multiline_lines_eof_returns_accumulated(self) -> None:
        """EOF submits accumulated content, not empty."""
        with patch("builtins.input", side_effect=["a", "b", EOFError()]):
            result, hit_eof = read_multiline_lines(MagicMock(), sentinel=MULTILINE_SENTINEL)

        assert result == "a\nb"
        assert hit_eof is True

    def test_read_multiline_lines_reports_eof_on_empty_read(self) -> None:
        """A bare EOF is distinguishable from an empty sentinel submission.

        The dialog gate relies on this to tell a deliberate Ctrl-D (dismiss)
        from a sentinel typed with nothing above it (not a turn).
        """
        with patch("builtins.input", side_effect=EOFError()):
            text, hit_eof = read_multiline_lines(MagicMock(), sentinel=MULTILINE_SENTINEL)
        assert (text, hit_eof) == ("", True)

        with patch("builtins.input", side_effect=["."]):
            text, hit_eof = read_multiline_lines(MagicMock(), sentinel=MULTILINE_SENTINEL)
        assert (text, hit_eof) == ("", False)

    @pytest.mark.parametrize("sentinel", [MULTILINE_SENTINEL, DIALOG_SUBMIT_SENTINEL])
    def test_hint_names_the_sentinel_it_will_accept(self, sentinel: str) -> None:
        """The per-turn hint is where the user learns how to submit.

        Each gate passes its own sentinel, so a hint rendered from anything
        else would tell the user to type a line the reader ignores -- and
        leave them at a prompt that never submits.
        """
        console = MagicMock()
        with patch("builtins.input", side_effect=[sentinel]):
            read_multiline_lines(console, sentinel=sentinel)

        printed = console.print.call_args.args[0].plain
        assert f"'{sentinel}'" in printed, printed

    def test_a_broken_stdin_is_not_read_as_a_dismissal(self) -> None:
        """Only EOFError ends the read; anything else propagates.

        A stdin source raising something the loop swallowed would submit a
        truncated turn as though the user had pressed Ctrl-D, with nothing
        logged. StopIteration is the case that matters: it is what an
        exhausted test double raises, so catching it would also let a double
        read past what it supplied and still pass as a clean submission.
        """
        with (
            patch("builtins.input", side_effect=StopIteration("broken source")),
            pytest.raises(StopIteration),
        ):
            read_multiline_lines(MagicMock(), sentinel=MULTILINE_SENTINEL)

    def test_sentinel_must_be_passed_by_keyword(self) -> None:
        """The sentinel is required, so neither gate can inherit the other's.

        A positional default made ``read_multiline_lines(console)`` silently
        valid, which would truncate a dialog reply at any lone "." with no
        signal at the call site. Pinned because the hazard is re-openable by
        restoring one default and nothing else would fail.
        """
        with pytest.raises(TypeError, match="sentinel"):
            read_multiline_lines(MagicMock())  # ty: ignore[missing-argument]

    @pytest.mark.parametrize("typed", ["/send", " /send", "/send ", "\t/send  "])
    def test_sentinel_tolerates_surrounding_whitespace(self, typed: str) -> None:
        """A stray space around the sentinel still submits.

        Terminals and paste buffers add trailing whitespace routinely, and
        without this the user would sit at a prompt that never submits. The
        trailing ``"unreachable"`` proves the reader stopped at the sentinel
        rather than merely running out of mock values.
        """
        with patch("builtins.input", side_effect=["body", typed, "unreachable"]):
            text, hit_eof = read_multiline_lines(MagicMock(), sentinel="/send")

        assert (text, hit_eof) == ("body", False)

    def test_trailing_whitespace_line_is_kept_verbatim(self) -> None:
        """Trailing *empty* lines are dropped; a whitespace line is content.

        Pins the docstring's distinction: stripping it would eat the closing
        indentation of a pasted code block.
        """
        with patch("builtins.input", side_effect=["a", "", "", "/send"]):
            text, _ = read_multiline_lines(MagicMock(), sentinel="/send")
        assert text == "a"

        with patch("builtins.input", side_effect=["a", "   ", "", "/send"]):
            text, _ = read_multiline_lines(MagicMock(), sentinel="/send")
        assert text == "a\n   "


class TestTimedPrompts:
    """Timed and raced prompts: deadline notice and the cooperative reader (#700)."""

    @staticmethod
    def _prompt(*, timed: bool = True, choices=None, cooperative: bool = True):
        import time as _time

        from conductor.gates.human import GateChoice, GatePrompt, GateTimeout

        return GatePrompt(
            name="review",
            prompt="Approve?",
            choices=choices
            or [
                GateChoice("Approve", "approve"),
                GateChoice("Changes", "changes", prompt_for="feedback"),
            ],
            prompt_id="review:1",
            timeout=(
                GateTimeout(
                    deadline=_time.time() + 300,
                    activation_id="act",
                    description='selects "Approve"',
                    fallback_value="approve",
                    fallback_label="Approve",
                )
                if timed
                else None
            ),
            cooperative_input=cooperative,
        )

    @staticmethod
    def _console():
        import io

        from conductor.console import make_console

        return make_console(file=io.StringIO(), width=200)

    @contextlib.contextmanager
    def _scripted_lines(self, lines: list[str]):
        script = iter(lines)

        def _read_line(cancel, *, stream=None, poll_interval=0.05):
            return next(script)

        with (
            patch("conductor.gates.input.supports_cancellable_input", return_value=True),
            patch("conductor.gates.input.read_line", side_effect=_read_line),
        ):
            yield

    async def test_deadline_and_fallback_are_announced(self) -> None:
        console = self._console()
        handler = HumanGateHandler(console=console)

        with self._scripted_lines(["1"]):
            await handler.prompt(self._prompt())

        out = console.file.getvalue()
        assert 'selects "Approve"' in out
        assert "does not extend the deadline" in out

    async def test_cooperative_selection_rejects_invalid_input(self) -> None:
        console = self._console()
        handler = HumanGateHandler(console=console)

        with self._scripted_lines(["9", " 1 "]):
            response = await handler.prompt(self._prompt())

        assert (response.value, response.resolved_by) == ("approve", "terminal")
        assert "Please select one of the available options" in console.file.getvalue()

    async def test_cooperative_single_line_feedback(self) -> None:
        console = self._console()
        handler = HumanGateHandler(console=console)

        with self._scripted_lines(["2", "needs tests"]):
            response = await handler.prompt(self._prompt())

        assert response.additional_input == {"feedback": "needs tests"}
        assert "deadline still applies" in console.file.getvalue()

    async def test_cooperative_multiline_feedback_keeps_the_sentinel(self) -> None:
        from conductor.gates.human import GateChoice

        choices = [GateChoice("Changes", "changes", prompt_for="feedback", multiline=True)]
        handler = HumanGateHandler(console=self._console())

        with (
            self._scripted_lines(["1", "line one", "  line two", MULTILINE_SENTINEL]),
            patch("conductor.gates.human.sys.stdin.isatty", return_value=True),
        ):
            response = await handler.prompt(self._prompt(choices=choices))

        assert response.additional_input == {"feedback": "line one\n  line two"}

    async def test_markup_like_field_name_is_literal(self) -> None:
        from conductor.gates.human import GateChoice

        choices = [GateChoice("[bold]Pick[/bold]", "x", prompt_for="[/etc/x]")]
        console = self._console()
        handler = HumanGateHandler(console=console)

        with self._scripted_lines(["1", "ok"]):
            response = await handler.prompt(self._prompt(choices=choices, timed=False))

        assert response.additional_input == {"[/etc/x]": "ok"}
        out = console.file.getvalue()
        assert "[/etc/x]" in out
        assert "[bold]Pick[/bold]" in out

    async def test_untimed_noncooperative_prompt_keeps_prompt_ask(
        self, mock_console: MagicMock
    ) -> None:
        handler = HumanGateHandler(console=mock_console)

        with patch("conductor.gates.human.Prompt.ask", return_value="1") as ask:
            response = await handler.prompt(self._prompt(timed=False, cooperative=False))

        assert response.value == "approve"
        ask.assert_called_once()

    async def test_auto_select_under_skip_gates(self, mock_console: MagicMock) -> None:
        from conductor.gates.human import GatePrompt

        handler = HumanGateHandler(console=mock_console, skip_gates=True)
        prompt = GatePrompt(
            name="g",
            prompt="p",
            choices=self._prompt().choices,
            auto_select="approve",
        )

        response = handler.auto_select_response(prompt)

        assert (response.value, response.resolved_by) == ("approve", "skip_gates")

    async def test_daemon_reader_with_cancel_event_is_joined_on_cancel(self) -> None:
        import asyncio
        import threading

        from conductor.gates.human import read_on_daemon_thread

        cancel = threading.Event()
        exited = threading.Event()

        def _cooperative() -> str:
            while not cancel.is_set():
                cancel.wait(0.01)
            exited.set()
            raise RuntimeError("cancelled")

        task = asyncio.create_task(read_on_daemon_thread(_cooperative, cancel_event=cancel))
        await asyncio.sleep(0.05)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        assert cancel.is_set()
        assert exited.is_set()

    def test_format_remaining(self) -> None:
        from conductor.gates.human import format_deadline, format_remaining

        assert format_remaining(0) == "0s"
        assert format_remaining(59.2) == "1m 00s"
        assert format_remaining(3725) == "1h 02m"
        assert format_deadline(10**20, now=0) == "at an unrepresentable time"
