"""Tests for the Pydantic schema models."""

from __future__ import annotations

from typing import Any

import pytest
from pydantic import TypeAdapter, ValidationError

from conductor.config.schema import (
    AgentDef,
    CheckpointConfig,
    ContextConfig,
    ForEachDef,
    GateOption,
    HumanGateStepDef,
    InputDef,
    LimitsConfig,
    OutputField,
    ReasoningConfig,
    RestartConfig,
    RouteDef,
    RuntimeConfig,
    ScriptStepDef,
    SetStepDef,
    StepDef,
    TerminateStepDef,
    ToolOutputConfig,
    ValidatorConfig,
    WaitStepDef,
    WorkflowConfig,
    WorkflowDef,
    WorkflowDefaults,
    WorkflowStepDef,
    WorkspaceConfig,
)

_STEP_DEF_ADAPTER = TypeAdapter(StepDef)


class TestWorkspaceAndRestartConfig:
    """Requirement: workspace and restart policies parse only at their declared positions."""

    def test_workspace_and_restart_parse_in_workflow_defaults_and_step(self) -> None:
        # Requirement: workflow policy, defaults, and executable-step overrides are all parsed.
        workflow = WorkflowDef.model_validate(
            {
                "name": "demo",
                "entry_point": "a",
                "workspace": {"mode": "isolated", "persistence": "durable"},
                "defaults": {"restart": {"mode": "reuse"}},
            }
        )
        defaults = WorkflowDefaults.model_validate({"restart": {"mode": "fail"}})
        step = ScriptStepDef.model_validate(
            {"name": "run", "command": "echo ok", "restart": {"mode": "reuse"}}
        )
        assert workflow.workspace is not None
        assert (workflow.workspace.mode, workflow.workspace.persistence) == ("isolated", "durable")
        assert workflow.defaults.restart is not None and workflow.defaults.restart.mode == "reuse"
        assert defaults.restart is not None and defaults.restart.mode == "fail"
        assert step.restart is not None and step.restart.mode == "reuse"

    def test_defaults_and_legacy_dump_have_no_new_policy_keys(self) -> None:
        # Requirement: omitted nullable policies preserve legacy dumps without workspace/restart.
        workflow = WorkflowDef(name="legacy", entry_point="a")
        dumped = workflow.model_dump(exclude_none=True)
        assert workflow.workspace is None
        assert not {"workspace", "restart"}.intersection(dumped)
        assert "restart" not in WorkflowDefaults().model_dump(exclude_none=True)
        assert "restart" not in ScriptStepDef(name="run", command="echo ok").model_dump(
            exclude_none=True
        )

    @pytest.mark.parametrize(
        ("model", "payload"),
        [
            (WorkspaceConfig, {"mode": "unknown"}),
            (WorkspaceConfig, {"persistence": "unknown"}),
            (WorkspaceConfig, {"extra": True}),
            (RestartConfig, {"mode": "unknown"}),
            (RestartConfig, {"extra": True}),
        ],
    )
    def test_invalid_policy_value_or_extra_key_rejected(
        self, model: type[Any], payload: dict[str, Any]
    ) -> None:
        # Requirement: invalid literals and unrecognized policy keys raise ValidationError.
        with pytest.raises(ValidationError):
            model.model_validate(payload)

    @pytest.mark.parametrize("workspace", ["shared", [], 3])
    def test_workspace_null_and_wrong_types_rejected(self, workspace: Any) -> None:
        # Requirement: an explicit workspace block must be a valid object, not null or another type.
        with pytest.raises(ValidationError):
            WorkflowDef.model_validate({"name": "demo", "entry_point": "a", "workspace": workspace})

    def test_explicit_null_workspace_matches_omission(self) -> None:
        # Requirement: null workspace is the legacy path, equivalent to an omitted block.
        without = WorkflowDef.model_validate({"name": "demo", "entry_point": "a"})
        with_null = WorkflowDef.model_validate(
            {"name": "demo", "entry_point": "a", "workspace": None}
        )
        assert with_null.workspace is None
        assert with_null == without

    def test_explicit_null_restart_matches_omission(self) -> None:
        # Requirement: null restart policies are equivalent to omitted policies at both scopes.
        defaults = WorkflowDefaults.model_validate({"restart": None})
        step = ScriptStepDef.model_validate({"name": "run", "command": "echo ok", "restart": None})
        assert defaults == WorkflowDefaults()
        assert step.restart is None


def _assert_extra_forbidden(exc_info: pytest.ExceptionInfo[ValidationError], field: str) -> None:
    """Assert the validation errors contain a standard extra_forbidden error for `field`.

    Concrete step models use ``extra="forbid"`` to reject fields owned by sibling
    variants, so the error is Pydantic's standard ``extra_forbidden`` type with the
    field name as its location — asserted structurally, not by message text.
    """
    errors = exc_info.value.errors()
    assert any(err["loc"] == (field,) and err["type"] == "extra_forbidden" for err in errors), (
        f"Expected extra_forbidden error for {field!r}, got: {errors}"
    )


class TestInputDef:
    """Tests for InputDef model."""

    def test_valid_string_input(self) -> None:
        """Test creating a valid string input."""
        input_def = InputDef(type="string", required=True, description="A test input")
        assert input_def.type == "string"
        assert input_def.required is True
        assert input_def.default is None

    def test_valid_input_with_default(self) -> None:
        """Test creating an input with a default value."""
        input_def = InputDef(type="string", required=False, default="hello")
        assert input_def.default == "hello"

    def test_number_input_with_valid_default(self) -> None:
        """Test number input with valid numeric default."""
        input_def = InputDef(type="number", default=42)
        assert input_def.default == 42

    def test_number_input_with_float_default(self) -> None:
        """Test number input with float default."""
        input_def = InputDef(type="number", default=3.14)
        assert input_def.default == 3.14

    def test_boolean_input_with_valid_default(self) -> None:
        """Test boolean input with valid boolean default."""
        input_def = InputDef(type="boolean", default=True)
        assert input_def.default is True

    def test_array_input_with_valid_default(self) -> None:
        """Test array input with valid list default."""
        input_def = InputDef(type="array", default=["a", "b"])
        assert input_def.default == ["a", "b"]

    def test_object_input_with_valid_default(self) -> None:
        """Test object input with valid dict default."""
        input_def = InputDef(type="object", default={"key": "value"})
        assert input_def.default == {"key": "value"}

    def test_invalid_default_type_raises(self) -> None:
        """Test that mismatched default type raises ValidationError."""
        with pytest.raises(ValidationError):
            InputDef(type="string", default=123)

    def test_invalid_type_raises(self) -> None:
        """Test that invalid type raises ValidationError."""
        with pytest.raises(ValidationError):
            InputDef(type="invalid_type")  # type: ignore


class TestOutputField:
    """Tests for OutputField model."""

    def test_simple_string_output(self) -> None:
        """Test creating a simple string output field."""
        output = OutputField(type="string", description="A result")
        assert output.type == "string"
        assert output.description == "A result"

    def test_array_output_with_items(self) -> None:
        """Test array output with item schema."""
        output = OutputField(
            type="array",
            items=OutputField(type="string"),
        )
        assert output.type == "array"
        assert output.items is not None
        assert output.items.type == "string"

    def test_object_output_with_properties(self) -> None:
        """Test object output with properties."""
        output = OutputField(
            type="object",
            properties={
                "name": OutputField(type="string"),
                "count": OutputField(type="number"),
            },
        )
        assert output.type == "object"
        assert output.properties is not None
        assert "name" in output.properties
        assert output.properties["name"].type == "string"

    def test_output_field_constraint_defaults(self) -> None:
        """Test that new constraint fields have the expected defaults."""
        output = OutputField(type="string")
        assert output.enum is None
        assert output.pattern is None
        assert output.minimum is None
        assert output.maximum is None
        assert output.minLength is None
        assert output.maxLength is None
        assert output.required is True
        assert output.nullable is False

    def test_output_field_constraint_happy_path(self) -> None:
        """Test that all constraint fields are accepted on matching types."""
        output = OutputField.model_validate(
            {
                "type": "string",
                "enum": ["a", "b"],
                "pattern": "^a",
                "minLength": 1,
                "maxLength": 5,
                "required": True,
                "nullable": False,
            }
        )
        assert output.type == "string"
        assert output.enum == ["a", "b"]
        assert output.pattern == "^a"
        assert output.minLength == 1
        assert output.maxLength == 5
        assert output.required is True
        assert output.nullable is False

    def test_output_field_extra_keys_rejected(self) -> None:
        """Unknown keys like a typo in minlength are rejected instead of ignored."""
        with pytest.raises(ValidationError) as exc_info:
            OutputField.model_validate({"type": "string", "minlength": 5})
        assert "minlength" in str(exc_info.value)

    def test_output_field_minimum_integer_round_trips(self) -> None:
        """An integral minimum round-trips through model_dump as an int, not 0.0."""
        output = OutputField.model_validate({"type": "number", "minimum": 0, "maximum": 10})
        dumped = output.model_dump()
        assert dumped["minimum"] == 0
        assert type(dumped["minimum"]) is int
        assert dumped["maximum"] == 10
        assert type(dumped["maximum"]) is int

    def test_output_field_compiled_pattern_and_dump_exclusion(self) -> None:
        """compiled_pattern returns a usable regex and is excluded from model_dump."""
        output = OutputField.model_validate({"type": "string", "pattern": "^a+$"})
        assert output.compiled_pattern is not None
        assert output.compiled_pattern.match("aaa") is not None
        assert output.compiled_pattern.match("bbb") is None
        assert "compiled_pattern" not in output.model_dump()

    def test_output_field_lookahead_pattern_compiles(self) -> None:
        """A Python-only lookahead pattern passes load-time validation."""
        output = OutputField.model_validate({"type": "string", "pattern": r"^(?=.*A).*$"})
        assert output.pattern == r"^(?=.*A).*$"
        assert output.compiled_pattern is not None

    def test_output_field_model_dump_round_trip(self) -> None:
        """Test model_dump preserves constraint fields for reconstruction."""
        original = OutputField.model_validate(
            {
                "type": "number",
                "enum": [1, 2, 3],
                "minimum": 0,
                "maximum": 10,
                "required": False,
                "nullable": True,
            }
        )
        dumped = original.model_dump()
        rebuilt = OutputField.model_validate(dumped)
        assert rebuilt.type == "number"
        assert rebuilt.enum == [1, 2, 3]
        assert rebuilt.minimum == 0
        assert rebuilt.maximum == 10
        assert rebuilt.required is False
        assert rebuilt.nullable is True

    def test_output_field_string_constraints_reject_non_string(self) -> None:
        """Test that pattern, minLength, and maxLength are rejected for non-string types."""
        for field_name, value in [
            ("pattern", "^a"),
            ("minLength", 1),
            ("maxLength", 5),
        ]:
            with pytest.raises(ValidationError) as exc_info:
                OutputField.model_validate({"type": "number", field_name: value})
            assert field_name in str(exc_info.value)

    def test_output_field_number_constraints_reject_non_number(self) -> None:
        """Test that minimum and maximum are rejected for non-number types."""
        for field_name, value in [("minimum", 0.0), ("maximum", 10.0)]:
            with pytest.raises(ValidationError) as exc_info:
                OutputField.model_validate({"type": "string", field_name: value})
            assert field_name in str(exc_info.value)

    @pytest.mark.parametrize("keyword", ["minItems", "maxItems"])
    def test_array_bounds_require_non_negative_integers(self, keyword: str) -> None:
        # Reject misplaced bounds and values that would silently coerce to counts.
        with pytest.raises(ValidationError, match=rf"{keyword}.*array"):
            _ = OutputField.model_validate({"type": "string", keyword: 0})
        for value in (None, -1, 1.5, True, "2"):
            with pytest.raises(ValidationError, match=keyword):
                _ = OutputField.model_validate({"type": "array", keyword: value})

    def test_omitted_array_bound_round_trips(self) -> None:
        # An absent bound must stay absent on the wire, unlike an explicit zero.
        field = OutputField(type="array", maxItems=0)
        dumped = field.model_dump()
        assert "minItems" not in dumped
        assert OutputField.model_validate(dumped) == field

    def test_array_bounds_reject_inverted_range(self) -> None:
        # An empty range cannot be satisfied by any array.
        with pytest.raises(ValidationError, match="minItems.*maxItems"):
            _ = OutputField(type="array", minItems=1, maxItems=0)

    def test_output_field_enum_rejects_array_and_object(self) -> None:
        """Test that enum is rejected for array and object types."""
        for scalar_type in ("array", "object"):
            with pytest.raises(ValidationError) as exc_info:
                OutputField.model_validate({"type": scalar_type, "enum": ["a"]})
            assert "enum" in str(exc_info.value)

    def test_output_field_empty_enum_rejected(self) -> None:
        """Test that an empty enum list is rejected."""
        with pytest.raises(ValidationError) as exc_info:
            OutputField.model_validate({"type": "string", "enum": []})
        assert "enum" in str(exc_info.value)

    def test_output_field_negative_length_rejected(self) -> None:
        """Test that negative minLength and maxLength values are rejected."""
        with pytest.raises(ValidationError) as exc_info:
            OutputField.model_validate({"type": "string", "minLength": -1})
        assert "minLength" in str(exc_info.value)

        with pytest.raises(ValidationError) as exc_info:
            OutputField.model_validate({"type": "string", "maxLength": -1})
        assert "maxLength" in str(exc_info.value)

    def test_output_field_min_length_exceeds_max_length_rejected(self) -> None:
        """Test that minLength greater than maxLength is rejected."""
        with pytest.raises(ValidationError) as exc_info:
            OutputField.model_validate({"type": "string", "minLength": 5, "maxLength": 1})
        assert "minLength" in str(exc_info.value)
        assert "maxLength" in str(exc_info.value)

    def test_output_field_minimum_exceeds_maximum_rejected(self) -> None:
        """Test that minimum greater than maximum is rejected."""
        with pytest.raises(ValidationError) as exc_info:
            OutputField.model_validate({"type": "number", "minimum": 10, "maximum": 0})
        assert "minimum" in str(exc_info.value)
        assert "maximum" in str(exc_info.value)

    def test_output_field_invalid_pattern_rejected(self) -> None:
        """Test that a pattern that does not compile as a regex is rejected."""
        with pytest.raises(ValidationError) as exc_info:
            OutputField.model_validate({"type": "string", "pattern": "["})
        assert "pattern" in str(exc_info.value)

    def test_output_field_enum_type_mismatch_rejected(self) -> None:
        """Test that enum entries must match the declared scalar type."""
        # String field with a numeric enum entry.
        with pytest.raises(ValidationError) as exc_info:
            OutputField.model_validate({"type": "string", "enum": ["a", 1]})
        assert "enum" in str(exc_info.value)

        # Number field with a string enum entry (booleans also count as invalid).
        with pytest.raises(ValidationError) as exc_info:
            OutputField.model_validate({"type": "number", "enum": [1, True]})
        assert "enum" in str(exc_info.value)

        # Boolean field with a string enum entry.
        with pytest.raises(ValidationError) as exc_info:
            OutputField.model_validate({"type": "boolean", "enum": [True, "false"]})
        assert "enum" in str(exc_info.value)

    def test_output_field_enum_null_rejected(self) -> None:
        """Test that None values inside enum are rejected with a precise message."""
        with pytest.raises(ValidationError) as exc_info:
            OutputField.model_validate({"type": "string", "enum": ["a", None], "nullable": True})
        assert "enum cannot contain null; use nullable: true to allow null values" in str(
            exc_info.value
        )


