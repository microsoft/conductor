"""Workflow context management for Conductor.

This module provides the WorkflowContext class for managing workflow state,
including inputs, agent outputs, and execution history.
"""

from __future__ import annotations

import copy
import json
import logging
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Literal

from conductor.exceptions import normalize_failure_kind

if TYPE_CHECKING:
    from collections.abc import Iterable

    from conductor.providers.base import AgentProvider

logger = logging.getLogger(__name__)

# Token estimation constants
# Average characters per token (conservative estimate)
CHARS_PER_TOKEN = 4

# Agent types whose templates are rendered locally (not sent to an LLM).
# For these, ``workflow.input`` is always made available regardless of context
# mode, because workflow inputs are the workflow's external interface — set
# once at startup and present for the lifetime of the run. Per-step agent
# outputs remain explicitly declared in ``input:`` for traceability, even for
# local renders. ``mcp`` joins set/script/wait/workflow because the static
# validator's explicit-mode warning exclusion covers mcp arguments
# (``workflow.input.*`` references pass validation), so the runtime context
# must make those references renderable in every mode — a reference that
# passes ``conductor validate`` must render at ``conductor run``. ``decision``
# renders its context and questions locally too; only the rendered result
# reaches the decision model.
_LOCAL_RENDER_AGENT_TYPES = frozenset({"script", "set", "wait", "workflow", "mcp", "decision"})

# Keys of a stored agent failure (``<agent>.error``).
AGENT_ERROR_FIELDS = ("kind", "message")


def estimate_tokens(text: str) -> int:
    """Estimate the number of tokens in a text string.

    Uses a simple character-based estimate. For more accurate token
    counting, use tiktoken or the provider's tokenizer.

    Args:
        text: The text to estimate tokens for.

    Returns:
        Estimated number of tokens.
    """
    return len(text) // CHARS_PER_TOKEN


def estimate_dict_tokens(data: dict[str, Any]) -> int:
    """Estimate the number of tokens in a dictionary (serialized as JSON).

    Args:
        data: The dictionary to estimate tokens for.

    Returns:
        Estimated number of tokens.
    """
    import json

    try:
        text = json.dumps(data)
        return estimate_tokens(text)
    except (TypeError, ValueError):
        # If we can't serialize, estimate from string representation
        return estimate_tokens(str(data))


