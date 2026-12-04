"""Semantic output validator for the ``validator:`` agent block (issue #220).

After a provider-backed agent completes, :class:`OutputValidator` runs a
**second LLM call** that grades the primary output against a user-defined
rubric (``validator.criteria``). It returns a structured
:class:`ValidationOutcome` describing whether the output passed and, if not,
the concrete issues to fix.

This module is deliberately side-effect free: it does not emit workflow
events or record usage. It returns the raw :class:`AgentOutput` from the
validator call so the engine helper can attribute token cost to a separate
``"<agent> (validator)"`` usage row and emit the ``agent_validator_start`` /
``agent_validator_complete`` / ``agent_validation_failed`` events.

The validator runs as a synthetic agent through the provider's normal
``execute()`` path (with an ``output:`` schema of
``{"passed": bool, "issues": [str]}`` and no tools). Unlike
``execute_dialog_turn`` this yields a full ``AgentOutput`` with token
counts and works on every provider that implements ``execute`` — including
the experimental ``claude-agent-sdk`` provider.

Validation is **fail-open**: if the validator call raises or returns
unparseable output, the outcome is treated as a pass (with a logged
warning) so a flaky grader never blocks an otherwise-valid workflow.
"""

from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from conductor.config.schema import AgentDef, OutputField
from conductor.exceptions import ConfigurationError
from conductor.execution import AgentResult, AgentSpec, LocalRunnerBackend
from conductor.execution.types import LocalWorkspaceBinding
from conductor.executor.agent import AgentExecutor

if TYPE_CHECKING:
    from collections.abc import Callable

    from conductor.execution import AgentSpec, RunnerBackend, WorkspaceLease
    from conductor.execution.backend import AgentValidationCycle
    from conductor.providers.base import AgentOutput, AgentProvider

logger = logging.getLogger(__name__)

# Validator output schema injected on the synthetic agent so providers that
# build schema hints from ``agent.output`` steer the model toward the right
# JSON shape and run their JSON-recovery loop on the response.
_VALIDATOR_OUTPUT_SCHEMA: dict[str, OutputField] = {
    "passed": OutputField(type="boolean"),
    "issues": OutputField(type="array", items=OutputField(type="string")),
}

VALIDATOR_SYSTEM_PROMPT = """\
You are an output validator. Your job is to decide whether an agent's output \
satisfies a set of acceptance criteria defined by the workflow author. You are \
a strict but fair grader — do not invent requirements beyond the criteria, but \
do not pass output that fails any of them.

--- CRITERIA ---
{criteria}
--- END CRITERIA ---

Examine the agent's task and its output, then decide whether the output fully \
satisfies every point in the criteria.

You MUST respond with ONLY a JSON object (no markdown, no prose, no code fences):
{{"passed": true_or_false, "issues": ["specific actionable problem", ...]}}

- "passed" is true only if the output satisfies ALL of the criteria.
- "issues" is a list of concrete, actionable problems to fix; it must be empty \
when "passed" is true and non-empty when "passed" is false. Each issue should \
tell the agent exactly what to change.
"""

VALIDATOR_USER_PROMPT = """\
Agent name: {agent_name}

--- AGENT TASK (the prompt the agent was given) ---
{primary_prompt}
--- END AGENT TASK ---

--- AGENT OUTPUT (validate this) ---
{primary_output}
--- END AGENT OUTPUT ---
"""

# Sentinel appended when the primary prompt/output is truncated to fit the
# validator prompt. Signals to the grader that it is seeing partial data.
_TRUNCATION_MARKER = "\n…[truncated]"

# Character budgets for the embedded primary prompt and output. Generous
# enough for typical reviews while bounding validator prompt size/cost.
_PROMPT_LIMIT = 6000
_OUTPUT_LIMIT = 8000


def _truncate(text: str, limit: int) -> str:
    """Truncate ``text`` to ``limit`` chars, appending a marker if cut."""
    if len(text) <= limit:
        return text
    headroom = len(_TRUNCATION_MARKER)
    return text[: max(0, limit - headroom)] + _TRUNCATION_MARKER


@dataclass
class ValidationOutcome:
    """Result of a single output-validation call.

    Invariants (enforced in :meth:`__post_init__`): a passing or fail-open
    outcome never carries issues, and ``errored`` implies ``passed`` (fail-open
    never reports a failure). This keeps illegal/contradictory states — e.g.
    ``passed=True`` alongside a non-empty ``issues`` list — unrepresentable, so
    downstream consumers (the dashboard verdict + issue list) can't disagree.

    Attributes:
        passed: Whether the primary output satisfied the criteria. Defaults
            to ``True`` on validator error/parse failure (fail-open).
        issues: Concrete, actionable problems reported by the validator.
            Always empty when ``passed`` is ``True``.
        output: The raw :class:`AgentOutput` from the validator call, used by
            the engine to attribute usage/cost. ``None`` when the validator
            call raised before producing output.
        errored: ``True`` when the validator failed open due to an exception
            or unparseable response (as opposed to a genuine pass). Implies
            ``passed`` is ``True``.
    """

    passed: bool
    issues: list[str] = field(default_factory=list)
    output: AgentOutput | None = None
    errored: bool = False

    def __post_init__(self) -> None:
        """Normalise to the documented invariants (passed/errored ⇒ no issues)."""
        if self.errored:
            self.passed = True
        if self.passed:
            self.issues = []