class TestRouteDef:
    """Tests for RouteDef model."""

    def test_simple_route(self) -> None:
        """Test creating a simple unconditional route."""
        route = RouteDef(to="next_agent")
        assert route.to == "next_agent"
        assert route.when is None

    def test_conditional_route(self) -> None:
        """Test creating a conditional route."""
        route = RouteDef(to="success_agent", when="{{ output.success }}")
        assert route.to == "success_agent"
        assert route.when == "{{ output.success }}"

    def test_route_with_output_transform(self) -> None:
        """Test route with output transformation."""
        route = RouteDef(
            to="next",
            output={"result": "{{ output.value }}"},
        )
        assert route.output == {"result": "{{ output.value }}"}

    def test_end_route(self) -> None:
        """Test route to $end."""
        route = RouteDef(to="$end")
        assert route.to == "$end"

    def test_empty_target_raises(self) -> None:
        """Test that empty route target raises ValidationError."""
        with pytest.raises(ValidationError):
            RouteDef(to="")


class TestGateOption:
    """Tests for GateOption model."""

    def test_simple_option(self) -> None:
        """Test creating a simple gate option."""
        option = GateOption(label="Approve", value="approved", route="next_agent")
        assert option.label == "Approve"
        assert option.value == "approved"
        assert option.route == "next_agent"
        assert option.prompt_for is None

    def test_option_with_prompt_for(self) -> None:
        """Test gate option with text input prompt."""
        option = GateOption(
            label="Request Changes",
            value="changes",
            route="reviewer",
            prompt_for="feedback",
        )
        assert option.prompt_for == "feedback"


class TestContextConfig:
    """Tests for ContextConfig model."""

    def test_default_values(self) -> None:
        """Test default context configuration."""
        config = ContextConfig()
        assert config.mode == "accumulate"
        assert config.max_tokens is None
        assert config.trim_strategy is None

    def test_explicit_mode(self) -> None:
        """Test explicit context mode."""
        config = ContextConfig(mode="explicit")
        assert config.mode == "explicit"

    def test_with_trimming(self) -> None:
        """Test context config with trimming options."""
        config = ContextConfig(
            mode="accumulate",
            max_tokens=4000,
            trim_strategy="truncate",
        )
        assert config.max_tokens == 4000
        assert config.trim_strategy == "truncate"

    def test_invalid_mode_raises(self) -> None:
        """Test that invalid mode raises ValidationError."""
        with pytest.raises(ValidationError):
            ContextConfig(mode="invalid")  # type: ignore


class TestLimitsConfig:
    """Tests for LimitsConfig model."""

    def test_default_values(self) -> None:
        """Test default limits configuration."""
        config = LimitsConfig()
        assert config.max_iterations == 10
        assert config.timeout_seconds is None  # Unlimited by default

    def test_custom_limits(self) -> None:
        """Test custom limits."""
        config = LimitsConfig(max_iterations=50, timeout_seconds=1200)
        assert config.max_iterations == 50
        assert config.timeout_seconds == 1200

    def test_max_iterations_bounds(self) -> None:
        """Test max_iterations bounds validation."""
        with pytest.raises(ValidationError):
            LimitsConfig(max_iterations=0)  # Below minimum

        with pytest.raises(ValidationError):
            LimitsConfig(max_iterations=501)  # Above maximum

    def test_timeout_bounds(self) -> None:
        """Test timeout_seconds bounds validation."""
        with pytest.raises(ValidationError):
            LimitsConfig(timeout_seconds=0)  # Below minimum (must be >= 1 when set)

        # No upper bound - large values are allowed (unlimited when None)
        config = LimitsConfig(timeout_seconds=3601)
        assert config.timeout_seconds == 3601


class TestCheckpointConfig:
    """Tests for CheckpointConfig model (issue #244)."""

    def test_default_values_disabled(self) -> None:
        """Periodic checkpoints are off by default to preserve behavior."""
        config = CheckpointConfig()
        assert config.every_agent is False
        assert config.every_seconds is None
        assert config.keep_last == 5
        assert config.is_enabled is False

    def test_is_enabled_with_every_agent(self) -> None:
        assert CheckpointConfig(every_agent=True).is_enabled is True

    def test_is_enabled_with_every_seconds(self) -> None:
        assert CheckpointConfig(every_seconds=300).is_enabled is True

    def test_every_seconds_must_be_positive(self) -> None:
        with pytest.raises(ValidationError):
            CheckpointConfig(every_seconds=0)

    def test_keep_last_bounds(self) -> None:
        with pytest.raises(ValidationError):
            CheckpointConfig(keep_last=0)
        with pytest.raises(ValidationError):
            CheckpointConfig(keep_last=101)
        assert CheckpointConfig(keep_last=100).keep_last == 100

    def test_extra_fields_forbidden(self) -> None:
        """Typos like every_second should be rejected, not silently ignored."""
        with pytest.raises(ValidationError):
            CheckpointConfig(every_second=1)  # type: ignore[call-arg]

    def test_runtime_config_default_checkpoint(self) -> None:
        """RuntimeConfig exposes a disabled checkpoint config by default."""
        runtime = RuntimeConfig()
        assert isinstance(runtime.checkpoint, CheckpointConfig)
        assert runtime.checkpoint.is_enabled is False

    def test_runtime_config_parses_checkpoint_block(self) -> None:
        runtime = RuntimeConfig(
            checkpoint={"every_agent": True, "every_seconds": 120, "keep_last": 3}
        )
        assert runtime.checkpoint.every_agent is True
        assert runtime.checkpoint.every_seconds == 120
        assert runtime.checkpoint.keep_last == 3
        assert runtime.checkpoint.is_enabled is True


class TestToolOutputConfig:
    """Tests for ToolOutputConfig model (MCP tool result size limits)."""

    def test_default_values(self) -> None:
        """ToolOutputConfig defaults to enabled with 50000-char limit."""
        config = ToolOutputConfig()
        assert config.enabled is True
        assert config.max_chars == 50000
        assert config.spill_to_file is True
        assert config.spill_dir is None

    def test_max_chars_bound(self) -> None:
        """max_chars must be at least 1000."""
        with pytest.raises(ValidationError):
            ToolOutputConfig(max_chars=999)
        with pytest.raises(ValidationError):
            ToolOutputConfig(max_chars=0)
        assert ToolOutputConfig(max_chars=1000).max_chars == 1000

    def test_disabled_config(self) -> None:
        """ToolOutputConfig can be explicitly disabled."""
        config = ToolOutputConfig(enabled=False)
        assert config.enabled is False
        assert config.max_chars == 50000

    def test_spill_to_file_false(self) -> None:
        """ToolOutputConfig can disable spill-to-file."""
        config = ToolOutputConfig(spill_to_file=False)
        assert config.spill_to_file is False

    def test_spill_dir_explicit(self) -> None:
        """ToolOutputConfig accepts an explicit spill directory."""
        config = ToolOutputConfig(spill_dir="/tmp/custom")
        assert config.spill_dir == "/tmp/custom"

    def test_spill_dir_empty_string_normalizes_to_none(self) -> None:
        """Requirement: empty/whitespace spill_dir must behave like an unset spill_dir.

        Both consumers must agree on the meaning of ``""``: MCPManager treats it
        as falsy and falls back to the default temp dir, while the Copilot
        provider checks ``is not None`` and would forward ``output_directory=""``
        to the SDK. Normalizing here keeps one behavior across providers.
        """
        assert ToolOutputConfig(spill_dir="").spill_dir is None
        assert ToolOutputConfig(spill_dir="   ").spill_dir is None
        assert ToolOutputConfig(spill_dir=None).spill_dir is None

    def test_extra_fields_forbidden(self) -> None:
        """Typos like max_char should be rejected, not silently ignored."""
        with pytest.raises(ValidationError):
            ToolOutputConfig(max_char=1000)  # type: ignore[call-arg]

    def test_runtime_config_default_tool_output(self) -> None:
        """RuntimeConfig exposes a default ToolOutputConfig by default."""
        runtime = RuntimeConfig()
        assert isinstance(runtime.tool_output, ToolOutputConfig)
        assert runtime.tool_output.enabled is True
        assert runtime.tool_output.max_chars == 50000
        assert runtime.tool_output.spill_to_file is True
        assert runtime.tool_output.spill_dir is None

    def test_runtime_config_parses_tool_output_block(self) -> None:
        """RuntimeConfig parses a structured tool_output block."""
        runtime = RuntimeConfig(
            tool_output={
                "enabled": False,
                "max_chars": 2000,
                "spill_to_file": False,
                "spill_dir": "./tool-output",
            }
        )
        assert runtime.tool_output.enabled is False
        assert runtime.tool_output.max_chars == 2000
        assert runtime.tool_output.spill_to_file is False
        assert runtime.tool_output.spill_dir == "./tool-output"


class TestHooksRemoved:
    """The `hooks:` block (on_start/on_complete/on_error lifecycle hooks) was
    removed as dead code. A workflow that still declares it must fail
    validation with a clear error rather than silently ignoring the block."""

    def test_hooks_field_is_rejected(self) -> None:
        """Declaring `hooks:` on a workflow raises a clear ValidationError."""
        with pytest.raises(ValidationError) as exc_info:
            WorkflowDef(
                name="w",
                entry_point="a",
                hooks={"on_start": "x"},
            )
        message = str(exc_info.value)
        assert "hooks" in message
        assert "#476" in message