@dataclass
class WorkflowContext:
    """Manages workflow execution state and context accumulation.

    The WorkflowContext stores all state needed during workflow execution:
    - workflow_inputs: Initial inputs provided when starting the workflow
    - agent_outputs: Outputs from each executed agent
    - current_iteration: Counter for iteration limit enforcement
    - execution_history: Ordered list of executed agent names

    Context modes:
    - accumulate: All prior agent outputs are available to subsequent agents
    - last_only: Only the most recent agent's output is available
    - explicit: Only inputs explicitly declared in the agent's input list are available

    Example:
        >>> ctx = WorkflowContext()
        >>> ctx.set_workflow_inputs({"question": "What is Python?"})
        >>> ctx.store("answerer", {"answer": "A programming language"})
        >>> agent_ctx = ctx.build_for_agent("checker", ["answerer.output"], "accumulate")
        >>> agent_ctx["answerer"]["output"]["answer"]
        'A programming language'
    """

    workflow_inputs: dict[str, Any] = field(default_factory=dict)
    """Inputs provided at workflow start."""

    workflow_dir: str = ""
    """Directory containing the workflow YAML file (resolved absolute path).
    Available in templates as ``{{ workflow.dir }}``."""

    workflow_file: str = ""
    """Absolute path to the workflow YAML file.
    Available in templates as ``{{ workflow.file }}``."""

    workflow_name: str = ""
    """Name of the workflow from the YAML config.
    Available in templates as ``{{ workflow.name }}``."""

    agent_outputs: dict[str, dict[str, Any]] = field(default_factory=dict)
    """Outputs from executed agents, keyed by agent name."""

    agent_errors: dict[str, dict[str, Any]] = field(default_factory=dict)
    """Latest handled failure of each ``on_failure`` source, keyed by agent name.

    Each value is ``{"kind": ..., "message": ...}``. An agent has either an
    output or an error, never both: a later success clears its error and a
    failure removes its stale output.
    """

    error_sources: frozenset[str] = frozenset()
    """Agents declaring ``on_failure``, bound from configuration (not serialized).

    For these agents an explicit ``input: a.error[...]`` names the failure
    namespace; for every other agent it keeps its shorthand meaning,
    ``a.output.error``.
    """

    group_names: frozenset[str] | None = field(default=None, kw_only=True)
    """Parallel and for-each groups, bound from configuration (not serialized).

    ``None`` means never bound, as in a context used without an engine; see
    :meth:`is_group_output`.
    """

    current_iteration: int = 0
    """Current execution iteration count."""

    execution_history: list[str] = field(default_factory=list)
    """Ordered list of executed agent names."""

    user_guidance: list[str] = field(default_factory=list)
    """Accumulated user guidance from interrupts."""

    generation: int = 1
    """Generation of a continue-as-new run, starting at 1.

    Available in templates as ``{{ workflow.generation }}``.
    """

    original_inputs: dict[str, Any] | None = None
    """Default-applied inputs of the first generation, or ``None``.

    Set only for workflows that route to ``$continue``: each new generation's
    inputs are a deep copy of these overlaid with the selected route's carries.
    Treat as immutable; :meth:`for_next_generation` copies it.
    """

    def set_original_inputs(self, inputs: dict[str, Any]) -> None:
        """Record the run's original, default-applied inputs (deep-copied).

        Args:
            inputs: The first generation's merged inputs.
        """
        self.original_inputs = copy.deepcopy(inputs)

    def next_generation_inputs(self, carried: dict[str, Any] | None) -> dict[str, Any]:
        """Build the next generation's inputs from the original inputs and carries.

        The base is the run's original inputs, not the completed generation's
        inputs, so a value carried once does not persist unless carried again.

        Args:
            carried: Rendered ``with:`` values of the selected ``$continue`` route.

        Returns:
            A new inputs mapping.
        """
        base = copy.deepcopy(
            self.original_inputs if self.original_inputs is not None else self.workflow_inputs
        )
        base.update(copy.deepcopy(carried or {}))
        return base

    def for_next_generation(self, inputs: dict[str, Any]) -> WorkflowContext:
        """Return a fresh context for the next generation of this run.

        Preserves workflow path/name metadata and the original inputs; drops
        outputs, history, counters, and applied guidance.

        Args:
            inputs: The next generation's workflow inputs.

        Returns:
            A new ``WorkflowContext`` with ``generation`` incremented.
        """
        ctx = WorkflowContext(
            workflow_dir=self.workflow_dir,
            workflow_file=self.workflow_file,
            workflow_name=self.workflow_name,
            generation=self.generation + 1,
            original_inputs=copy.deepcopy(self.original_inputs),
            error_sources=self.error_sources,
            group_names=self.group_names,
        )
        ctx.set_workflow_inputs(copy.deepcopy(inputs))
        return ctx

    def add_guidance(self, text: str) -> None:
        """Append a user guidance entry.

        Args:
            text: Guidance text provided by the user during an interrupt.
        """
        self.user_guidance.append(text)

    def get_guidance_prompt_section(self) -> str | None:
        """Format accumulated guidance as a prompt section.

        Returns:
            Formatted ``[User Guidance]`` section string, or ``None`` if no
            guidance has been provided.
        """
        if not self.user_guidance:
            return None
        entries = "\n".join(f"- {g}" for g in self.user_guidance)
        return (
            "\n\n[User Guidance]\n"
            "The following guidance was provided by the user during workflow execution. "
            "Incorporate this guidance into your response:\n"
            f"{entries}"
        )

    def set_workflow_inputs(self, inputs: dict[str, Any]) -> None:
        """Store workflow-level inputs.

        Args:
            inputs: Dictionary of input values provided at workflow start.
        """
        self.workflow_inputs = inputs.copy()

    def store(self, agent_name: str, output: Any) -> None:
        """Store an agent's output in context.

        This method updates the agent_outputs dictionary, appends the agent
        to execution_history, and increments the iteration counter.

        Args:
            agent_name: The name of the agent whose output is being stored.
            output: The structured output from the agent. Usually a dict (the
                shape returned by LLM agents, script agents, gates, parallel
                groups, etc.), but ``set`` steps with a single ``value:`` can
                store a scalar, list, or any JSON-safe value directly.
        """
        self.agent_outputs[agent_name] = output
        self.agent_errors.pop(agent_name, None)
        self.execution_history.append(agent_name)
        self.current_iteration += 1

    def store_failure(self, agent_name: str, kind: str, message: str) -> None:
        """Record a handled agent failure in place of an output.

        Removes any stale output from an earlier visit, so later steps never
        mistake a failed visit for a successful one, and counts the visit in
        ``execution_history`` and ``current_iteration`` exactly like
        :meth:`store`.

        Args:
            agent_name: The agent that failed.
            kind: The failure classification.
            message: The bounded, redacted failure message.
        """
        self.agent_outputs.pop(agent_name, None)
        self.agent_errors[agent_name] = {"kind": kind, "message": message}
        self.execution_history.append(agent_name)
        self.current_iteration += 1

    def bind_error_sources(self, names: Iterable[str]) -> None:
        """Bind the agents whose ``.error`` input references name a failure.

        Args:
            names: Agents declaring ``on_failure`` in the active configuration.
        """
        self.error_sources = frozenset(names)

    def bind_group_names(self, names: Iterable[str]) -> None:
        """Bind the steps whose output is a parallel or for-each group output.

        Args:
            names: Parallel and for-each groups in the active configuration.
        """
        self.group_names = frozenset(names)

    def is_group_output(self, name: str) -> bool:
        """Return whether a step's stored output is a group output.

        A group's output is exposed as stored (``group.outputs``, ``group.errors``);
        every other output is wrapped as ``step.output``. Bound group names decide,
        an empty set included. Only a context without them checks the output's keys.

        Args:
            name: Name of the step or group.
        """
        if self.group_names is not None:
            return name in self.group_names
        output = self.agent_outputs.get(name)
        return isinstance(output, dict) and "outputs" in output and "errors" in output

    def build_for_agent(
        self,
        agent_name: str,
        inputs: list[str],
        mode: str = "accumulate",
        agent_type: str | None = None,
    ) -> dict[str, Any]:
        """Build context dict for a specific agent based on its input declarations.

        The context includes:
        - workflow: Contains workflow-level inputs under workflow.input
        - context: Metadata about execution (iteration, history)
        - Agent outputs: Based on the accumulation mode

        Args:
            agent_name: Name of the agent needing context.
            inputs: List of input references (e.g., ['workflow.input.goal', 'planner.output']).
            mode: Context mode - accumulate, last_only, or explicit.
            agent_type: The agent's ``type`` field (e.g., ``"agent"``, ``"script"``,
                ``"workflow"``, ``"human_gate"``). When the type is in
                ``_LOCAL_RENDER_AGENT_TYPES``, ``workflow.input`` is always
                populated even in explicit mode — see the constant's docstring
                for rationale. Outputs from prior agents remain governed by
                ``mode`` regardless of agent type.

        Returns:
            Dict with 'workflow', agent outputs, and 'context' metadata.

        Raises:
            KeyError: If explicit mode is used and a required (non-optional) input is missing.
        """
        # Build workflow metadata available in all modes
        workflow_meta: dict[str, Any] = {}
        if self.workflow_dir:
            workflow_meta["dir"] = self.workflow_dir
        if self.workflow_file:
            workflow_meta["file"] = self.workflow_file
        if self.workflow_name:
            workflow_meta["name"] = self.workflow_name
        workflow_meta["generation"] = self.generation

        # For explicit mode, start with empty workflow inputs
        # For other modes, include all workflow inputs
        if mode == "explicit":
            # Local-render agents (script, sub-workflow) always see the full
            # workflow.input — see _LOCAL_RENDER_AGENT_TYPES for rationale.
            initial_workflow_inputs: dict[str, Any] = (
                self.workflow_inputs.copy() if agent_type in _LOCAL_RENDER_AGENT_TYPES else {}
            )
            ctx: dict[str, Any] = {
                "workflow": {"input": initial_workflow_inputs, **workflow_meta},
                "context": {
                    "iteration": self.current_iteration,
                    "history": self.execution_history.copy(),
                },
            }
            # Only declared inputs - parse input references
            for input_ref in inputs:
                self._add_explicit_input(ctx, input_ref)
        else:
            ctx = {
                "workflow": {"input": self.workflow_inputs.copy(), **workflow_meta},
                "context": {
                    "iteration": self.current_iteration,
                    "history": self.execution_history.copy(),
                },
            }

            if mode == "accumulate":
                # All prior agent outputs available
                for agent, output in self.agent_outputs.items():
                    if self.is_group_output(agent):
                        # Parallel groups store their structure directly
                        ctx[agent] = output
                    else:
                        # Regular agents wrap output in {"output": ...}
                        ctx[agent] = {"output": output}
                # Failed on_failure sources expose only {"error": ...}.
                for agent, error in self.agent_errors.items():
                    ctx[agent] = {"error": copy.deepcopy(error)}

            elif mode == "last_only" and self.execution_history:
                # Only the most recent agent's output (or handled failure)
                last_agent = self.execution_history[-1]
                if last_agent in self.agent_errors and last_agent not in self.agent_outputs:
                    ctx[last_agent] = {"error": copy.deepcopy(self.agent_errors[last_agent])}
                    return ctx
                last_output = self.agent_outputs.get(last_agent, {})

                if self.is_group_output(last_agent):
                    ctx[last_agent] = last_output
                else:
                    ctx[last_agent] = {"output": last_output}

        return ctx

    def _add_explicit_input(self, ctx: dict[str, Any], input_ref: str) -> None:
        """Add an explicit input reference to the context.

        Handles optional dependencies with '?' suffix - missing optional
        dependencies are silently skipped instead of raising errors.

        Input reference formats:
        - workflow.input.param_name - References a workflow input
        - agent_name.output - References an agent's entire output
        - agent_name.output.field[.subfield...] - Nested output projection
        - agent_name.field[.subfield...] - Shorthand nested projection
        - parallel_group.outputs - References all parallel group outputs
        - parallel_group.outputs.agent_name - References a specific parallel agent's output
        - parallel_group.outputs.agent_name.field - Specific field from parallel agent
        - parallel_group.errors - References all parallel group errors
        - agent_name.error[.kind|.message] - A handled failure of an agent
          declaring ``on_failure`` (for other agents, shorthand for
          ``agent_name.output.error``)
        - Any reference with '?' suffix - Optional dependency

        Args:
            ctx: The context dictionary to update.
            input_ref: The input reference string.

        Raises:
            KeyError: If a required (non-optional) input is not found.
        """
        # Check for optional suffix
        is_optional = input_ref.endswith("?")
        ref = input_ref.rstrip("?")

        parts = ref.split(".")

        if len(parts) < 2:
            if not is_optional:
                raise KeyError(f"Invalid input reference format: {input_ref}")
            return

        if parts[0] == "workflow":
            # workflow.input.param_name format
            if len(parts) >= 3 and parts[1] == "input":
                param_name = parts[2]
                # Ensure workflow.input exists in ctx
                if "workflow" not in ctx:
                    ctx["workflow"] = {"input": {}}
                elif "input" not in ctx["workflow"]:
                    ctx["workflow"]["input"] = {}

                if param_name in self.workflow_inputs:
                    ctx["workflow"]["input"][param_name] = self.workflow_inputs[param_name]
                elif is_optional:
                    # Set optional inputs to None so templates can check them
                    ctx["workflow"]["input"][param_name] = None
                else:
                    raise KeyError(f"Missing required workflow input: {param_name}")
        else:
            # Could be agent_name.output or parallel_group.outputs
            entity_name = parts[0]

            if entity_name in self.error_sources and parts[1] == "error":
                self._add_error_input(ctx, entity_name, parts[2:], is_optional)
            elif entity_name in self.agent_outputs:
                if self.is_group_output(entity_name):
                    # Handle parallel group references
                    self._add_parallel_group_input(ctx, entity_name, parts[1:], is_optional)
                else:
                    # Handle regular agent references
                    self._add_agent_input(ctx, entity_name, parts[1:], is_optional)
            elif not is_optional:
                raise KeyError(f"Missing required agent output: {entity_name}")

    def _add_error_input(
        self, ctx: dict[str, Any], agent_name: str, fields: list[str], is_optional: bool
    ) -> None:
        """Add an ``agent.error[.kind|.message]`` reference to context.

        Args:
            ctx: The context dictionary to update.
            agent_name: The ``on_failure`` source.
            fields: Remaining path after ``error`` (empty, or one error field).
            is_optional: Whether this is an optional reference.

        Raises:
            KeyError: If the field is not an error field, or the agent has no
                recorded failure and the reference is not optional.
        """
        if len(fields) > 1 or (fields and fields[0] not in AGENT_ERROR_FIELDS):
            raise KeyError(
                f"Invalid error reference '{agent_name}.error.{'.'.join(fields)}': "
                f"a failure exposes only {', '.join(AGENT_ERROR_FIELDS)}"
            )
        error = self.agent_errors.get(agent_name)
        if error is None:
            if is_optional:
                return
            raise KeyError(f"Missing required agent error: '{agent_name}' has no handled failure")
        entry = ctx.setdefault(agent_name, {})
        if not fields:
            entry["error"] = copy.deepcopy(error)
            return
        target = entry.setdefault("error", {})
        if fields[0] in error:
            target[fields[0]] = copy.deepcopy(error[fields[0]])
        elif not is_optional:
            raise KeyError(f"Missing error field '{fields[0]}' for agent '{agent_name}'")

    def _add_agent_input(
        self, ctx: dict[str, Any], agent_name: str, remaining_parts: list[str], is_optional: bool
    ) -> None:
        """Add a regular agent output reference to context.

        Supported behaviors:
        - ``agent_name`` or ``agent_name.output`` copies the full output.
        - ``agent_name.output.field[.subfield...]`` projects nested fields.
        - ``agent_name.field[.subfield...]`` projects the same nested fields via shorthand.
        - Optional refs (``?``) skip missing leaves/intermediate paths.
        - Projected leaves are deep-copied to avoid mutation aliasing.

        Args:
            ctx: The context dictionary to update.
            agent_name: The name of the agent.
            remaining_parts: The remaining path parts after agent name.
            is_optional: Whether this is an optional reference.

        Raises:
            KeyError: If a required field is missing.
        """
        agent_output = self.agent_outputs[agent_name]
        is_dict_output = isinstance(agent_output, dict)

        # Seed ctx[agent_name] so optional-skip returns still leave a stub entry.
        # Initialise ``output`` to an empty dict for dict-shaped outputs (so
        # subsequent field-writes have somewhere to land) or to ``None`` for
        # scalar/list outputs (which are assigned whole below).
        if agent_name not in ctx:
            ctx[agent_name] = {"output": {} if is_dict_output else None}
        elif "output" not in ctx[agent_name]:
            ctx[agent_name]["output"] = {} if is_dict_output else None

        if not remaining_parts or remaining_parts == ["output"]:
            # agent_name or agent_name.output — copy entire output
            ctx[agent_name]["output"] = (
                copy.deepcopy(agent_output) if is_dict_output else (copy.copy(agent_output))
            )
        else:
            # Resolve field path:
            #   agent_name.output.field[.subfield...] → path = [field, subfield, ...]
            #   agent_name.field[.subfield...]        → path = [field, subfield, ...]  (shorthand)
            path = remaining_parts[1:] if remaining_parts[0] == "output" else remaining_parts

            if not is_dict_output:
                if not is_optional:
                    raise KeyError(
                        f"Cannot access field '{path[0]}' on agent '{agent_name}': "
                        f"its output is a {type(agent_output).__name__}, not a dict"
                    )
                return

            # Traverse agent_output along path
            value: Any = agent_output
            for i, key in enumerate(path):
                if isinstance(value, dict) and key in value:
                    value = value[key]
                    continue
                if is_optional:
                    return
                intermediate_path = ".".join(path[:i]) if i > 0 else agent_name
                if not isinstance(value, dict):
                    raise KeyError(
                        f"Cannot access field '{key}' on agent '{agent_name}': "
                        f"intermediate value at '{intermediate_path}' is a "
                        f"{type(value).__name__}, not a dict"
                    )
                raise KeyError(f"Missing output field '{'.'.join(path)}' from agent '{agent_name}'")

            # Write the resolved leaf value into ctx at the nested output path,
            # creating intermediate dicts as needed. deepcopy matches the
            # whole-output copy semantics above and prevents mutation aliasing.
            if not isinstance(ctx[agent_name]["output"], dict):
                ctx[agent_name]["output"] = {}
            target = ctx[agent_name]["output"]
            for key in path[:-1]:
                if key not in target or not isinstance(target[key], dict):
                    target[key] = {}
                target = target[key]
            target[path[-1]] = copy.deepcopy(value)

    def _add_parallel_group_input(
        self, ctx: dict[str, Any], group_name: str, remaining_parts: list[str], is_optional: bool
    ) -> None:
        """Add a parallel/for-each group output reference to context.

        Supports patterns for static parallel groups:
        - parallel_group.outputs - All outputs
        - parallel_group.outputs.agent_name - Specific agent's output
        - parallel_group.outputs.agent_name.field - Specific field
        - parallel_group.errors - All errors

        Supports patterns for for-each groups (list-based):
        - for_each.outputs - All outputs (list)
        - for_each.outputs[0] - Cannot be handled here (requires template eval)
        - for_each.errors - All errors

        Supports patterns for for-each groups (dict-based with key_by):
        - for_each.outputs - All outputs (dict)
        - for_each.outputs["key"] - Cannot be handled here (requires template eval)
        - for_each.outputs.key - Specific key's output
        - for_each.errors - All errors

        Note: Index/key access like outputs[0] or outputs["key"] is handled
        by the template engine, not by this method. This method only handles
        dotted path access in explicit input declarations.

        Args:
            ctx: The context dictionary to update.
            group_name: The name of the parallel/for-each group.
            remaining_parts: The remaining path parts after group name.
            is_optional: Whether this is an optional reference.

        Raises:
            KeyError: If a required field is missing.
        """
        # Ensure the parallel group context exists
        if group_name not in ctx:
            ctx[group_name] = {}

        group_output = self.agent_outputs[group_name]

        if not remaining_parts:
            # Just parallel_group - copy entire output structure
            ctx[group_name] = group_output.copy()
        elif remaining_parts[0] == "outputs":
            # Determine if this is a for-each group or static parallel group using 'type' field
            outputs = group_output["outputs"]
            group_type = group_output.get("type")  # 'parallel' or 'for_each'

            # For backward compatibility, fall back to heuristic if 'type' is missing
            if group_type is None:
                is_for_each_list = isinstance(outputs, list)
                is_for_each_dict = (
                    isinstance(outputs, dict) and group_output.get("count") is not None
                )
            else:
                is_for_each_list = group_type == "for_each" and isinstance(outputs, list)
                is_for_each_dict = group_type == "for_each" and isinstance(outputs, dict)

            if len(remaining_parts) == 1:
                # group.outputs - copy all outputs (works for both static parallel and for-each)
                ctx[group_name]["outputs"] = outputs.copy()
            elif is_for_each_list:
                # For-each group with list outputs
                # Cannot handle index access (outputs.0), use template syntax outputs[0]
                # This would be an error in input declaration
                if not is_optional:
                    raise KeyError(
                        f"Cannot use dotted path with list-based for-each outputs. "
                        f"Use template syntax like '{{{{ {group_name}.outputs[0] }}}}' instead of "
                        f"declaring '{group_name}.{'.'.join(remaining_parts)}' in inputs."
                    )
            elif is_for_each_dict or len(remaining_parts) == 2:
                # For-each group with dict outputs OR static parallel group
                # Both use: group.outputs.key_or_agent_name
                key_or_agent = remaining_parts[1]

                if "outputs" not in ctx[group_name]:
                    ctx[group_name]["outputs"] = {}

                if key_or_agent in outputs:
                    ctx[group_name]["outputs"][key_or_agent] = outputs[key_or_agent]
                elif not is_optional:
                    raise KeyError(
                        f"Missing key/agent '{key_or_agent}' in outputs of '{group_name}'"
                    )
            elif len(remaining_parts) >= 3:
                # group.outputs.key_or_agent.field - access specific field
                key_or_agent = remaining_parts[1]
                field_name = remaining_parts[2]

                if "outputs" not in ctx[group_name]:
                    ctx[group_name]["outputs"] = {}

                if key_or_agent in outputs:
                    item_output = outputs[key_or_agent]
                    if isinstance(item_output, dict) and field_name in item_output:
                        # Ensure the key/agent dict exists in context
                        if key_or_agent not in ctx[group_name]["outputs"]:
                            ctx[group_name]["outputs"][key_or_agent] = {}
                        ctx[group_name]["outputs"][key_or_agent][field_name] = item_output[
                            field_name
                        ]
                    elif not is_optional:
                        raise KeyError(
                            f"Missing field '{field_name}' in outputs['{key_or_agent}'] "
                            f"of '{group_name}'"
                        )
                elif not is_optional:
                    raise KeyError(
                        f"Missing key/agent '{key_or_agent}' in outputs of '{group_name}'"
                    )
        elif remaining_parts[0] == "errors":
            # group.errors - copy errors dict (works for both static parallel and for-each)
            if "errors" not in ctx[group_name]:
                ctx[group_name]["errors"] = {}
            ctx[group_name]["errors"] = group_output["errors"].copy()
        elif remaining_parts[0] == "count":
            # group.count - for-each groups only
            if "count" in group_output:
                ctx[group_name]["count"] = group_output["count"]
            elif not is_optional:
                raise KeyError(
                    f"'{group_name}' is not a for-each group (no 'count' field available)"
                )

    def to_dict(self) -> dict[str, Any]:
        """Serialize context to a JSON-compatible dict.

        Returns:
            Dict containing all context state needed for checkpoint/restore.
        """
        import copy

        data: dict[str, Any] = {
            "workflow_inputs": copy.deepcopy(self.workflow_inputs),
            "agent_outputs": copy.deepcopy(self.agent_outputs),
            "current_iteration": self.current_iteration,
            "execution_history": list(self.execution_history),
            "user_guidance": list(self.user_guidance),
        }
        # Additive key, written only after a handled failure so legacy
        # checkpoints stay byte-identical.
        if self.agent_errors:
            data["agent_errors"] = copy.deepcopy(self.agent_errors)
        # Additive keys, written only by continuation-enabled runs so legacy
        # checkpoints stay byte-identical.
        if self.original_inputs is not None or self.generation != 1:
            data["generation"] = self.generation
            data["original_inputs"] = copy.deepcopy(self.original_inputs)
        return data

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> WorkflowContext:
        """Reconstruct a WorkflowContext from a serialized dict.

        Args:
            data: Dict previously produced by ``to_dict()``.

        Returns:
            A new WorkflowContext with restored state.
        """
        import copy

        ctx = cls()
        ctx.workflow_inputs = copy.deepcopy(data.get("workflow_inputs", {}))
        ctx.agent_outputs = copy.deepcopy(data.get("agent_outputs", {}))
        ctx.current_iteration = data.get("current_iteration", 0)
        ctx.execution_history = list(data.get("execution_history", []))
        ctx.user_guidance = list(data.get("user_guidance", []))
        ctx.agent_errors = load_agent_errors(data.get("agent_errors"))
        generation = data.get("generation", 1)
        if isinstance(generation, bool) or not isinstance(generation, int) or generation < 1:
            raise ValueError(f"invalid context generation: {generation!r}")
        ctx.generation = generation
        original = data.get("original_inputs")
        if original is not None and not isinstance(original, dict):
            raise ValueError("invalid context original_inputs: expected an object")
        ctx.original_inputs = copy.deepcopy(original)
        return ctx

    def get_for_template(self) -> dict[str, Any]:
        """Get full context for template rendering.

        Returns a context dictionary with all agent outputs and workflow
        inputs available for use in output template expressions.

        Returns:
            Dict with workflow inputs and all agent outputs.
        """
        return self.build_for_agent("__template__", [], mode="accumulate")

    def get_latest_output(self) -> dict[str, Any] | None:
        """Get the output from the most recently executed agent.

        Returns:
            The output dictionary from the last agent, or None if no agents executed.
        """
        if not self.execution_history:
            return None
        last_agent = self.execution_history[-1]
        return self.agent_outputs.get(last_agent)

    def estimate_context_tokens(self) -> int:
        """Estimate the total number of tokens in the current context.

        Returns:
            Estimated number of tokens in the full context.
        """
        ctx = self.get_for_template()
        return estimate_dict_tokens(ctx)

    def trim_context(
        self,
        max_tokens: int,
        strategy: Literal["truncate", "drop_oldest", "summarize"] = "drop_oldest",
        provider: AgentProvider | None = None,
    ) -> int:
        """Trim context to fit within max_tokens.

        Applies the specified trimming strategy to reduce context size.

        Strategies:
        - truncate: Cut oldest content from each output to fit
        - drop_oldest: Remove entire oldest agent outputs FIFO until within limit
        - summarize: Use LLM provider to summarize context (requires provider)

        Args:
            max_tokens: Maximum number of tokens allowed.
            strategy: Trimming strategy to use.
            provider: Provider for summarize strategy (required for summarize).

        Returns:
            Number of tokens after trimming.

        Raises:
            ValueError: If summarize strategy is used without a provider.
        """
        current_tokens = self.estimate_context_tokens()

        if current_tokens <= max_tokens:
            return current_tokens

        if strategy == "drop_oldest":
            return self._trim_drop_oldest(max_tokens)
        elif strategy == "truncate":
            return self._trim_truncate(max_tokens)
        elif strategy == "summarize":
            if provider is None:
                raise ValueError("summarize strategy requires a provider")
            return self._trim_summarize(max_tokens, provider)
        else:
            raise ValueError(f"Unknown trimming strategy: {strategy}")

    def _trim_drop_oldest(self, max_tokens: int) -> int:
        """Trim by dropping oldest agent outputs.

        Removes entire agent outputs from oldest to newest until
        the context fits within max_tokens.

        Args:
            max_tokens: Maximum number of tokens allowed.

        Returns:
            Number of tokens after trimming.
        """
        # Get unique agents in execution order (first occurrence)
        seen_agents: list[str] = []
        for agent in self.execution_history:
            if agent not in seen_agents:
                seen_agents.append(agent)

        # Drop from oldest to newest; the failure an on_failure handler is
        # about to receive is never dropped.
        preserved = self._preserved_failure()
        for agent_name in seen_agents:
            if self.estimate_context_tokens() <= max_tokens:
                break

            if agent_name in self.agent_outputs:
                del self.agent_outputs[agent_name]
            if agent_name in self.agent_errors and agent_name != preserved:
                del self.agent_errors[agent_name]

        return self.estimate_context_tokens()

    def _preserved_failure(self) -> str | None:
        """Return the immediately preceding step when it is a handled failure."""
        if self.execution_history and self.execution_history[-1] in self.agent_errors:
            return self.execution_history[-1]
        return None

    def _trim_truncate(self, max_tokens: int) -> int:
        """Trim by truncating oldest content from outputs.

        Truncates string values in agent outputs, starting from the
        oldest agent, until the context fits within max_tokens.

        Args:
            max_tokens: Maximum number of tokens allowed.

        Returns:
            Number of tokens after trimming.
        """
        # Get unique agents in execution order
        seen_agents: list[str] = []
        for agent in self.execution_history:
            if agent not in seen_agents:
                seen_agents.append(agent)

        # Calculate how many tokens we need to cut
        current_tokens = self.estimate_context_tokens()
        tokens_to_cut = current_tokens - max_tokens

        if tokens_to_cut <= 0:
            return current_tokens

        # Truncate string values in oldest outputs first
        for agent_name in seen_agents:
            if tokens_to_cut <= 0:
                break

            if agent_name not in self.agent_outputs:
                continue

            output = self.agent_outputs[agent_name]
            # Set steps with single value: store scalars/lists, which have
            # no per-field truncation surface; skip them — their token cost
            # is treated as immutable for this strategy. Log so a user
            # debugging "context still too big" can see why.
            if not isinstance(output, dict):
                logger.debug(
                    "context.trim(truncate): skipping non-dict output for '%s' "
                    "(type=%s); per-field truncation does not apply",
                    agent_name,
                    type(output).__name__,
                )
                continue
            for key, value in list(output.items()):
                if isinstance(value, str) and len(value) > 100:
                    # Calculate how much to truncate from this value
                    value_tokens = estimate_tokens(value)
                    if value_tokens > 50:
                        # Keep at least some content
                        chars_to_keep = max(50 * CHARS_PER_TOKEN, len(value) // 4)
                        truncated = value[:chars_to_keep] + "... [truncated]"
                        output[key] = truncated
                        tokens_cut = estimate_tokens(value) - estimate_tokens(truncated)
                        tokens_to_cut -= tokens_cut

            if tokens_to_cut <= 0:
                break

        return self.estimate_context_tokens()

    def _trim_summarize(self, max_tokens: int, provider: AgentProvider) -> int:
        """Trim by summarizing context with LLM.

        Uses the provider to generate a summary of older context,
        replacing detailed outputs with a condensed summary.

        Note: This is a simplified implementation. A full implementation
        would need to be async and actually call the provider.

        Args:
            max_tokens: Maximum number of tokens allowed.
            provider: Provider to use for summarization.

        Returns:
            Number of tokens after trimming.
        """
        # Get unique agents in execution order
        seen_agents: list[str] = []
        for agent in self.execution_history:
            if agent not in seen_agents:
                seen_agents.append(agent)

        # For simplicity, we'll use drop_oldest as a fallback
        # A real implementation would call the provider to summarize
        # the oldest outputs before dropping them.

        # Summarize strategy: keep recent outputs, summarize/drop old ones
        # Keep the most recent half of agents
        recent_count = max(1, len(seen_agents) // 2)

        # For agents we're dropping, create a summary entry. The failure an
        # on_failure handler is about to receive is never dropped.
        preserved = self._preserved_failure()
        dropped_agents = seen_agents[:-recent_count] if recent_count < len(seen_agents) else []
        dropped_agents = [name for name in dropped_agents if name != preserved]
        for agent_name in dropped_agents:
            self.agent_errors.pop(agent_name, None)

        if dropped_agents:
            # Create a summary of dropped agents
            summary_parts = []
            for agent_name in dropped_agents:
                if agent_name in self.agent_outputs:
                    output = self.agent_outputs[agent_name]
                    # Create a brief summary of the output
                    summary = f"{agent_name}: "
                    if isinstance(output, dict):
                        for key, value in output.items():
                            if isinstance(value, str):
                                summary += f"{key}={value[:50]}... "
                            else:
                                summary += f"{key}={value} "
                    else:
                        # Scalar/list/None output (e.g. from a set step with
                        # single value:). Render a JSON preview instead of
                        # iterating dict items, which would crash.
                        try:
                            rendered = json.dumps(output, default=str, ensure_ascii=False)
                        except (TypeError, ValueError):
                            rendered = repr(output)
                        if len(rendered) > 50:
                            rendered = rendered[:50] + "..."
                        summary += rendered
                        logger.debug(
                            "context.trim(summarize): rendered non-dict output for '%s' "
                            "as JSON preview (type=%s)",
                            agent_name,
                            type(output).__name__,
                        )
                    summary_parts.append(summary.strip())
                    del self.agent_outputs[agent_name]

            # Store summary as a special context entry
            if summary_parts:
                self.agent_outputs["_context_summary"] = {
                    "summary": "; ".join(summary_parts)[:500],
                    "dropped_agents": dropped_agents,
                }

        return self.estimate_context_tokens()


def load_agent_errors(raw: Any) -> dict[str, dict[str, Any]]:
    """Validate the additive ``agent_errors`` checkpoint block.

    Args:
        raw: The serialized value, or ``None`` for a legacy checkpoint.

    Returns:
        A deep copy of the stored failures.

    Raises:
        ValueError: If the block is not a mapping of agent names to
            ``{"kind": str, "message": str}``.
    """
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ValueError("invalid context agent_errors: expected an object")
    errors: dict[str, dict[str, Any]] = {}
    for name, error in raw.items():
        if (
            not isinstance(name, str)
            or not isinstance(error, dict)
            or set(error) != set(AGENT_ERROR_FIELDS)
            or not all(isinstance(error[key], str) for key in AGENT_ERROR_FIELDS)
            or normalize_failure_kind(error["kind"]) is None
        ):
            raise ValueError(f"invalid context agent_errors entry for {name!r}")
        errors[name] = copy.deepcopy(error)
    return errors
