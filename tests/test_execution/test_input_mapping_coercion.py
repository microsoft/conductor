"""Regression tests for sub-workflow input_mapping type coercion (#775)."""

from conductor.config.schema import WorkflowStepDef
from conductor.engine.workflow import WorkflowEngine


def _make_engine() -> WorkflowEngine:
    return WorkflowEngine.__new__(WorkflowEngine)


def test_build_subworkflow_inputs_preserves_false_true_and_none():
    engine = _make_engine()
    agent = WorkflowStepDef(
        name="review",
        type="workflow",
        workflow="./child.yaml",
        input_mapping={
            "strict": "{{ workflow.input.strict }}",
            "enabled": "{{ workflow.input.enabled }}",
            "optional_note": "{{ workflow.input.optional_note }}",
            "count": "{{ workflow.input.count }}",
            "label": "{{ workflow.input.label }}",
        },
    )
    context = {
        "workflow": {
            "input": {
                "strict": False,
                "enabled": True,
                "optional_note": None,
                "count": 3,
                "label": "hello",
            }
        }
    }

    sub_inputs = engine._build_subworkflow_inputs(agent, context)
    assert sub_inputs["strict"] is False
    assert sub_inputs["enabled"] is True
    assert sub_inputs["optional_note"] is None
    assert sub_inputs["count"] == 3
    assert sub_inputs["label"] == "hello"