class ValidatorInterrupted(Exception):
    """A soft interrupt stopped grading or correction before it returned output."""


class OutputValidator:
    """Runs a second LLM call to grade an agent's output against a rubric."""

    async def validate(
        self,
        agent: AgentDef,
        primary_prompt: str,
        primary_output: dict[str, Any],
        provider: AgentProvider | None,
        interrupt_signal: asyncio.Event | None = None,
        *,
        execution_backend: RunnerBackend | None = None,
        workspace_lease: WorkspaceLease | None = None,
        spec_factory: Callable[[AgentDef, str], AgentSpec] | None = None,
        on_dispatch: Callable[[], None] | None = None,
        managed_binding: LocalWorkspaceBinding | None = None,
        validation_cycle: AgentValidationCycle | None = None,
    ) -> ValidationOutcome:
        """Validate ``primary_output`` against ``agent.validator.criteria``.

        Args:
            agent: The primary agent definition (must have ``validator`` set).
            primary_prompt: The primary agent's rendered prompt (plain text).
            primary_output: The primary agent's output content.
            provider: Provider used for the validator LLM call (the primary
                agent's provider).
            interrupt_signal: Optional event forwarded to the provider so an
                Esc/Ctrl+G interrupt cancels an in-flight grading call.

        Returns:
            A :class:`ValidationOutcome`. Always fail-open on error.
        """
        if agent.validator is None:  # defensive; callers guard on this
            return ValidationOutcome(passed=True)
        if provider is None and (execution_backend is None or spec_factory is None):
            raise ConfigurationError("Validator requires a provider or a remote spec factory.")

        try:
            # ``ensure_ascii=False`` keeps non-ASCII text literal so the fixed
            # ``_OUTPUT_LIMIT`` budget is measured in real characters for every
            # language — with the default ``ensure_ascii=True`` each Cyrillic /
            # CJK code point inflates to 6 (and emoji to 12) ``\uXXXX`` chars
            # before truncation, shrinking the effective budget ~6x and letting
            # the cut land inside an escape sequence (issue #356).
            output_str = json.dumps(primary_output, indent=2, default=str, ensure_ascii=False)
        except (TypeError, ValueError):
            output_str = str(primary_output)

        validator_agent = self._build_validator_agent(agent)
        rendered_prompt = VALIDATOR_USER_PROMPT.format(
            agent_name=agent.name,
            primary_prompt=_truncate(primary_prompt, _PROMPT_LIMIT),
            primary_output=_truncate(output_str, _OUTPUT_LIMIT),
        )

        try:
            if managed_binding is not None:
                if (
                    not isinstance(execution_backend, LocalRunnerBackend)
                    or workspace_lease is None
                    or execution_backend.local_workspace_binding(workspace_lease)
                    is not managed_binding
                ):
                    raise ConfigurationError("Managed grader requires its original prepared lease.")
                assert provider is not None
                local_output: AgentOutput | None = None

                async def execute_local() -> AgentResult:
                    nonlocal local_output
                    local_output = await provider.execute(
                        agent=validator_agent,
                        context={},
                        rendered_prompt=rendered_prompt,
                        tools=[],
                        interrupt_signal=interrupt_signal,
                        suppress_mcp_servers=True,
                        managed_workspace=managed_binding.runtime_context,
                    )
                    return AgentResult(content=local_output.content)

                await execution_backend.run_agent(
                    AgentSpec(
                        name=validator_agent.name,
                        execution_id=validator_agent.name,
                        model_provider=agent.provider or "",
                        model=validator_agent.model,
                        rendered_prompt=rendered_prompt,
                    ),
                    workspace_lease,
                    execute_local=execute_local,
                    interrupt_signal=interrupt_signal,
                    on_dispatch=on_dispatch,
                )
                assert local_output is not None
                output = local_output
            elif execution_backend is not None and spec_factory is not None:
                spec = spec_factory(validator_agent, rendered_prompt)
                dispatch = (
                    validation_cycle.run_agent
                    if validation_cycle is not None
                    else execution_backend.run_agent
                )
                result = await dispatch(
                    spec,
                    workspace_lease,
                    on_event=None,
                    interrupt_signal=interrupt_signal,
                    on_dispatch=on_dispatch,
                )
                output = AgentExecutor.output_from_realm_result(result)
            else:
                assert provider is not None
                output = await provider.execute(
                    agent=validator_agent,
                    context={},
                    rendered_prompt=rendered_prompt,
                    tools=[],
                    interrupt_signal=interrupt_signal,
                    # An authored tools: [] alone does not suppress workflow MCP.
                    suppress_mcp_servers=True,
                )
        except asyncio.CancelledError:
            # Interrupt / cancellation must propagate — never silently pass.
            raise
        except Exception as exc:
            logger.warning(
                "Validator call failed for agent '%s'; treating as pass (%s: %s)",
                agent.name,
                type(exc).__name__,
                exc,
            )
            logger.debug("Validator call traceback for agent '%s'", agent.name, exc_info=True)
            return ValidationOutcome(passed=True, errored=True)

        if output.partial and not output.content:
            raise ValidatorInterrupted

        passed, issues, parse_ok = self._parse(output.content)
        return ValidationOutcome(
            passed=passed,
            issues=issues,
            output=output,
            errored=not parse_ok,
        )

    def _build_validator_agent(self, agent: AgentDef) -> AgentDef:
        """Construct the synthetic agent used for the validator call.

        Inherits the primary agent's model unless ``validator.model`` is set.
        Carries the validator rubric as its system prompt, a fixed
        ``{passed, issues}`` output schema, and no tools.
        """
        assert agent.validator is not None
        model = agent.validator.model or agent.model
        return AgentDef(
            name=f"{agent.name} (validator)",
            model=model,
            prompt="",
            system_prompt=VALIDATOR_SYSTEM_PROMPT.format(criteria=agent.validator.criteria),
            tools=[],
            output=_VALIDATOR_OUTPUT_SCHEMA,
            working_dir=agent.working_dir,
            # Deliberately NOT inherited, unlike working_dir. This grader
            # runs with ``tools=[]``, which yields at most the ``Skill``
            # loader and never Read/Edit/Bash -- so the filesystem half of
            # settings_dir has no file tool to widen, and grading an output
            # against a rubric needs no skills. Inheriting it would hand the
            # grader a tree it has no way to use: a wider grant than the run
            # needs.
            #
            # (Not "no skill can be invoked": with a settings tier enabled the
            # grader does hold the ``Skill`` tool, since
            # ``_resolve_tool_config`` grants it back for ``tools: []``.)
            #
            # Built field by field rather than by ``model_copy`` for the same
            # reason: a copy would also carry ``validator`` (making the grader
            # validate itself), ``session_key`` (two sessions appending to one
            # transcript, which config/validator.py refuses for concurrent
            # executions) and ``routes``. Add new fields here explicitly.
            settings_dir=None,
            # fusion_tier / auto_tier are not inherited either: validator.model
            # may name a model the preference cannot apply to, so the grader
            # is an auxiliary session that takes only the runtime defaults.
        )

    def _parse(self, content: Any) -> tuple[bool, list[str], bool]:
        """Parse validator output content into ``(passed, issues, parse_ok)``.

        Fail-open: any content that does not clearly express ``passed: false``
        is treated as a pass. ``parse_ok`` is ``False`` when the content was
        not a usable dict, lacked a ``passed`` field, or carried a ``passed``
        value that was not a recognisable boolean (so the engine flags the
        fall-back to pass via ``errored``).
        """
        if not isinstance(content, dict):
            logger.warning("Validator returned non-dict content; treating as pass: %r", content)
            return True, [], False

        if "passed" not in content:
            logger.warning("Validator response missing 'passed'; treating as pass: %r", content)
            return True, [], False

        # Interpret ``passed`` explicitly. The validator call bypasses
        # ``executor.execute``'s output coercion, so a model may emit the
        # value as a JSON string (e.g. ``"false"``) — and ``bool("false")``
        # is ``True``, which would silently turn a genuine failure into a
        # pass. Accept real booleans and the literal strings "true"/"false";
        # route anything else to the fail-open ``errored`` path so it is
        # visible rather than a silent affirmative.
        raw_passed = content.get("passed")
        if isinstance(raw_passed, bool):
            passed = raw_passed
        elif isinstance(raw_passed, str) and raw_passed.strip().lower() in {"true", "false"}:
            passed = raw_passed.strip().lower() == "true"
        else:
            logger.warning(
                "Validator 'passed' was not a recognised boolean (%r); treating as pass",
                raw_passed,
            )
            return True, [], False

        raw_issues = content.get("issues") or []
        if isinstance(raw_issues, str):
            issues = [raw_issues]
        elif isinstance(raw_issues, list):
            issues = [str(i) for i in raw_issues]
        else:
            issues = [str(raw_issues)]

        return passed, issues, True