class TestAgentDef:
    """Tests for AgentDef model."""

    def test_minimal_agent(self) -> None:
        """Test creating a minimal agent."""
        agent = AgentDef(name="agent1", model="gpt-4", prompt="Hello")
        assert agent.name == "agent1"
        assert agent.model == "gpt-4"
        assert agent.type == "agent"
        assert agent.routes == []
        assert agent.input == []

    def test_agent_with_all_fields(self) -> None:
        """Test agent with all fields populated."""
        agent = AgentDef(
            name="full_agent",
            description="A fully configured agent",
            type="agent",
            model="gpt-4",
            input=["workflow.input.goal"],
            tools=["web_search"],
            system_prompt="You are helpful.",
            prompt="Process: {{ workflow.input.goal }}",
            output={"result": OutputField(type="string")},
            routes=[RouteDef(to="$end")],
        )
        assert agent.description == "A fully configured agent"
        assert agent.type == "agent"
        assert len(agent.tools) == 1
        assert agent.system_prompt == "You are helpful."

    def test_human_gate_with_options(self) -> None:
        """Test human_gate agent with options."""
        agent = HumanGateStepDef(
            name="gate1",
            prompt="Choose an option:",
            options=[
                GateOption(label="Yes", value="yes", route="next"),
                GateOption(label="No", value="no", route="$end"),
            ],
        )
        assert agent.type == "human_gate"
        assert len(agent.options) == 2

    def test_human_gate_without_options_raises(self) -> None:
        """Test that human_gate without options raises ValidationError."""
        with pytest.raises(ValidationError) as exc_info:
            HumanGateStepDef(name="gate1", prompt="Choose:")
        assert "options" in str(exc_info.value)

    def test_human_gate_without_prompt_raises(self) -> None:
        """Test that human_gate without prompt raises ValidationError."""
        with pytest.raises(ValidationError) as exc_info:
            HumanGateStepDef(
                name="gate1",
                options=[GateOption(label="Ok", value="ok", route="next")],
            )
        assert "prompt" in str(exc_info.value)


class TestAgentDefMaxSessionSeconds:
    """Tests for max_session_seconds on AgentDef."""

    def test_default_is_none(self) -> None:
        """Test that max_session_seconds defaults to None."""
        agent = AgentDef(name="a", model="gpt-4", prompt="test")
        assert agent.max_session_seconds is None

    def test_accepts_valid_value(self) -> None:
        """Test that max_session_seconds accepts valid float values."""
        agent = AgentDef(name="a", model="gpt-4", prompt="test", max_session_seconds=60.0)
        assert agent.max_session_seconds == 60.0

    def test_accepts_integer_value(self) -> None:
        """Test that max_session_seconds accepts integer values."""
        agent = AgentDef(name="a", model="gpt-4", prompt="test", max_session_seconds=120)
        assert agent.max_session_seconds == 120.0

    def test_minimum_boundary(self) -> None:
        """Test that max_session_seconds accepts the minimum value of 1.0."""
        agent = AgentDef(name="a", model="gpt-4", prompt="test", max_session_seconds=1.0)
        assert agent.max_session_seconds == 1.0

    def test_rejects_zero(self) -> None:
        """Test that max_session_seconds rejects zero."""
        with pytest.raises(ValidationError) as exc_info:
            AgentDef(name="a", model="gpt-4", prompt="test", max_session_seconds=0)
        assert "greater than or equal to 1" in str(exc_info.value)

    def test_rejects_negative(self) -> None:
        """Test that max_session_seconds rejects negative values."""
        with pytest.raises(ValidationError) as exc_info:
            AgentDef(name="a", model="gpt-4", prompt="test", max_session_seconds=-5.0)
        assert "greater than or equal to 1" in str(exc_info.value)

    def test_rejected_on_script_agent(self) -> None:
        """Test that script agents cannot have max_session_seconds."""
        with pytest.raises(ValidationError) as exc_info:
            ScriptStepDef(
                name="s",
                command="echo hello",
                max_session_seconds=60.0,
            )
        assert "max_session_seconds" in str(exc_info.value)

    def test_allowed_on_regular_agent(self) -> None:
        """Test that regular agents can have max_session_seconds."""
        agent = AgentDef(
            name="a",
            type="agent",
            model="gpt-4",
            prompt="test",
            max_session_seconds=90.0,
        )
        assert agent.max_session_seconds == 90.0


class TestRuntimeConfig:
    """Tests for RuntimeConfig model."""

    def test_default_values(self) -> None:
        """Test default runtime configuration."""
        config = RuntimeConfig()
        assert config.provider.name == "copilot"
        assert not config.provider.has_custom_routing()
        assert config.default_model is None
        assert config.temperature is None
        assert config.max_tokens is None
        assert config.timeout is None

    def test_custom_provider(self) -> None:
        """Test custom provider setting."""
        config = RuntimeConfig(provider="openai", default_model="gpt-4")
        assert config.provider.name == "openai"
        assert config.default_model == "gpt-4"

    def test_openai_agents_rejected_by_schema(self) -> None:
        """The removed `openai-agents` provider name now fails schema validation."""
        with pytest.raises(ValidationError):
            RuntimeConfig(provider="openai-agents", default_model="gpt-4")

    def test_working_dir_defaults_to_none(self) -> None:
        """Requirement: runtime.working_dir is an optional workflow-wide default."""
        assert RuntimeConfig().working_dir is None

    def test_working_dir_accepts_string(self) -> None:
        """Requirement: runtime.working_dir accepts plain and templated paths."""
        assert RuntimeConfig(working_dir="/repo").working_dir == "/repo"
        templated = RuntimeConfig(working_dir="{{ workflow.input.repo }}")
        assert templated.working_dir == "{{ workflow.input.repo }}"

    def test_invalid_provider_raises(self) -> None:
        """Test that invalid provider raises ValidationError."""
        with pytest.raises(ValidationError):
            RuntimeConfig(provider="invalid")  # type: ignore

    def test_claude_provider_with_temperature(self) -> None:
        """Test Claude provider with temperature setting."""
        config = RuntimeConfig(provider="claude", temperature=0.7)
        assert config.provider.name == "claude"
        assert config.temperature == 0.7

    def test_temperature_boundary_values(self) -> None:
        """Test temperature field accepts boundary values."""
        assert RuntimeConfig(temperature=0.0).temperature == 0.0
        assert RuntimeConfig(temperature=1.0).temperature == 1.0
        assert RuntimeConfig(temperature=2.0).temperature == 2.0
        assert RuntimeConfig(temperature=0.5).temperature == 0.5

    def test_temperature_out_of_range_raises(self) -> None:
        """Test temperature field rejects out-of-range values."""
        with pytest.raises(ValidationError) as exc_info:
            RuntimeConfig(temperature=-0.1)
        assert "greater than or equal to 0" in str(exc_info.value)

        with pytest.raises(ValidationError) as exc_info:
            RuntimeConfig(temperature=2.1)
        assert "less than or equal to 2" in str(exc_info.value)

    def test_max_tokens_boundary_values(self) -> None:
        """Test max_tokens field accepts boundary values."""
        # Lower bound
        config = RuntimeConfig(max_tokens=1)
        assert config.max_tokens == 1

        # Typical value for Haiku
        config = RuntimeConfig(max_tokens=4096)
        assert config.max_tokens == 4096

        # Typical value for Opus/Sonnet
        config = RuntimeConfig(max_tokens=8192)
        assert config.max_tokens == 8192

        # Upper bound (context window)
        config = RuntimeConfig(max_tokens=200000)
        assert config.max_tokens == 200000

    def test_max_tokens_out_of_range_raises(self) -> None:
        """Test max_tokens field rejects out-of-range values."""
        # Below lower bound
        with pytest.raises(ValidationError) as exc_info:
            RuntimeConfig(max_tokens=0)
        assert "greater than or equal to 1" in str(exc_info.value)

        # Above upper bound
        with pytest.raises(ValidationError) as exc_info:
            RuntimeConfig(max_tokens=200001)
        assert "less than or equal to 200000" in str(exc_info.value)

    def test_all_common_fields_together(self) -> None:
        """Test RuntimeConfig with all common fields."""
        config = RuntimeConfig(
            provider="claude",
            default_model="claude-3-5-sonnet-latest",
            temperature=0.7,
            max_tokens=4096,
            timeout=120.0,
        )
        assert config.provider.name == "claude"
        assert config.default_model == "claude-3-5-sonnet-latest"
        assert config.temperature == 0.7
        assert config.max_tokens == 4096
        assert config.timeout == 120.0

    def test_serialization_excludes_none_values(self) -> None:
        """Test Pydantic serialization with exclude_none=True excludes new fields.

        This verifies backward compatibility: existing Copilot workflows should
        not have optional fields appear in their serialized output.
        """
        # Create a minimal config (Copilot provider, no optional fields)
        config = RuntimeConfig(provider="copilot", default_model="gpt-4")

        # Serialize with exclude_none=True
        serialized = config.model_dump(exclude_none=True)

        # Verify only non-None fields are present
        assert "provider" in serialized
        assert "default_model" in serialized
        assert serialized["provider"] == "copilot"
        assert serialized["default_model"] == "gpt-4"

        # Verify optional fields are NOT present when None
        assert "temperature" not in serialized
        assert "max_tokens" not in serialized
        assert "timeout" not in serialized

    def test_serialization_includes_explicit_values(self) -> None:
        """Test that explicitly set fields are serialized."""
        config = RuntimeConfig(
            provider="claude",
            temperature=0.7,
            max_tokens=4096,
        )

        serialized = config.model_dump(exclude_none=True)

        # Explicitly set fields should be present
        assert "provider" in serialized
        assert "temperature" in serialized
        assert "max_tokens" in serialized
        assert serialized["temperature"] == 0.7
        assert serialized["max_tokens"] == 4096

    def test_round_trip_serialization(self) -> None:
        """Test round-trip serialization preserves values."""
        original = RuntimeConfig(
            provider="claude",
            default_model="claude-3-5-sonnet-latest",
            temperature=0.8,
            max_tokens=8192,
            timeout=120.0,
        )

        # Serialize and deserialize
        serialized = original.model_dump()
        restored = RuntimeConfig(**serialized)

        # Verify all fields match
        assert restored.provider == original.provider
        assert restored.default_model == original.default_model
        assert restored.temperature == original.temperature
        assert restored.max_tokens == original.max_tokens
        assert restored.timeout == original.timeout


class TestRuntimeConfigMaxSessionSeconds:
    """Tests for max_session_seconds on RuntimeConfig."""

    def test_default_is_none(self) -> None:
        """Test that max_session_seconds defaults to None."""
        config = RuntimeConfig()
        assert config.max_session_seconds is None

    def test_accepts_valid_value(self) -> None:
        """Test that max_session_seconds accepts valid float values."""
        config = RuntimeConfig(max_session_seconds=60.0)
        assert config.max_session_seconds == 60.0

    def test_accepts_integer_value(self) -> None:
        """Test that max_session_seconds accepts integer values."""
        config = RuntimeConfig(max_session_seconds=120)
        assert config.max_session_seconds == 120.0

    def test_minimum_boundary(self) -> None:
        """Test that max_session_seconds accepts the minimum value of 1.0."""
        config = RuntimeConfig(max_session_seconds=1.0)
        assert config.max_session_seconds == 1.0

    def test_rejects_zero(self) -> None:
        """Test that max_session_seconds rejects zero."""
        with pytest.raises(ValidationError) as exc_info:
            RuntimeConfig(max_session_seconds=0)
        assert "greater than or equal to 1" in str(exc_info.value)

    def test_rejects_negative(self) -> None:
        """Test that max_session_seconds rejects negative values."""
        with pytest.raises(ValidationError) as exc_info:
            RuntimeConfig(max_session_seconds=-10.0)
        assert "greater than or equal to 1" in str(exc_info.value)

    def test_serialization_excludes_when_none(self) -> None:
        """Test that max_session_seconds is excluded from serialization when None."""
        config = RuntimeConfig()
        serialized = config.model_dump(exclude_none=True)
        assert "max_session_seconds" not in serialized

    def test_serialization_includes_when_set(self) -> None:
        """Test that max_session_seconds is included in serialization when set."""
        config = RuntimeConfig(max_session_seconds=90.0)
        serialized = config.model_dump(exclude_none=True)
        assert "max_session_seconds" in serialized
        assert serialized["max_session_seconds"] == 90.0


class TestRuntimeConfigIdleWatchdog:
    """Tests for idle_timeout_seconds / max_idle_recovery_attempts on RuntimeConfig (#488)."""

    def test_idle_timeout_seconds_defaults_to_none(self) -> None:
        """Test that idle_timeout_seconds defaults to None (provider default applies)."""
        config = RuntimeConfig()
        assert config.idle_timeout_seconds is None

    def test_idle_timeout_seconds_accepts_valid_value(self) -> None:
        """Test that idle_timeout_seconds accepts a valid float value."""
        config = RuntimeConfig(idle_timeout_seconds=45.0)
        assert config.idle_timeout_seconds == 45.0

    def test_idle_timeout_seconds_rejects_below_minimum(self) -> None:
        """Test that idle_timeout_seconds rejects values below 1.0."""
        with pytest.raises(ValidationError) as exc_info:
            RuntimeConfig(idle_timeout_seconds=0.5)
        assert "greater than or equal to 1" in str(exc_info.value)

    def test_idle_timeout_seconds_rejects_zero(self) -> None:
        """Test that idle_timeout_seconds rejects zero."""
        with pytest.raises(ValidationError) as exc_info:
            RuntimeConfig(idle_timeout_seconds=0)
        assert "greater than or equal to 1" in str(exc_info.value)

    def test_max_idle_recovery_attempts_defaults_to_none(self) -> None:
        """Test that max_idle_recovery_attempts defaults to None (provider default applies)."""
        config = RuntimeConfig()
        assert config.max_idle_recovery_attempts is None

    def test_max_idle_recovery_attempts_accepts_zero(self) -> None:
        """Test that max_idle_recovery_attempts accepts 0 (fail on first idle timeout)."""
        config = RuntimeConfig(max_idle_recovery_attempts=0)
        assert config.max_idle_recovery_attempts == 0

    def test_max_idle_recovery_attempts_accepts_positive_value(self) -> None:
        """Test that max_idle_recovery_attempts accepts a positive int value."""
        config = RuntimeConfig(max_idle_recovery_attempts=10)
        assert config.max_idle_recovery_attempts == 10

    def test_max_idle_recovery_attempts_rejects_negative(self) -> None:
        """Test that max_idle_recovery_attempts rejects negative values."""
        with pytest.raises(ValidationError) as exc_info:
            RuntimeConfig(max_idle_recovery_attempts=-1)
        assert "greater than or equal to 0" in str(exc_info.value)

    def test_serialization_excludes_both_when_none(self) -> None:
        """Test that both new fields are excluded from serialization when None."""
        config = RuntimeConfig()
        serialized = config.model_dump(exclude_none=True)
        assert "idle_timeout_seconds" not in serialized
        assert "max_idle_recovery_attempts" not in serialized

    def test_serialization_includes_both_when_set(self) -> None:
        """Test that both new fields are included in serialization when set."""
        config = RuntimeConfig(idle_timeout_seconds=30.0, max_idle_recovery_attempts=1)
        serialized = config.model_dump(exclude_none=True)
        assert serialized["idle_timeout_seconds"] == 30.0
        assert serialized["max_idle_recovery_attempts"] == 1


class TestWorkflowDef:
    """Tests for WorkflowDef model."""

    def test_minimal_workflow(self) -> None:
        """Test minimal workflow definition."""
        workflow = WorkflowDef(name="test", entry_point="agent1")
        assert workflow.name == "test"
        assert workflow.entry_point == "agent1"
        assert workflow.runtime.provider.name == "copilot"

    def test_full_workflow(self) -> None:
        """Test fully configured workflow definition."""
        workflow = WorkflowDef(
            name="full",
            description="A full workflow",
            version="1.0.0",
            entry_point="start",
            runtime=RuntimeConfig(provider="copilot"),
            input={"goal": InputDef(type="string")},
            context=ContextConfig(mode="explicit"),
            limits=LimitsConfig(max_iterations=20),
        )
        assert workflow.version == "1.0.0"
        assert workflow.context.mode == "explicit"
        assert workflow.limits.max_iterations == 20

    def test_metadata_defaults_to_empty_dict(self) -> None:
        """Test that metadata defaults to empty dict when not specified."""
        workflow = WorkflowDef(name="test", entry_point="agent1")
        assert workflow.metadata == {}

    def test_metadata_accepts_arbitrary_keys(self) -> None:
        """Test that metadata accepts any key-value pairs."""
        workflow = WorkflowDef(
            name="test",
            entry_point="agent1",
            metadata={
                "tracker": "ado",
                "project_url": "https://dev.azure.com/org/Project",
                "work_item_id": "1814",
                "nested": {"key": "value"},
                "count": 42,
            },
        )
        assert workflow.metadata["tracker"] == "ado"
        assert workflow.metadata["project_url"] == "https://dev.azure.com/org/Project"
        assert workflow.metadata["work_item_id"] == "1814"
        assert workflow.metadata["nested"] == {"key": "value"}
        assert workflow.metadata["count"] == 42

    def test_metadata_does_not_affect_other_fields(self) -> None:
        """Test that metadata is independent from input, context, etc."""
        workflow = WorkflowDef(
            name="test",
            entry_point="agent1",
            input={"goal": InputDef(type="string")},
            metadata={"tracker": "ado"},
        )
        assert workflow.metadata == {"tracker": "ado"}
        assert "goal" in workflow.input
        # Metadata and input are completely separate
        assert "tracker" not in workflow.input
        assert "goal" not in workflow.metadata


class TestWorkflowConfig:
    """Tests for WorkflowConfig model."""

    def test_minimal_config(self) -> None:
        """Test minimal valid workflow configuration."""
        config = WorkflowConfig(
            workflow=WorkflowDef(name="test", entry_point="agent1"),
            agents=[
                AgentDef(name="agent1", model="gpt-4", prompt="Hello", routes=[RouteDef(to="$end")])
            ],
        )
        assert config.workflow.name == "test"
        assert len(config.agents) == 1

    def test_entry_point_validation(self) -> None:
        """Test that entry_point must exist in agents."""
        with pytest.raises(ValidationError) as exc_info:
            WorkflowConfig(
                workflow=WorkflowDef(name="test", entry_point="nonexistent"),
                agents=[AgentDef(name="agent1", model="gpt-4", prompt="Hello")],
            )
        assert "entry_point" in str(exc_info.value)
        assert "nonexistent" in str(exc_info.value)

    def test_route_target_validation(self) -> None:
        """Test that route targets must exist."""
        with pytest.raises(ValidationError) as exc_info:
            WorkflowConfig(
                workflow=WorkflowDef(name="test", entry_point="agent1"),
                agents=[
                    AgentDef(
                        name="agent1",
                        model="gpt-4",
                        prompt="Hello",
                        routes=[RouteDef(to="unknown_agent")],
                    )
                ],
            )
        assert "unknown_agent" in str(exc_info.value)

    def test_end_route_is_valid(self) -> None:
        """Test that $end is always a valid route target."""
        config = WorkflowConfig(
            workflow=WorkflowDef(name="test", entry_point="agent1"),
            agents=[
                AgentDef(name="agent1", model="gpt-4", prompt="Hello", routes=[RouteDef(to="$end")])
            ],
        )
        assert config.agents[0].routes[0].to == "$end"

    def test_multi_agent_routing(self) -> None:
        """Test routing between multiple agents."""
        config = WorkflowConfig(
            workflow=WorkflowDef(name="test", entry_point="agent1"),
            agents=[
                AgentDef(
                    name="agent1",
                    model="gpt-4",
                    prompt="Step 1",
                    routes=[RouteDef(to="agent2")],
                ),
                AgentDef(
                    name="agent2",
                    model="gpt-4",
                    prompt="Step 2",
                    routes=[RouteDef(to="$end")],
                ),
            ],
        )
        assert len(config.agents) == 2
        assert config.agents[0].routes[0].to == "agent2"

    def test_workflow_with_tools(self) -> None:
        """Test workflow with tools configuration."""
        config = WorkflowConfig(
            workflow=WorkflowDef(name="test", entry_point="agent1"),
            tools=["web_search", "calculator"],
            agents=[
                AgentDef(
                    name="agent1",
                    model="gpt-4",
                    prompt="Hello",
                    tools=["web_search"],
                    routes=[RouteDef(to="$end")],
                )
            ],
        )
        assert len(config.tools) == 2
        assert config.agents[0].tools == ["web_search"]

    def test_workflow_with_output(self) -> None:
        """Test workflow with output templates."""
        config = WorkflowConfig(
            workflow=WorkflowDef(name="test", entry_point="agent1"),
            agents=[
                AgentDef(name="agent1", model="gpt-4", prompt="Hello", routes=[RouteDef(to="$end")])
            ],
            output={
                "result": "{{ agent1.output }}",
                "summary": "Completed",
            },
        )
        assert len(config.output) == 2


class TestParallelGroup:
    """Tests for ParallelGroup model."""

    def test_valid_parallel_group(self) -> None:
        """Test creating a valid parallel group."""
        from conductor.config.schema import ParallelGroup

        group = ParallelGroup(
            name="research_group",
            agents=["agent1", "agent2"],
            description="Parallel research agents",
        )
        assert group.name == "research_group"
        assert len(group.agents) == 2
        assert group.failure_mode == "fail_fast"
        assert group.description == "Parallel research agents"

    def test_parallel_group_default_failure_mode(self) -> None:
        """Test that failure_mode defaults to fail_fast."""
        from conductor.config.schema import ParallelGroup

        group = ParallelGroup(name="test", agents=["a1", "a2"])
        assert group.failure_mode == "fail_fast"

    def test_parallel_group_all_failure_modes(self) -> None:
        """Test all valid failure modes."""
        from conductor.config.schema import ParallelGroup

        for mode in ["fail_fast", "continue_on_error", "all_or_nothing"]:
            group = ParallelGroup(name="test", agents=["a1", "a2"], failure_mode=mode)
            assert group.failure_mode == mode

    @pytest.mark.parametrize("mode", ["invalid", "collect_errors"])
    def test_parallel_group_invalid_failure_mode(self, mode: str) -> None:
        """Test that invalid failure mode raises error."""
        from conductor.config.schema import ParallelGroup

        with pytest.raises(ValidationError) as exc_info:
            ParallelGroup(name="test", agents=["a1", "a2"], failure_mode=mode)
        assert "failure_mode" in str(exc_info.value)

    def test_parallel_group_minimum_agents_validation(self) -> None:
        """Test that parallel groups require at least 2 agents."""
        from conductor.config.schema import ParallelGroup

        with pytest.raises(ValidationError) as exc_info:
            ParallelGroup(name="test", agents=["only_one"])
        assert "at least 2 agents" in str(exc_info.value)

    def test_parallel_group_empty_agents(self) -> None:
        """Test that parallel groups cannot have empty agents list."""
        from conductor.config.schema import ParallelGroup

        with pytest.raises(ValidationError) as exc_info:
            ParallelGroup(name="test", agents=[])
        assert "at least 2 agents" in str(exc_info.value)

    def test_parallel_group_many_agents(self) -> None:
        """Test parallel group with many agents."""
        from conductor.config.schema import ParallelGroup

        agents = [f"agent{i}" for i in range(10)]
        group = ParallelGroup(name="big_group", agents=agents)
        assert len(group.agents) == 10


class TestWorkflowConfigWithParallel:
    """Tests for WorkflowConfig with parallel groups."""

    def test_workflow_with_parallel_group(self) -> None:
        """Test workflow configuration with parallel group."""
        from conductor.config.schema import ParallelGroup

        config = WorkflowConfig(
            workflow=WorkflowDef(name="test", entry_point="parallel_group"),
            agents=[
                AgentDef(name="agent1", model="gpt-4", prompt="Task 1"),
                AgentDef(name="agent2", model="gpt-4", prompt="Task 2"),
            ],
            parallel=[ParallelGroup(name="parallel_group", agents=["agent1", "agent2"])],
        )
        assert len(config.parallel) == 1
        assert config.parallel[0].name == "parallel_group"

    def test_workflow_parallel_group_agent_validation(self) -> None:
        """Test that parallel groups must reference existing agents."""
        from conductor.config.schema import ParallelGroup

        with pytest.raises(ValidationError) as exc_info:
            WorkflowConfig(
                workflow=WorkflowDef(name="test", entry_point="agent1"),
                agents=[
                    AgentDef(name="agent1", model="gpt-4", prompt="Task 1"),
                ],
                parallel=[ParallelGroup(name="pg", agents=["agent1", "nonexistent"])],
            )
        assert "unknown agent 'nonexistent'" in str(exc_info.value).lower()

    def test_workflow_route_to_parallel_group(self) -> None:
        """Test routing from agent to parallel group."""
        from conductor.config.schema import ParallelGroup

        config = WorkflowConfig(
            workflow=WorkflowDef(name="test", entry_point="starter"),
            agents=[
                AgentDef(name="starter", model="gpt-4", prompt="Start", routes=[RouteDef(to="pg")]),
                AgentDef(name="agent1", model="gpt-4", prompt="Task 1"),
                AgentDef(name="agent2", model="gpt-4", prompt="Task 2"),
            ],
            parallel=[ParallelGroup(name="pg", agents=["agent1", "agent2"])],
        )
        assert config.agents[0].routes[0].to == "pg"

    def test_workflow_entry_point_can_be_parallel_group(self) -> None:
        """Test that entry_point can be a parallel group."""
        from conductor.config.schema import ParallelGroup

        config = WorkflowConfig(
            workflow=WorkflowDef(name="test", entry_point="pg"),
            agents=[
                AgentDef(name="agent1", model="gpt-4", prompt="Task 1"),
                AgentDef(name="agent2", model="gpt-4", prompt="Task 2"),
            ],
            parallel=[ParallelGroup(name="pg", agents=["agent1", "agent2"])],
        )
        assert config.workflow.entry_point == "pg"


class TestForEachDef:
    """Tests for ForEachDef model."""

    def test_minimal_for_each(self) -> None:
        """Test creating a minimal for-each group."""

        for_each = ForEachDef(
            name="analyzers",
            type="for_each",
            source="finder.output.kpis",
            **{"as": "kpi"},  # Using dict unpacking to work with Python keyword
            agent=AgentDef(name="analyzer", model="gpt-4", prompt="Analyze {{ kpi }}"),
        )
        assert for_each.name == "analyzers"
        assert for_each.type == "for_each"
        assert for_each.source == "finder.output.kpis"
        assert for_each.as_ == "kpi"
        assert for_each.agent.name == "analyzer"
        assert for_each.max_concurrent == 10  # Default
        assert for_each.failure_mode == "fail_fast"  # Default
        assert for_each.key_by is None
        assert for_each.routes == []

    def test_for_each_with_all_fields(self) -> None:
        """Test for-each group with all fields populated."""

        for_each = ForEachDef(
            name="processors",
            description="Process all items",
            type="for_each",
            source="collector.output.items",
            **{"as": "item"},
            agent=AgentDef(
                name="processor",
                model="gpt-4",
                prompt="Process {{ item.id }}",
                output={"result": OutputField(type="string")},
            ),
            max_concurrent=5,
            failure_mode="continue_on_error",
            key_by="item.id",
            routes=[RouteDef(to="next_step")],
        )
        assert for_each.description == "Process all items"
        assert for_each.max_concurrent == 5
        assert for_each.failure_mode == "continue_on_error"
        assert for_each.key_by == "item.id"
        assert len(for_each.routes) == 1

    def test_as_field_alias_serialization(self) -> None:
        """Test that 'as' field uses proper Pydantic v2 aliases."""

        for_each = ForEachDef(
            name="test",
            type="for_each",
            source="a.output.b",
            **{"as": "item"},
            agent=AgentDef(name="a", model="gpt-4", prompt="test"),
        )

        # Check that serialization uses "as" not "as_"
        serialized = for_each.model_dump(by_alias=True)
        assert "as" in serialized
        assert "as_" not in serialized
        assert serialized["as"] == "item"

        # Check that internal access uses as_
        assert for_each.as_ == "item"

    def test_as_field_alias_deserialization(self) -> None:
        """Test that 'as' field can be loaded from YAML-like dict."""

        # Simulate YAML loading with "as" key
        data = {
            "name": "test",
            "type": "for_each",
            "source": "a.output.b",
            "as": "item",  # This should map to as_ field
            "agent": {
                "name": "a",
                "model": "gpt-4",
                "prompt": "test",
            },
        }

        for_each = ForEachDef(**data)
        assert for_each.as_ == "item"

    def test_reserved_loop_variable_names_rejected(self) -> None:
        """Test that reserved loop variable names are rejected."""

        reserved_names = ["workflow", "context", "output", "_index", "_key"]

        for reserved in reserved_names:
            with pytest.raises(ValidationError) as exc_info:
                ForEachDef(
                    name="test",
                    type="for_each",
                    source="a.output.b",
                    **{"as": reserved},
                    agent=AgentDef(name="a", model="gpt-4", prompt="test"),
                )
            assert "conflicts with reserved name" in str(exc_info.value).lower()
            assert reserved in str(exc_info.value)

    def test_invalid_loop_variable_identifier(self) -> None:
        """Test that invalid Python identifiers are rejected for loop variables."""

        invalid_identifiers = ["123item", "item-name", "item name", ""]

        for invalid in invalid_identifiers:
            with pytest.raises(ValidationError) as exc_info:
                ForEachDef(
                    name="test",
                    type="for_each",
                    source="a.output.b",
                    **{"as": invalid},
                    agent=AgentDef(name="a", model="gpt-4", prompt="test"),
                )
            assert "valid Python identifier" in str(exc_info.value)

    def test_valid_loop_variable_names(self) -> None:
        """Test that valid loop variable names are accepted."""

        valid_names = ["item", "kpi", "user", "data_point", "x", "i"]

        for valid_name in valid_names:
            for_each = ForEachDef(
                name="test",
                type="for_each",
                source="a.output.b",
                **{"as": valid_name},
                agent=AgentDef(name="a", model="gpt-4", prompt="test"),
            )
            assert for_each.as_ == valid_name

    def test_source_format_validation_valid(self) -> None:
        """Test that valid source formats are accepted."""

        valid_sources = [
            "finder.output.kpis",
            "agent1.output.items",
            "collector.output.data.nested.field",
        ]

        for source in valid_sources:
            for_each = ForEachDef(
                name="test",
                type="for_each",
                source=source,
                **{"as": "item"},
                agent=AgentDef(name="a", model="gpt-4", prompt="test"),
            )
            assert for_each.source == source

    def test_source_format_validation_invalid(self) -> None:
        """Test that invalid source formats are rejected."""

        # Too few parts (need at least 3)
        invalid_sources = [
            "finder",  # 1 part
            "finder.output",  # 2 parts
            "123invalid.output.field",  # Invalid identifier
        ]

        for invalid_source in invalid_sources:
            with pytest.raises(ValidationError) as exc_info:
                ForEachDef(
                    name="test",
                    type="for_each",
                    source=invalid_source,
                    **{"as": "item"},
                    agent=AgentDef(name="a", model="gpt-4", prompt="test"),
                )
            assert (
                "invalid source format" in str(exc_info.value).lower()
                or "not a valid identifier" in str(exc_info.value).lower()
            )

    def test_max_concurrent_validation(self) -> None:
        """Test max_concurrent bounds validation."""

        # Too low
        with pytest.raises(ValidationError) as exc_info:
            ForEachDef(
                name="test",
                type="for_each",
                source="a.output.b",
                **{"as": "item"},
                agent=AgentDef(name="a", model="gpt-4", prompt="test"),
                max_concurrent=0,
            )
        assert any(
            e["loc"] == ("max_concurrent",) and e["type"] == "greater_than_equal"
            for e in exc_info.value.errors()
        )

        # Too high
        with pytest.raises(ValidationError) as exc_info:
            ForEachDef(
                name="test",
                type="for_each",
                source="a.output.b",
                **{"as": "item"},
                agent=AgentDef(name="a", model="gpt-4", prompt="test"),
                max_concurrent=101,
            )
        assert any(
            e["loc"] == ("max_concurrent",) and e["type"] == "less_than_equal"
            for e in exc_info.value.errors()
        )

        # Valid range
        for valid_max in [1, 10, 50, 100]:
            for_each = ForEachDef(
                name="test",
                type="for_each",
                source="a.output.b",
                **{"as": "item"},
                agent=AgentDef(name="a", model="gpt-4", prompt="test"),
                max_concurrent=valid_max,
            )
            assert for_each.max_concurrent == valid_max

    def test_failure_modes(self) -> None:
        """Test all failure modes are accepted."""

        failure_modes = ["fail_fast", "continue_on_error", "all_or_nothing", "collect_errors"]

        for mode in failure_modes:
            for_each = ForEachDef(
                name="test",
                type="for_each",
                source="a.output.b",
                **{"as": "item"},
                agent=AgentDef(name="a", model="gpt-4", prompt="test"),
                failure_mode=mode,  # type: ignore
            )
            assert for_each.failure_mode == mode

    def test_invalid_failure_mode(self) -> None:
        """Test that invalid failure modes are rejected."""

        with pytest.raises(ValidationError):
            ForEachDef(
                name="test",
                type="for_each",
                source="a.output.b",
                **{"as": "item"},
                agent=AgentDef(name="a", model="gpt-4", prompt="test"),
                failure_mode="invalid_mode",  # type: ignore
            )


class TestWorkflowConfigWithForEach:
    """Tests for WorkflowConfig with for-each groups."""

    def test_workflow_with_for_each_group(self) -> None:
        """Test creating workflow with for-each group."""

        config = WorkflowConfig(
            workflow=WorkflowDef(name="test", entry_point="finder"),
            agents=[
                AgentDef(
                    name="finder",
                    model="gpt-4",
                    prompt="Find items",
                    routes=[RouteDef(to="processors")],
                ),
                AgentDef(name="processor", model="gpt-4", prompt="Process {{ item }}"),
            ],
            for_each=[
                ForEachDef(
                    name="processors",
                    type="for_each",
                    source="finder.output.items",
                    **{"as": "item"},
                    agent=AgentDef(name="processor", model="gpt-4", prompt="Process"),
                ),
            ],
        )
        assert len(config.for_each) == 1
        assert config.for_each[0].name == "processors"

    def test_entry_point_can_be_for_each_group(self) -> None:
        """Test that entry_point can be a for-each group."""

        config = WorkflowConfig(
            workflow=WorkflowDef(name="test", entry_point="processors"),
            agents=[
                AgentDef(name="finder", model="gpt-4", prompt="Find"),
                AgentDef(name="processor", model="gpt-4", prompt="Process {{ item }}"),
            ],
            for_each=[
                ForEachDef(
                    name="processors",
                    type="for_each",
                    source="workflow.input.items",
                    **{"as": "item"},
                    agent=AgentDef(name="processor", model="gpt-4", prompt="Process"),
                ),
            ],
        )
        assert config.workflow.entry_point == "processors"

    def test_route_to_for_each_group(self) -> None:
        """Test routing from agent to for-each group."""

        config = WorkflowConfig(
            workflow=WorkflowDef(name="test", entry_point="finder"),
            agents=[
                AgentDef(
                    name="finder", model="gpt-4", prompt="Find", routes=[RouteDef(to="processors")]
                ),
                AgentDef(name="processor", model="gpt-4", prompt="Process"),
            ],
            for_each=[
                ForEachDef(
                    name="processors",
                    type="for_each",
                    source="finder.output.items",
                    **{"as": "item"},
                    agent=AgentDef(name="processor", model="gpt-4", prompt="Process"),
                ),
            ],
        )
        assert config.agents[0].routes[0].to == "processors"

    def test_route_from_for_each_group(self) -> None:
        """Test routing from for-each group to agent."""

        config = WorkflowConfig(
            workflow=WorkflowDef(name="test", entry_point="processors"),
            agents=[
                AgentDef(name="finder", model="gpt-4", prompt="Find"),
                AgentDef(name="aggregator", model="gpt-4", prompt="Aggregate"),
            ],
            for_each=[
                ForEachDef(
                    name="processors",
                    type="for_each",
                    source="workflow.input.items",
                    **{"as": "item"},
                    agent=AgentDef(name="processor", model="gpt-4", prompt="Process"),
                    routes=[RouteDef(to="aggregator")],
                ),
            ],
        )
        assert config.for_each[0].routes[0].to == "aggregator"

    def test_invalid_route_target_from_for_each(self) -> None:
        """Test that invalid route targets from for-each groups are rejected."""

        with pytest.raises(ValidationError) as exc_info:
            WorkflowConfig(
                workflow=WorkflowDef(name="test", entry_point="processors"),
                agents=[
                    AgentDef(name="processor", model="gpt-4", prompt="Process"),
                ],
                for_each=[
                    ForEachDef(
                        name="processors",
                        type="for_each",
                        source="workflow.input.items",
                        **{"as": "item"},
                        agent=AgentDef(name="processor", model="gpt-4", prompt="Process"),
                        routes=[RouteDef(to="nonexistent")],
                    ),
                ],
            )
        assert "unknown target" in str(exc_info.value).lower()

    def test_nested_for_each_prohibited(self) -> None:
        """Test that nested for-each groups are prohibited."""

        # This should fail because inner_processors is a for-each group
        # and we're trying to reference it in another for-each group's agent
        with pytest.raises(ValidationError) as exc_info:
            WorkflowConfig(
                workflow=WorkflowDef(name="test", entry_point="outer"),
                agents=[
                    AgentDef(name="processor", model="gpt-4", prompt="Process"),
                ],
                for_each=[
                    ForEachDef(
                        name="outer",
                        type="for_each",
                        source="workflow.input.items",
                        **{"as": "item"},
                        # Trying to use another for-each group as the agent
                        agent=AgentDef(name="inner_processors", model="gpt-4", prompt="Process"),
                    ),
                    ForEachDef(
                        name="inner_processors",
                        type="for_each",
                        source="workflow.input.items",
                        **{"as": "inner"},
                        agent=AgentDef(name="processor", model="gpt-4", prompt="Process"),
                    ),
                ],
            )
        assert "nested for-each groups are not allowed" in str(exc_info.value).lower()


class TestAgentDefReasoning:
    """Tests for the reasoning field on AgentDef."""

    @pytest.mark.parametrize("effort", ["low", "medium", "high", "xhigh", "max"])
    def test_accepts_valid_effort(self, effort: str) -> None:
        """Test that AgentDef accepts each valid effort level."""
        agent = AgentDef(name="a", model="gpt-4", prompt="test", reasoning={"effort": effort})
        assert agent.reasoning is not None
        assert agent.reasoning.effort == effort

    @pytest.mark.parametrize("effort", ["none", "ultra", 42])
    def test_rejects_invalid_effort(self, effort: object) -> None:
        """Test that invalid effort values raise ValidationError."""
        with pytest.raises(ValidationError):
            AgentDef(
                name="a",
                model="gpt-4",
                prompt="test",
                reasoning={"effort": effort},  # type: ignore[arg-type]
            )

    def test_reasoning_defaults_to_none(self) -> None:
        """Test that reasoning defaults to None when omitted."""
        agent = AgentDef(name="x", model="gpt-4", prompt="test")
        assert agent.reasoning is None

    def test_explicit_reasoning_none_is_valid(self) -> None:
        """Test that explicitly passing reasoning=None is valid."""
        agent = AgentDef(name="x", model="gpt-4", prompt="test", reasoning=None)
        assert agent.reasoning is None

    def test_reasoning_accepts_reasoning_config_instance(self) -> None:
        """Test that a ReasoningConfig instance is accepted."""
        agent = AgentDef(
            name="a",
            model="gpt-4",
            prompt="test",
            reasoning=ReasoningConfig(effort="high"),
        )
        assert agent.reasoning is not None
        assert agent.reasoning.effort == "high"

    def test_default_agent_type_accepts_reasoning(self) -> None:
        """Test that default (None) agent type accepts reasoning."""
        agent = AgentDef(name="a", model="gpt-4", prompt="test", reasoning={"effort": "medium"})
        assert agent.type == "agent"
        assert agent.reasoning is not None
        assert agent.reasoning.effort == "medium"

    def test_explicit_agent_type_accepts_reasoning(self) -> None:
        """Test that type='agent' accepts reasoning."""
        agent = AgentDef(
            name="a",
            type="agent",
            model="gpt-4",
            prompt="test",
            reasoning={"effort": "low"},
        )
        assert agent.reasoning is not None
        assert agent.reasoning.effort == "low"

    def test_human_gate_with_reasoning_raises(self) -> None:
        """Test that human_gate agents cannot have reasoning."""
        with pytest.raises(ValidationError) as exc_info:
            HumanGateStepDef.model_validate(
                {
                    "name": "gate1",
                    "prompt": "Choose:",
                    "options": [GateOption(label="Ok", value="ok", route="next")],
                    "reasoning": {"effort": "low"},
                }
            )
        _assert_extra_forbidden(exc_info, "reasoning")

    def test_script_with_reasoning_raises(self) -> None:
        """Test that script agents cannot have reasoning."""
        with pytest.raises(ValidationError) as exc_info:
            ScriptStepDef.model_validate(
                {
                    "name": "s",
                    "command": "echo hello",
                    "reasoning": {"effort": "high"},
                }
            )
        _assert_extra_forbidden(exc_info, "reasoning")

    def test_workflow_with_reasoning_raises(self) -> None:
        """Test that workflow agents cannot have reasoning."""
        with pytest.raises(ValidationError) as exc_info:
            WorkflowStepDef.model_validate(
                {
                    "name": "w",
                    "workflow": "./sub.yaml",
                    "reasoning": {"effort": "medium"},
                }
            )
        _assert_extra_forbidden(exc_info, "reasoning")


class TestAgentDefReasoningTemplating:
    """Tests for templated ``reasoning.effort`` (#262 — defer to runtime)."""

    def test_templated_effort_deferred(self) -> None:
        """A ``{{ }}`` effort is accepted at load and preserved verbatim."""
        agent = AgentDef(
            name="a",
            model="gpt-4",
            prompt="test",
            reasoning={"effort": "{{ workflow.input.eff }}"},
        )
        assert agent.reasoning is not None
        # Not coerced or rejected at schema time — deferred to runtime.
        assert agent.reasoning.effort == "{{ workflow.input.eff }}"

    def test_templated_effort_with_surrounding_text_deferred(self) -> None:
        """A template embedded in other text is still deferred (any ``{{``)."""
        agent = AgentDef(
            name="a",
            model="gpt-4",
            prompt="test",
            reasoning={"effort": "{{ workflow.input.eff }}-ish"},
        )
        assert agent.reasoning is not None
        assert agent.reasoning.effort == "{{ workflow.input.eff }}-ish"

    def test_statement_style_effort_template_deferred(self) -> None:
        """A ``{% %}`` statement template is deferred (matches executor guard).

        The executor renders effort on ``{{`` or ``{%``; the schema must defer
        the same set so a conditional like ``{% if %}…{% endif %}`` is not
        rejected at load (dual-RD opus P2-2).
        """
        tmpl = "{% if workflow.input.heavy %}xhigh{% else %}low{% endif %}"
        agent = AgentDef(
            name="a",
            model="gpt-4",
            prompt="test",
            reasoning={"effort": tmpl},
        )
        assert agent.reasoning is not None
        assert agent.reasoning.effort == tmpl

    @pytest.mark.parametrize("effort", ["ultra", "none", "extreme"])
    def test_literal_invalid_effort_still_rejected(self, effort: str) -> None:
        """A non-templated invalid literal still raises at schema time."""
        with pytest.raises(ValidationError):
            AgentDef(
                name="a",
                model="gpt-4",
                prompt="test",
                reasoning={"effort": effort},  # type: ignore[arg-type]
            )

    def test_human_gate_with_templated_reasoning_still_raises(self) -> None:
        """human_gate forbids reasoning even when the effort is templated.

        A template string is still "not None", so the per-type ban applies.
        """
        with pytest.raises(ValidationError) as exc_info:
            HumanGateStepDef.model_validate(
                {
                    "name": "gate1",
                    "prompt": "Choose:",
                    "options": [GateOption(label="Ok", value="ok", route="next")],
                    "reasoning": {"effort": "{{ workflow.input.eff }}"},
                }
            )
        _assert_extra_forbidden(exc_info, "reasoning")


class TestAgentDefValidator:
    """Tests for the validator field on AgentDef."""

    def test_accepts_minimal_validator(self) -> None:
        """Test that a default agent accepts a minimal validator block."""
        agent = AgentDef(
            name="a",
            model="gpt-4",
            prompt="test",
            validator={"criteria": "Output must cite a real source."},
        )
        assert agent.validator is not None
        assert agent.validator.criteria == "Output must cite a real source."
        assert agent.validator.model is None
        assert agent.validator.max_retries == 1

    def test_accepts_validator_config_instance(self) -> None:
        """Test that a ValidatorConfig instance is accepted."""
        agent = AgentDef(
            name="a",
            model="gpt-4",
            prompt="test",
            validator=ValidatorConfig(criteria="Check it", model="cheap-model", max_retries=0),
        )
        assert agent.validator is not None
        assert agent.validator.model == "cheap-model"
        assert agent.validator.max_retries == 0

    def test_validator_defaults_to_none(self) -> None:
        """Test that validator defaults to None when omitted."""
        agent = AgentDef(name="x", model="gpt-4", prompt="test")
        assert agent.validator is None

    def test_explicit_agent_type_accepts_validator(self) -> None:
        """Test that type='agent' accepts validator."""
        agent = AgentDef(
            name="a",
            type="agent",
            model="gpt-4",
            prompt="test",
            validator={"criteria": "Be correct"},
        )
        assert agent.validator is not None

    def test_empty_criteria_rejected(self) -> None:
        """Test that blank criteria is rejected."""
        with pytest.raises(ValidationError) as exc_info:
            AgentDef(
                name="a",
                model="gpt-4",
                prompt="test",
                validator={"criteria": "   "},
            )
        assert "non-empty string" in str(exc_info.value)

    def test_missing_criteria_rejected(self) -> None:
        """Test that criteria is required."""
        with pytest.raises(ValidationError):
            AgentDef(
                name="a",
                model="gpt-4",
                prompt="test",
                validator={"model": "gpt-4"},  # type: ignore[arg-type]
            )

    @pytest.mark.parametrize("retries", [0, 1])
    def test_accepts_max_retries_zero_and_one(self, retries: int) -> None:
        """Test that max_retries of 0 and 1 are accepted."""
        agent = AgentDef(
            name="a",
            model="gpt-4",
            prompt="test",
            validator={"criteria": "Check", "max_retries": retries},
        )
        assert agent.validator is not None
        assert agent.validator.max_retries == retries

    @pytest.mark.parametrize("retries", [2, 3, 10])
    def test_rejects_max_retries_above_one(self, retries: int) -> None:
        """Test that max_retries > 1 is rejected (hard cap at 1)."""
        with pytest.raises(ValidationError):
            AgentDef(
                name="a",
                model="gpt-4",
                prompt="test",
                validator={"criteria": "Check", "max_retries": retries},
            )

    def test_rejects_negative_max_retries(self) -> None:
        """Test that negative max_retries is rejected."""
        with pytest.raises(ValidationError):
            AgentDef(
                name="a",
                model="gpt-4",
                prompt="test",
                validator={"criteria": "Check", "max_retries": -1},
            )

    def test_unknown_validator_field_rejected(self) -> None:
        """Test that a typo'd validator key is rejected (extra='forbid')."""
        with pytest.raises(ValidationError):
            AgentDef(
                name="a",
                model="gpt-4",
                prompt="test",
                validator={"criteria": "Check", "max_retreis": 1},  # typo
            )

    def test_human_gate_with_validator_raises(self) -> None:
        """Test that human_gate agents cannot have validator."""
        with pytest.raises(ValidationError) as exc_info:
            HumanGateStepDef.model_validate(
                {
                    "name": "gate1",
                    "prompt": "Choose:",
                    "options": [GateOption(label="Ok", value="ok", route="next")],
                    "validator": {"criteria": "Check"},
                }
            )
        _assert_extra_forbidden(exc_info, "validator")

    def test_script_with_validator_raises(self) -> None:
        """Test that script agents cannot have validator."""
        with pytest.raises(ValidationError) as exc_info:
            ScriptStepDef.model_validate(
                {
                    "name": "s",
                    "command": "echo hello",
                    "validator": {"criteria": "Check"},
                }
            )
        _assert_extra_forbidden(exc_info, "validator")

    def test_workflow_with_validator_raises(self) -> None:
        """Test that workflow agents cannot have validator."""
        with pytest.raises(ValidationError) as exc_info:
            WorkflowStepDef.model_validate(
                {
                    "name": "w",
                    "workflow": "./sub.yaml",
                    "validator": {"criteria": "Check"},
                }
            )
        _assert_extra_forbidden(exc_info, "validator")

    def test_wait_with_validator_raises(self) -> None:
        """Test that wait agents cannot have validator."""
        with pytest.raises(ValidationError) as exc_info:
            WaitStepDef.model_validate(
                {
                    "name": "w",
                    "duration": "5s",
                    "validator": {"criteria": "Check"},
                }
            )
        _assert_extra_forbidden(exc_info, "validator")

    def test_set_with_validator_raises(self) -> None:
        """Test that set agents cannot have validator."""
        with pytest.raises(ValidationError) as exc_info:
            SetStepDef.model_validate(
                {
                    "name": "s",
                    "value": "{{ workflow.input.x }}",
                    "validator": {"criteria": "Check"},
                }
            )
        _assert_extra_forbidden(exc_info, "validator")

    def test_terminate_with_validator_raises(self) -> None:
        """Test that terminate agents cannot have validator."""
        with pytest.raises(ValidationError) as exc_info:
            TerminateStepDef.model_validate(
                {
                    "name": "t",
                    "status": "success",
                    "reason": "done",
                    "validator": {"criteria": "Check"},
                }
            )
        _assert_extra_forbidden(exc_info, "validator")


class TestRuntimeConfigDefaultReasoningEffort:
    """Tests for default_reasoning_effort on RuntimeConfig."""

    def test_default_is_none(self) -> None:
        """Test that default_reasoning_effort defaults to None."""
        config = RuntimeConfig()
        assert config.default_reasoning_effort is None

    def test_explicit_none_is_valid(self) -> None:
        """Test that explicitly passing None is valid."""
        config = RuntimeConfig(default_reasoning_effort=None)
        assert config.default_reasoning_effort is None

    @pytest.mark.parametrize("effort", ["low", "medium", "high", "xhigh", "max"])
    def test_accepts_valid_effort(self, effort: str) -> None:
        """Test that each valid effort level is accepted."""
        config = RuntimeConfig(default_reasoning_effort=effort)  # type: ignore[arg-type]
        assert config.default_reasoning_effort == effort

    @pytest.mark.parametrize("effort", ["none", "extreme", 42, ""])
    def test_rejects_invalid_effort(self, effort: object) -> None:
        """Test that invalid effort values raise ValidationError."""
        with pytest.raises(ValidationError):
            RuntimeConfig(default_reasoning_effort=effort)  # type: ignore[arg-type]


class TestRetryPolicyMaxParseRecoveryAttempts:
    """Tests for RetryPolicy.max_parse_recovery_attempts field."""

    def test_max_parse_recovery_zero_valid(self) -> None:
        """max_parse_recovery_attempts: 0 disables parse recovery."""
        from conductor.config.schema import RetryPolicy

        policy = RetryPolicy(max_parse_recovery_attempts=0)
        assert policy.max_parse_recovery_attempts == 0

    def test_max_parse_recovery_ten_valid(self) -> None:
        """max_parse_recovery_attempts: 10 is the upper bound."""
        from conductor.config.schema import RetryPolicy

        policy = RetryPolicy(max_parse_recovery_attempts=10)
        assert policy.max_parse_recovery_attempts == 10

    def test_max_parse_recovery_negative_rejected(self) -> None:
        """max_parse_recovery_attempts: -1 is rejected."""
        from conductor.config.schema import RetryPolicy

        with pytest.raises(ValidationError):
            RetryPolicy(max_parse_recovery_attempts=-1)

    def test_max_parse_recovery_eleven_rejected(self) -> None:
        """max_parse_recovery_attempts: 11 exceeds the upper bound."""
        from conductor.config.schema import RetryPolicy

        with pytest.raises(ValidationError):
            RetryPolicy(max_parse_recovery_attempts=11)

    def test_max_parse_recovery_omitted_defaults_to_none(self) -> None:
        """Omitting max_parse_recovery_attempts defaults to None (provider default)."""
        from conductor.config.schema import RetryPolicy

        policy = RetryPolicy()
        assert policy.max_parse_recovery_attempts is None


class TestAgentDefContextTier:
    """Tests for the context_tier field on AgentDef."""

    @pytest.mark.parametrize("tier", ["default", "long_context"])
    def test_accepts_valid_tier(self, tier: str) -> None:
        """Test that AgentDef accepts each valid context tier."""
        agent = AgentDef(name="a", model="gpt-4", prompt="test", context_tier=tier)  # type: ignore[arg-type]
        assert agent.context_tier == tier

    @pytest.mark.parametrize("tier", ["1m", "huge", 42, ""])
    def test_rejects_invalid_tier(self, tier: object) -> None:
        """Test that invalid context_tier values raise ValidationError."""
        with pytest.raises(ValidationError):
            AgentDef(
                name="a",
                model="gpt-4",
                prompt="test",
                context_tier=tier,  # type: ignore[arg-type]
            )

    def test_context_tier_defaults_to_none(self) -> None:
        """Test that context_tier defaults to None when omitted."""
        agent = AgentDef(name="x", model="gpt-4", prompt="test")
        assert agent.context_tier is None

    def test_context_tier_composes_with_reasoning(self) -> None:
        """Test that context_tier and reasoning can be set together."""
        agent = AgentDef(
            name="a",
            model="claude-opus-4.8",
            prompt="test",
            context_tier="long_context",
            reasoning={"effort": "high"},
        )
        assert agent.context_tier == "long_context"
        assert agent.reasoning is not None
        assert agent.reasoning.effort == "high"

    def test_human_gate_with_context_tier_raises(self) -> None:
        """Test that human_gate agents cannot have context_tier."""
        with pytest.raises(ValidationError) as exc_info:
            HumanGateStepDef.model_validate(
                {
                    "name": "g",
                    "prompt": "Approve?",
                    "options": [GateOption(label="Ok", value="ok", route="next")],
                    "context_tier": "long_context",
                }
            )
        _assert_extra_forbidden(exc_info, "context_tier")

    def test_script_with_context_tier_raises(self) -> None:
        """Test that script agents cannot have context_tier."""
        with pytest.raises(ValidationError) as exc_info:
            ScriptStepDef.model_validate(
                {
                    "name": "s",
                    "command": "echo hi",
                    "context_tier": "long_context",
                }
            )
        _assert_extra_forbidden(exc_info, "context_tier")

    def test_workflow_with_context_tier_raises(self) -> None:
        """Test that workflow agents cannot have context_tier."""
        with pytest.raises(ValidationError) as exc_info:
            WorkflowStepDef.model_validate(
                {
                    "name": "w",
                    "workflow": "./sub.yaml",
                    "context_tier": "long_context",
                }
            )
        _assert_extra_forbidden(exc_info, "context_tier")

    def test_wait_with_context_tier_raises(self) -> None:
        """Test that wait agents cannot have context_tier."""
        with pytest.raises(ValidationError) as exc_info:
            WaitStepDef.model_validate(
                {"name": "w", "duration": "1s", "context_tier": "long_context"}
            )
        _assert_extra_forbidden(exc_info, "context_tier")

    def test_set_with_context_tier_raises(self) -> None:
        """Test that set agents cannot have context_tier."""
        with pytest.raises(ValidationError) as exc_info:
            SetStepDef.model_validate({"name": "s", "value": "42", "context_tier": "long_context"})
        _assert_extra_forbidden(exc_info, "context_tier")

    def test_terminate_with_context_tier_raises(self) -> None:
        """Test that terminate agents cannot have context_tier."""
        with pytest.raises(ValidationError) as exc_info:
            TerminateStepDef.model_validate(
                {
                    "name": "t",
                    "status": "success",
                    "reason": "done",
                    "context_tier": "long_context",
                }
            )
        _assert_extra_forbidden(exc_info, "context_tier")


class TestAgentDefContextTierTemplating:
    """Tests for templated ``context_tier`` (#262 — defer to runtime)."""

    def test_templated_context_tier_deferred(self) -> None:
        """A ``{{ }}`` context_tier is accepted at load and preserved."""
        agent = AgentDef(
            name="a",
            model="gpt-4",
            prompt="test",
            context_tier="{{ workflow.input.tier }}",
        )
        # Not coerced or rejected at schema time — deferred to runtime.
        assert agent.context_tier == "{{ workflow.input.tier }}"

    def test_statement_style_context_tier_template_deferred(self) -> None:
        """A ``{% %}`` statement template is deferred (matches executor guard).

        The executor renders context_tier on ``{{`` or ``{%``; the schema must
        defer the same set so a conditional is not rejected at load (dual-RD
        opus P2-2).
        """
        tmpl = "{% if workflow.input.heavy %}long_context{% else %}default{% endif %}"
        agent = AgentDef(
            name="a",
            model="gpt-4",
            prompt="test",
            context_tier=tmpl,
        )
        assert agent.context_tier == tmpl

    @pytest.mark.parametrize("tier", ["1m", "huge", "long-context"])
    def test_literal_invalid_tier_still_rejected(self, tier: str) -> None:
        """A non-templated invalid literal still raises at schema time."""
        with pytest.raises(ValidationError):
            AgentDef(
                name="a",
                model="gpt-4",
                prompt="test",
                context_tier=tier,  # type: ignore[arg-type]
            )

    def test_human_gate_with_templated_context_tier_still_raises(self) -> None:
        """human_gate forbids context_tier even when it is templated.

        A template string is still "not None", so the per-type ban applies.
        """
        with pytest.raises(ValidationError) as exc_info:
            HumanGateStepDef.model_validate(
                {
                    "name": "g",
                    "prompt": "Approve?",
                    "options": [GateOption(label="Ok", value="ok", route="next")],
                    "context_tier": "{{ workflow.input.tier }}",
                }
            )
        _assert_extra_forbidden(exc_info, "context_tier")


class TestRuntimeConfigDefaultContextTier:
    """Tests for default_context_tier on RuntimeConfig."""

    def test_default_is_none(self) -> None:
        """Test that default_context_tier defaults to None."""
        config = RuntimeConfig()
        assert config.default_context_tier is None

    def test_explicit_none_is_valid(self) -> None:
        """Test that explicitly passing None is valid."""
        config = RuntimeConfig(default_context_tier=None)
        assert config.default_context_tier is None

    @pytest.mark.parametrize("tier", ["default", "long_context"])
    def test_accepts_valid_tier(self, tier: str) -> None:
        """Test that each valid context tier is accepted."""
        config = RuntimeConfig(default_context_tier=tier)  # type: ignore[arg-type]
        assert config.default_context_tier == tier

    @pytest.mark.parametrize("tier", ["1m", "huge", 42, ""])
    def test_rejects_invalid_tier(self, tier: object) -> None:
        """Test that invalid context tier values raise ValidationError."""
        with pytest.raises(ValidationError):
            RuntimeConfig(default_context_tier=tier)  # type: ignore[arg-type]


class TestExtraFieldsForbidden:
    """Tests that workflow models reject unknown fields.

    Regression tests for https://github.com/microsoft/conductor/issues/140 —
    misnesting `parallel:` or `for_each:` inside an `agents:` item used to
    silently drop the field, leaving a wrapper agent with no model/prompt
    that failed obscurely at the provider.
    """

    def test_agentdef_misnested_parallel_rejected(self) -> None:
        """An `agents:` item with a nested `parallel:` field is rejected."""
        with pytest.raises(ValidationError) as exc_info:
            AgentDef.model_validate(
                {
                    "name": "review_group",
                    "parallel": ["technical_reviewer", "readability_reviewer"],
                    "failure_mode": "fail_fast",
                    "routes": [{"to": "$end"}],
                }
            )
        errors = exc_info.value.errors()
        # The unknown field must be reported by Pydantic's extra_forbidden
        assert any(
            err["type"] == "extra_forbidden" and "parallel" in err["loc"] for err in errors
        ), f"Expected extra_forbidden error for 'parallel', got: {errors}"

    def test_agentdef_misnested_for_each_rejected(self) -> None:
        """An `agents:` item with a nested `for_each:` field is rejected."""
        with pytest.raises(ValidationError) as exc_info:
            AgentDef.model_validate(
                {
                    "name": "fanout",
                    "for_each": [{"name": "x", "type": "for_each"}],
                }
            )
        errors = exc_info.value.errors()
        assert any(
            err["type"] == "extra_forbidden" and "for_each" in err["loc"] for err in errors
        ), f"Expected extra_forbidden error for 'for_each', got: {errors}"

    def test_agentdef_typo_field_rejected(self) -> None:
        """A typo'd field on an agent is rejected (e.g., `prmpt` instead of `prompt`)."""
        with pytest.raises(ValidationError) as exc_info:
            AgentDef.model_validate(
                {
                    "name": "answerer",
                    "model": "claude-haiku-4.5",
                    "prmpt": "Answer the question.",
                }
            )
        errors = exc_info.value.errors()
        assert any(err["type"] == "extra_forbidden" and "prmpt" in err["loc"] for err in errors), (
            f"Expected extra_forbidden error for 'prmpt', got: {errors}"
        )

    def test_parallel_group_extra_field_rejected(self) -> None:
        """An unknown field on a ParallelGroup is rejected."""
        with pytest.raises(ValidationError) as exc_info:
            from conductor.config.schema import ParallelGroup

            ParallelGroup.model_validate(
                {
                    "name": "g",
                    "agents": ["a", "b"],
                    "fail_fast": True,  # typo: actually `failure_mode`
                }
            )
        errors = exc_info.value.errors()
        assert any(err["type"] == "extra_forbidden" for err in errors)

    def test_workflow_config_top_level_extra_field_rejected(self) -> None:
        """An unknown top-level workflow field is rejected (catches `agent:` typo etc.)."""
        from conductor.config.schema import ParallelGroup  # noqa: F401

        with pytest.raises(ValidationError) as exc_info:
            WorkflowConfig.model_validate(
                {
                    "workflow": {"name": "x", "version": "1", "entry_point": "a"},
                    "agents": [{"name": "a", "model": "m", "prompt": "p"}],
                    "agnts": [],  # typo
                }
            )
        errors = exc_info.value.errors()
        assert any(err["type"] == "extra_forbidden" and "agnts" in err["loc"] for err in errors), (
            f"Expected extra_forbidden error for 'agnts', got: {errors}"
        )

    def test_workflowdef_typo_field_rejected(self) -> None:
        """A typo'd field on the `workflow:` block is rejected.

        Without `extra="forbid"` on WorkflowDef, typos like `entery_point:` or
        `limts:` are silently dropped, leaving the user's intent ignored.
        """
        with pytest.raises(ValidationError) as exc_info:
            WorkflowDef.model_validate(
                {
                    "name": "demo",
                    "entry_point": "a",
                    "entery_point": "b",  # typo
                }
            )
        errors = exc_info.value.errors()
        assert any(
            err["type"] == "extra_forbidden" and "entery_point" in err["loc"] for err in errors
        ), f"Expected extra_forbidden error for 'entery_point', got: {errors}"

    def test_routedef_typo_when_rejected(self) -> None:
        """A typo'd `when:` on a route is rejected.

        Without `extra="forbid"` on RouteDef, `whn:` was silently dropped and
        `route.when` defaulted to `None`, turning a conditional route into an
        unconditional one — a workflow-semantics bug nearly impossible to debug.
        """
        with pytest.raises(ValidationError) as exc_info:
            RouteDef.model_validate(
                {
                    "to": "next_agent",
                    "whn": "output.score > 5",  # typo for `when`
                }
            )
        errors = exc_info.value.errors()
        assert any(err["type"] == "extra_forbidden" and "whn" in err["loc"] for err in errors), (
            f"Expected extra_forbidden error for 'whn', got: {errors}"
        )


class TestTerminateAgent:
    """Tests for ``type: terminate`` step schema validation (issue #219).

    Terminate steps are terminal nodes that end the workflow with an explicit
    ``status`` and ``reason``. The schema must:

    - Accept ``status`` (``success`` | ``failed``), ``reason``, and optional
      ``output_template`` only when ``type == "terminate"``.
    - Reject those fields on any other step type (avoids silent misuse on a
      regular agent).
    - Reject every field that doesn't make sense for a terminal step (routes,
      tools, output, prompt, model, provider, etc.) so authoring errors fail
      fast.
    """

    def test_valid_terminate_success(self) -> None:
        a = TerminateStepDef(name="ok", status="success", reason="done")
        assert a.type == "terminate"
        assert a.status == "success"
        assert a.reason == "done"
        assert a.output_template is None

    def test_valid_terminate_failed_with_output_template(self) -> None:
        a = TerminateStepDef(
            name="abort",
            status="failed",
            reason="Refusing to run on unsafe input",
            output_template={"result": "aborted", "reason": "{{ precheck.output.reason }}"},
        )
        assert a.status == "failed"
        assert a.output_template == {
            "result": "aborted",
            "reason": "{{ precheck.output.reason }}",
        }

    def test_missing_status_rejected(self) -> None:
        with pytest.raises(ValidationError) as exc_info:
            TerminateStepDef(name="x", reason="needed")
        assert "status" in str(exc_info.value).lower()

    def test_missing_reason_rejected(self) -> None:
        with pytest.raises(ValidationError) as exc_info:
            TerminateStepDef(name="x", status="success")
        assert "reason" in str(exc_info.value).lower()

    def test_empty_reason_rejected(self) -> None:
        with pytest.raises(ValidationError) as exc_info:
            TerminateStepDef(name="x", status="success", reason="   ")
        assert "reason" in str(exc_info.value).lower()

    def test_invalid_status_rejected(self) -> None:
        with pytest.raises(ValidationError):
            TerminateStepDef(name="x", status="maybe", reason="x")

    def test_routes_rejected_on_terminate(self) -> None:
        """Terminate ends the workflow; outbound routes would be unreachable."""
        with pytest.raises(ValidationError) as exc_info:
            TerminateStepDef(
                name="x",
                status="success",
                reason="r",
                routes=[RouteDef(to="$end")],
            )
        assert "routes" in str(exc_info.value).lower()

    def test_tools_rejected_on_terminate(self) -> None:
        with pytest.raises(ValidationError) as exc_info:
            TerminateStepDef(name="x", status="success", reason="r", tools=["foo"])
        assert "tools" in str(exc_info.value).lower()

    def test_output_rejected_on_terminate(self) -> None:
        """`output:` is for agent schemas; terminate uses `output_template:` instead."""
        with pytest.raises(ValidationError) as exc_info:
            TerminateStepDef(
                name="x",
                status="success",
                reason="r",
                output={"k": OutputField(type="string")},
            )
        assert "output" in str(exc_info.value).lower()

    def test_prompt_rejected_on_terminate(self) -> None:
        with pytest.raises(ValidationError) as exc_info:
            TerminateStepDef(name="x", status="success", reason="r", prompt="hi")
        assert "prompt" in str(exc_info.value).lower()

    def test_model_rejected_on_terminate(self) -> None:
        with pytest.raises(ValidationError) as exc_info:
            TerminateStepDef(name="x", status="success", reason="r", model="claude")
        assert "model" in str(exc_info.value).lower()

    def test_command_rejected_on_terminate(self) -> None:
        with pytest.raises(ValidationError) as exc_info:
            TerminateStepDef(name="x", status="success", reason="r", command="echo")
        assert "command" in str(exc_info.value).lower()

    def test_workflow_rejected_on_terminate(self) -> None:
        with pytest.raises(ValidationError) as exc_info:
            TerminateStepDef(
                name="x",
                status="success",
                reason="r",
                workflow="./sub.yaml",
            )
        assert "workflow" in str(exc_info.value).lower()

    @pytest.mark.parametrize("forbidden_field", ["status", "reason", "output_template"])
    def test_terminate_fields_rejected_on_regular_agent(self, forbidden_field: str) -> None:
        """`status`, `reason`, `output_template` only make sense on `type: terminate`.

        Without this guard, an author who forgot to add `type: terminate` would
        silently get a regular agent that ignores these fields entirely — a
        subtle bug that breaks the workflow without any error surfaced.
        """
        payload: dict[str, object] = {"name": "a"}
        if forbidden_field == "output_template":
            payload[forbidden_field] = {"k": "{{ a.output }}"}
        else:
            payload[forbidden_field] = "success" if forbidden_field == "status" else "r"
        with pytest.raises(ValidationError) as exc_info:
            AgentDef.model_validate(payload)
        assert forbidden_field in str(exc_info.value)

    @pytest.mark.parametrize("step_type", ["script", "workflow", "human_gate"])
    @pytest.mark.parametrize(
        "forbidden_field,field_value",
        [
            ("status", "success"),
            ("reason", "halt"),
            ("output_template", {"k": "{{ a.output }}"}),
        ],
    )
    def test_terminate_fields_rejected_on_other_step_types(
        self, step_type: str, forbidden_field: str, field_value: object
    ) -> None:
        """The terminate-only fields must trip on every non-terminate variant.

        Validated through the ``StepDef`` union so the concrete variant — not
        the LLM ``AgentDef`` — is what rejects the foreign field. The baseline
        payload is asserted valid first: without that, the rejection below
        could be caused by the variant simply not recognizing the payload at
        all, and would keep passing even if the variant started accepting
        terminate-only fields tomorrow.
        """
        payload: dict[str, object] = {"name": "a", "type": step_type}
        if step_type == "script":
            payload["command"] = "echo"
        elif step_type == "workflow":
            payload["workflow"] = "./sub.yaml"
        elif step_type == "human_gate":
            payload["prompt"] = "Pick"
            payload["options"] = [{"value": "x", "label": "X", "route": "$end"}]

        _STEP_DEF_ADAPTER.validate_python(payload)

        payload[forbidden_field] = field_value
        with pytest.raises(ValidationError) as exc_info:
            _STEP_DEF_ADAPTER.validate_python(payload)
        errors = exc_info.value.errors()
        assert any(
            err["type"] == "extra_forbidden" and err["loc"] == (step_type, forbidden_field)
            for err in errors
        ), f"Expected extra_forbidden at ({step_type!r}, {forbidden_field!r}), got: {errors}"

    def test_input_allowed_on_terminate(self) -> None:
        """Terminate steps may declare context inputs to drive Jinja rendering."""
        a = TerminateStepDef(
            name="x",
            status="success",
            reason="{{ precheck.output.reason }}",
            input=["precheck.output"],
        )
        assert a.input == ["precheck.output"]


class TestScriptStdinField:
    """The `stdin` field is exclusive to `type: script` (issue #18)."""

    def test_stdin_accepted_on_script(self) -> None:
        """A script step may declare a stdin payload template."""
        agent = ScriptStepDef(
            name="s",
            command="cat",
            stdin="{{ upstream.output.evaluations | tojson }}",
        )
        assert agent.stdin == "{{ upstream.output.evaluations | tojson }}"

    def test_stdin_empty_string_accepted_on_script(self) -> None:
        """An explicit empty stdin is valid (pipes immediate EOF), distinct from omission."""
        agent = ScriptStepDef(name="s", command="cat", stdin="")
        assert agent.stdin == ""

    def test_stdin_defaults_to_none(self) -> None:
        """Omitting stdin leaves it None (legacy inherit-stdin behavior)."""
        agent = ScriptStepDef(name="s", command="echo")
        assert agent.stdin is None

    @pytest.mark.parametrize(
        "step_class,valid_kwargs",
        [
            (AgentDef, {"name": "a"}),
            (
                HumanGateStepDef,
                {
                    "prompt": "Pick",
                    "options": [GateOption(value="x", label="X", route="$end")],
                },
            ),
            (SetStepDef, {"value": "{{ 1 }}"}),
            (WaitStepDef, {"duration": "1s"}),
            (TerminateStepDef, {"status": "success", "reason": "r"}),
            (WorkflowStepDef, {"workflow": "./sub.yaml"}),
        ],
        ids=["agent", "human_gate", "set", "wait", "terminate", "workflow"],
    )
    def test_stdin_rejected_on_non_script_types(self, step_class: type, valid_kwargs: dict) -> None:
        """The script-exclusive guard trips for every non-script step type.

        ``stdin`` is a ScriptStepDef-only field; every sibling variant rejects it
        via extra="forbid" (standard extra_forbidden error).
        """
        with pytest.raises(ValidationError) as exc_info:
            step_class.model_validate({"name": "a", "stdin": "data", **valid_kwargs})
        _assert_extra_forbidden(exc_info, "stdin")


class TestDuplicateStepNames:
    """Two steps of the same kind cannot share a name."""

    @pytest.mark.parametrize("kind", ["agent", "parallel group", "for-each group"])
    def test_duplicate_name_is_rejected(self, kind: str) -> None:
        data: dict = {
            "workflow": {"name": "w", "entry_point": "a"},
            "agents": [{"name": "a", "prompt": "x"}, {"name": "b", "prompt": "y"}],
        }
        if kind == "agent":
            data["agents"].append({"name": "a", "prompt": "z"})
            name = "a"
        elif kind == "parallel group":
            data["parallel"] = [{"name": "g", "agents": ["a", "b"]}] * 2
            name = "g"
        else:
            group = {
                "name": "g",
                "type": "for_each",
                "source": "a.output.items",
                "as": "item",
                "agent": {"name": "worker", "prompt": "p"},
            }
            data["for_each"] = [group, group]
            name = "g"

        with pytest.raises(ValidationError, match=f"Duplicate {kind} name '{name}'"):
            WorkflowConfig.model_validate(data)
