"""Integration tests for sub-workflow (type: workflow) steps in WorkflowEngine.

Tests cover:
- Linear workflow with sub-workflow step
- Sub-workflow output accessible in subsequent agent context
- Sub-workflow with routes
- Sub-workflow depth limit enforcement
- Self-referencing circular detection
- Sub-workflow file not found error
- Mixed agent + sub-workflow workflows
- Dry-run plan includes workflow steps
"""

from __future__ import annotations

import asyncio
import json
import sys
import textwrap
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest

from conductor.config.schema import (
    AgentDef,
    ContextConfig,
    ForEachDef,
    InputDef,
    LimitsConfig,
    OutputField,
    ProviderSettings,
    RouteDef,
    RuntimeConfig,
    StepDef,
    WorkflowConfig,
    WorkflowDef,
    WorkflowStepDef,
)
from conductor.engine.workflow import MAX_SUBWORKFLOW_DEPTH, WorkflowEngine
from conductor.events import WorkflowEvent, WorkflowEventEmitter
from conductor.exceptions import ExecutionError
from conductor.fleet.history import _scan_history_events
from conductor.fleet.summary import _scan_agent_details, _scan_events
from conductor.providers.base import AgentOutput
from conductor.providers.copilot import CopilotProvider


@pytest.fixture
def tmp_workflow_dir(tmp_path: Path) -> Path:
    """Create a temporary directory with sub-workflow files."""
    return tmp_path


def _write_yaml(path: Path, content: str) -> Path:
    """Write YAML content to a file and return the path."""
    path.write_text(textwrap.dedent(content), encoding="utf-8")
    return path


@pytest.mark.parametrize("persistence", ["ephemeral", "durable"])
async def test_oci_preview_and_run_use_the_imported_file_child(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, persistence: str
) -> None:
    # Requirement: packed children share the live root cwd but render their own verified prompts.
    from conductor.bundle.collector import collect_bundle
    from conductor.bundle.importer import import_bundle, prepare_bundle_push, verify_bundle
    from conductor.bundle.oci_source import OciWorkflowFiles, OciWorkflowIdentity, OciWorkflowSource
    from conductor.config.loader import ConfigLoader
    from conductor.config.validator import validate_workflow_config
    from tests.test_engine.test_local_workspace_agents import RecordingProvider

    producer = tmp_path / "producer"
    producer.mkdir()
    child_dir = producer / "nested"
    child_dir.mkdir()
    root = _write_yaml(
        producer / "root.yaml",
        """
        workflow:
          name: root
          entry_point: write
          workspace: {mode: shared, persistence: __PERSISTENCE__}
          bundle: {assets: ['nested/result.txt']}
          input:
            items: {type: array, default: [one]}
        agents:
          - name: write
            type: script
            command: __PYTHON__
            args: ['-c', "from pathlib import Path; Path('result.txt').write_text('packed-root')"]
            routes: [{to: locate}]
          - name: call
            type: workflow
            workflow: ./nested/child@local.yaml
            routes: [{to: batch}]
          - name: locate
            type: set
            value: '{{ workflow.dir }}'
            output_type: string
            routes:
              - when: '{{ locate.output == workflow.dir }}'
                to: call
              - to: '$end'
        for_each:
          - name: batch
            type: for_each
            source: workflow.input.items
            as: item
            agent:
              name: each
              type: workflow
              workflow: ./nested/child@local.yaml
            routes: [{to: '$end'}]
        output:
          result: '{{ call.output.result }}'
          direct: '{{ call.output.marker }}'
          batch: '{{ batch.outputs[0].marker }}'
          root: '{{ workflow.dir }}'
          via_set: '{{ locate.output }}'
        """.replace("__PYTHON__", json.dumps(sys.executable)).replace(
            "__PERSISTENCE__", persistence
        ),
    )
    _write_yaml(
        child_dir / "child@local.yaml",
        """
        workflow: {name: child, entry_point: read}
        agents:
          - name: read
            type: script
            command: __PYTHON__
            args: ['-c', "from pathlib import Path; print(Path('result.txt').read_text())"]
            routes: [{to: step}]
          - name: step
            prompt: !file prompt.txt
            output: !yamlfile output.yaml
            working_dir: '{{ workflow.dir }}'
            routes: [{to: '$end'}]
        output: {result: '{{ step.output.result }}', marker: '{{ read.output.stdout | trim }}'}
        """.replace("__PYTHON__", json.dumps(sys.executable)),
    )
    _write_yaml(child_dir / "output.yaml", "result: {type: string}")
    _write_yaml(child_dir / "prompt.txt", '{% include "partial.txt" %}')
    _write_yaml(child_dir / "partial.txt", "packed-${EXTRA:-text}")
    _write_yaml(child_dir / "result.txt", "packed-child")
    monkeypatch.setenv("CONDUCTOR_HOME", str(tmp_path / "producer-home"))
    collected = collect_bundle(
        root, environment=None, allow_network=False, on_warning=lambda _: None, oci=True
    )
    with prepare_bundle_push(collected) as (config, _, layer):
        producer.rename(tmp_path / "unavailable")
        monkeypatch.setenv("CONDUCTOR_HOME", str(tmp_path / "consumer-home"))
        store_path = import_bundle(layer, config)
    pin = "oci://registry.example/repo@sha256:" + "f" * 64
    files = OciWorkflowFiles(
        OciWorkflowSource(
            OciWorkflowIdentity(pin, pin, config.bundle_digest, config.entrypoint),
            store_path,
            config.bindings,
        )
    )
    loaded = ConfigLoader(oci_files=files).load(files.entrypoint)
    prompts: list[str] = []
    written: list[Path] = []

    async def respond(
        agent: AgentDef, context: dict[str, Any], rendered_prompt: str, **kwargs: Any
    ) -> AgentOutput:
        directory = Path(context["workflow"]["dir"])
        assert Path(agent.working_dir or "") == directory
        assert not directory.is_relative_to(store_path)
        assert (directory / "result.txt").read_text() == "packed-child"
        path = directory / "partial.txt"
        path.write_text("changed by the provider", encoding="utf-8")
        written.append(path)
        prompts.append(rendered_prompt)
        return AgentOutput(content={"result": rendered_prompt}, raw_response=rendered_prompt)

    provider = RecordingProvider()
    monkeypatch.setattr(provider, "execute", respond)
    engine = WorkflowEngine(
        loaded,
        provider,
        workflow_path=files.entrypoint,
        oci_files=files,
    )
    validate_workflow_config(loaded, files.entrypoint, oci_files=files)
    topology = await engine.build_workflow_started_data()
    assert topology["agents"][1]["subworkflow"]["name"] == "child"
    assert prompts == []

    monkeypatch.setenv("EXTRA", "consumer")
    result = await engine.run({})
    assert len(written) == 2
    assert result == {
        "result": "packed-consumer",
        "direct": "packed-root",
        "batch": "packed-root",
        "root": str(written[0].parent.parent),
        "via_set": str(written[0].parent.parent),
    }
    assert prompts == ["packed-consumer", "packed-consumer"]
    if persistence == "durable":
        assert all(path.read_text() == "changed by the provider" for path in written)
    else:
        assert all(not path.exists() for path in written)
    assert verify_bundle(config.bundle_digest, bindings=config.bindings).bundle_digest == (
        config.bundle_digest
    )


@pytest.mark.parametrize(
    ("case", "diagnostic"),
    [
        ("leaf-at-ten", None),
        ("edge-at-ten", "depth limit"),
        ("deeper-shared", "max_depth"),
        ("unused-declaration", "declarations disagree"),
    ],
)
async def test_composed_depth_covers_unselected_branches(case: str, diagnostic: str | None) -> None:
    # Requirement: run accepts a leaf at depth ten and rejects invalid unselected branches.
    from conductor.bundle.oci import OciChild
    from conductor.bundle.oci_source import OciWorkflowFiles
    from conductor.config.loader import ConfigLoader
    from conductor.config.validator import validate_workflow_config
    from conductor.exceptions import ConfigurationError
    from tests.oci_handoff_fixture import publish_artifact, publish_composition

    parent = "oci://registry.example/parent:live"
    child = "oci://registry.example/child:live"
    step = "- {name: step, type: set, value: done, routes: [{to: '$end'}]}\n"
    invoke = "- {name: call, type: workflow, workflow: %s, routes: [{to: '$end'}]}\n"
    level = "workflow: {name: level, entry_point: %s}\nagents:\n%s"
    packed = {
        f"level-{i}.yaml": level % ("call", invoke % f"./level-{i + 1}.yaml") for i in range(1, 10)
    }
    packed["level-10.yaml"] = level % ("step", step)
    if case == "edge-at-ten":
        packed["level-10.yaml"] = level % ("call", invoke % "./level-11.yaml")
        packed["level-11.yaml"] = level % ("step", step)

    child_steps = step
    if case == "deeper-shared":
        child_steps += "- {name: limited, type: workflow, workflow: ./limited.yaml, max_depth: 2}\n"
        packed = {"level-1.yaml": level % ("call", invoke % child)}
    steps = step + (invoke % child if case != "unused-declaration" else "")
    steps += "- {name: other, type: workflow, workflow: ./level-1.yaml}\n"
    source = publish_composition(
        parent,
        {
            parent: publish_artifact(
                "parent",
                authored_steps=steps,
                children=(child,),
                packed=packed,
                packed_children=(OciChild(owner="tree/main/level-1.yaml", ref=child),)
                if case == "deeper-shared"
                else (),
            ),
            child: publish_artifact(
                "child", authored_steps=child_steps, packed={"limited.yaml": level % ("step", step)}
            ),
        },
    )
    files = OciWorkflowFiles(source)
    config = ConfigLoader(oci_files=files).load(files.entrypoint)
    engine = WorkflowEngine(config, workflow_path=files.entrypoint, oci_files=files)

    if diagnostic is None:
        validate_workflow_config(config, files.entrypoint, oci_files=files)
        engine.check_oci_composition()
        assert await engine.run({}) == {"branch": "parent"}
    else:
        with pytest.raises(ConfigurationError, match=diagnostic):
            validate_workflow_config(config, files.entrypoint, oci_files=files)
        with pytest.raises(ConfigurationError, match=diagnostic):
            await engine.run({})


@pytest.mark.parametrize("inline", [False, True])
@pytest.mark.parametrize(
    ("default", "selector", "diagnostic"),
    [
        ("copilot", None, None),
        ("claude", None, "dependency flavor"),
        ("claude", "copilot", None),
        ("copilot", "${WAVE4_PROVIDER:-copilot}", "literal provider"),
    ],
)
def test_composed_skill_consumer_uses_authored_artifact_provider(
    inline: bool,
    default: str,
    selector: str | None,
    diagnostic: str | None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Requirement: skill-only ordinary and inline consumers cannot change packing flavor.
    from conductor.bundle.oci_source import OciWorkflowFiles
    from conductor.config.loader import ConfigLoader
    from conductor.exceptions import ConfigurationError
    from tests.oci_handoff_fixture import INCLUDE, publish_artifact, publish_composition

    parent = "oci://registry.example/parent:live"
    child = "oci://registry.example/child:live"
    step = "name: step\nprompt: Fixture\nskills: [./fixture-skill]\n"
    if selector is not None:
        step += f"provider: '{selector}'\n"
    child_root = (
        f"workflow: {{name: child, entry_point: step, runtime: {{provider: {default}}}}}\n"
        f"agents: !yamlfile {INCLUDE}\n"
    )
    if inline:
        child_root += (
            "for_each:\n- name: batch\n  type: for_each\n"
            "  source: step.output.items\n  as: item\n  agent:\n" + textwrap.indent(step, "    ")
        )
        child_steps = "- {name: step, type: set, value: done}\n"
    else:
        child_steps = "- " + step.replace("\n", "\n  ").rstrip() + "\n"
    source = publish_composition(
        parent,
        {
            parent: publish_artifact(
                "parent",
                authored_steps=f"- {{name: step, type: workflow, workflow: {child}}}\n",
                children=(child,),
            ),
            child: publish_artifact("child", authored_root=child_root, authored_steps=child_steps),
        },
    )
    monkeypatch.delenv("WAVE4_PROVIDER", raising=False)
    files = OciWorkflowFiles(source)
    engine = WorkflowEngine(
        ConfigLoader(oci_files=files).load(files.entrypoint),
        workflow_path=files.entrypoint,
        oci_files=files,
    )
    if diagnostic is None:
        engine.check_oci_composition()
    else:
        with pytest.raises(ConfigurationError, match=diagnostic):
            engine.check_oci_composition()


def _usage_provider(
    responses: dict[str, tuple[dict[str, Any], int, int, str]],
) -> CopilotProvider:
    provider = CopilotProvider(mock_handler=lambda *_args: {})

    async def execute(
        agent: AgentDef, context: Any, rendered_prompt: str, **kwargs: Any
    ) -> AgentOutput:
        content, input_tokens, output_tokens, model = responses[agent.name]
        return AgentOutput(
            content=content,
            raw_response="",
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            tokens_used=input_tokens + output_tokens,
            model=model,
        )

    provider.execute = execute  # type: ignore[method-assign]
    return provider


async def _run_usage(
    config: WorkflowConfig, provider: CopilotProvider, path: Path
) -> tuple[WorkflowEngine, list[WorkflowEvent]]:
    emitter = WorkflowEventEmitter()
    events: list[WorkflowEvent] = []
    emitter.subscribe(events.append)
    engine = WorkflowEngine(config, provider, event_emitter=emitter, workflow_path=path)
    await engine.run({})
    return engine, events


def _usage_config(
    agents: list[StepDef], *, for_each: list[ForEachDef] | None = None
) -> WorkflowConfig:
    return WorkflowConfig(
        workflow=WorkflowDef(
            name="parent",
            entry_point=agents[0].name,
            runtime=RuntimeConfig(provider=ProviderSettings(name="copilot")),
            context=ContextConfig(mode="accumulate"),
            limits=LimitsConfig(max_iterations=20),
        ),
        agents=agents,
        for_each=for_each or [],
        output={"result": "done"},
    )


def _root_completions(events: list[WorkflowEvent]) -> list[dict[str, Any]]:
    return [
        event.data
        for event in events
        if event.type == "subworkflow_completed" and not event.data.get("subworkflow_path")
    ]


class TestSubWorkflowUsage:
    @pytest.mark.asyncio
    async def test_unstated_multi_execution_child_preserves_billing_counts(
        self, tmp_path: Path
    ) -> None:
        _write_yaml(
            tmp_path / "child.yaml",
            """\
            workflow:
              name: child
              entry_point: first
              runtime:
                provider: copilot
            agents:
              - name: first
                prompt: "first"
                routes:
                  - to: second
              - name: second
                prompt: "second"
                routes:
                  - to: "$end"
            output:
              result: "done"
            """,
        )
        parent = tmp_path / "parent.yaml"
        parent.write_text("dummy", encoding="utf-8")
        provider = _usage_provider({})

        async def execute(
            agent: AgentDef, context: Any, rendered_prompt: str, **kwargs: Any
        ) -> AgentOutput:
            return AgentOutput(
                content={"result": "ok"},
                raw_response="",
                input_tokens=10,
                output_tokens=2,
                tokens_used=12,
                model="claude-sonnet-4",
                billing_mode="subscription" if agent.name == "front" else None,
            )

        provider.execute = execute  # type: ignore[method-assign]
        engine, events = await _run_usage(
            _usage_config(
                [
                    AgentDef(name="front", prompt="front", routes=[RouteDef(to="delegate")]),
                    WorkflowStepDef(
                        name="delegate", workflow="child.yaml", routes=[RouteDef(to="$end")]
                    ),
                ]
            ),
            provider,
            parent,
        )
        (completed,) = _root_completions(events)
        assert "billing" not in completed
        assert completed["execution_count"] == 2
        assert dict(engine.usage_tracker.get_summary().billing.breakdown) == {
            "subscription": 1,
            "unstated": 2,
        }
        wire = [event.to_dict() for event in events]
        for scan in (_scan_events(wire), _scan_history_events(wire)):
            assert scan.billing is not None
            assert dict(scan.billing.breakdown) == {
                "subscription": 1,
                "unstated": 2,
            }

    @pytest.mark.asyncio
    async def test_sequential_child_completion_is_local_not_parent_total(
        self, tmp_path: Path
    ) -> None:
        _write_yaml(
            tmp_path / "child.yaml",
            """\
            workflow:
              name: child
              entry_point: first
              runtime:
                provider: copilot
            agents:
              - name: first
                prompt: "first"
                routes:
                  - to: second
              - name: second
                prompt: "second"
                routes:
                  - to: "$end"
            output:
              result: "done"
            """,
        )
        parent = tmp_path / "parent.yaml"
        parent.write_text("dummy", encoding="utf-8")
        engine, events = await _run_usage(
            _usage_config(
                [
                    AgentDef(name="front", prompt="front", routes=[RouteDef(to="delegate")]),
                    WorkflowStepDef(
                        name="delegate", workflow="child.yaml", routes=[RouteDef(to="$end")]
                    ),
                ]
            ),
            _usage_provider(
                {
                    "front": ({"result": "ok"}, 30, 10, "claude-sonnet-4"),
                    "first": ({"result": "ok"}, 11, 3, "claude-sonnet-4"),
                    "second": ({"result": "ok"}, 17, 5, "claude-sonnet-4"),
                }
            ),
            parent,
        )

        (completed,) = _root_completions(events)
        child_events = [
            event.data
            for event in events
            if event.type == "agent_completed" and event.data.get("subworkflow_path")
        ]
        assert completed["agent_name"] == "delegate"
        assert completed["slot_key"] == "delegate"
        assert completed["parent_path"] == []
        assert completed["input_tokens"] == 28
        assert completed["output_tokens"] == 8
        assert completed["tokens"] == 36
        assert completed["cost_usd"] == pytest.approx(
            sum(event["cost_usd"] for event in child_events)
        )
        assert completed["unpriced_agent_count"] == 0
        assert "billing" not in completed
        assert engine.usage_tracker.get_summary().total_tokens == 76
        assert completed["cost_usd"] < engine.usage_tracker.get_summary().total_cost_usd

    @pytest.mark.asyncio
    async def test_grandchild_subtotal_rolls_up_once(self, tmp_path: Path) -> None:
        _write_yaml(
            tmp_path / "leaf.yaml",
            """\
            workflow:
              name: leaf
              entry_point: leaf_agent
              runtime:
                provider: copilot
            agents:
              - name: leaf_agent
                prompt: "leaf"
                routes:
                  - to: "$end"
            output:
              result: "done"
            """,
        )
        _write_yaml(
            tmp_path / "middle.yaml",
            """\
            workflow:
              name: middle
              entry_point: middle_agent
              runtime:
                provider: copilot
            agents:
              - name: middle_agent
                prompt: "middle"
                routes:
                  - to: leaf
              - name: leaf
                type: workflow
                workflow: leaf.yaml
                routes:
                  - to: "$end"
            output:
              result: "done"
            """,
        )
        parent = tmp_path / "parent.yaml"
        parent.write_text("dummy", encoding="utf-8")
        engine, events = await _run_usage(
            _usage_config(
                [
                    WorkflowStepDef(
                        name="middle", workflow="middle.yaml", routes=[RouteDef(to="$end")]
                    )
                ]
            ),
            _usage_provider(
                {
                    "middle_agent": ({"result": "ok"}, 11, 2, "claude-sonnet-4"),
                    "leaf_agent": ({"result": "ok"}, 7, 3, "claude-sonnet-4"),
                }
            ),
            parent,
        )
        (root,) = _root_completions(events)
        (nested,) = [
            event.data
            for event in events
            if event.type == "subworkflow_completed" and event.data.get("subworkflow_path")
        ]
        assert nested["subworkflow_path"] == ["middle"]
        assert nested["parent_path"] == ["middle"]
        assert nested["tokens"] == 10
        assert root["tokens"] == engine.usage_tracker.get_summary().total_tokens == 23
        assert root["cost_usd"] == pytest.approx(engine.usage_tracker.get_summary().total_cost_usd)

        wire = [event.to_dict() for event in events]
        for result in (_scan_events(wire), _scan_history_events(wire)):
            assert result.total_tokens == 23
            assert result.total_cost_usd == pytest.approx(root["cost_usd"])

    @pytest.mark.asyncio
    async def test_repeated_child_completions_accumulate_in_fleet(self, tmp_path: Path) -> None:
        _write_yaml(
            tmp_path / "child.yaml",
            """\
            workflow:
              name: child
              entry_point: inner
              runtime:
                provider: copilot
            agents:
              - name: inner
                prompt: "inner"
                routes:
                  - to: "$end"
            output:
              result: "done"
            """,
        )
        parent = tmp_path / "parent.yaml"
        parent.write_text("dummy", encoding="utf-8")
        iterations = 0
        provider = _usage_provider({})

        async def execute(
            agent: AgentDef, context: Any, rendered_prompt: str, **kwargs: Any
        ) -> AgentOutput:
            nonlocal iterations
            if agent.name == "inner":
                iterations += 1
            return AgentOutput(
                content={"done": iterations == 2} if agent.name == "decider" else {"result": "ok"},
                raw_response="",
                input_tokens=iterations * 5 if agent.name == "inner" else 0,
                output_tokens=iterations * 2 if agent.name == "inner" else 0,
                tokens_used=iterations * 7 if agent.name == "inner" else 0,
                model="claude-sonnet-4",
            )

        provider.execute = execute  # type: ignore[method-assign]
        engine, events = await _run_usage(
            _usage_config(
                [
                    WorkflowStepDef(
                        name="delegate", workflow="child.yaml", routes=[RouteDef(to="decider")]
                    ),
                    AgentDef(
                        name="decider",
                        prompt="decide",
                        output={"done": OutputField(type="boolean")},
                        routes=[
                            RouteDef(to="$end", when="{{ output.done }}"),
                            RouteDef(to="delegate"),
                        ],
                    ),
                ]
            ),
            provider,
            parent,
        )
        assert iterations == 2
        assert [item["tokens"] for item in _root_completions(events)] == [7, 14]
        assert engine.usage_tracker.get_summary().total_tokens == 21
        wire = [event.to_dict() for event in events]
        scan = _scan_events(wire)
        assert scan.total_tokens == 21
        assert scan.total_cost_usd == pytest.approx(
            engine.usage_tracker.get_summary().total_cost_usd
        )
        _, _, details, _ = _scan_agent_details(wire)
        assert {detail.name: detail.tokens for detail in details}["delegate"] == 21

    @pytest.mark.asyncio
    async def test_for_each_child_completions_have_distinct_usage_slots(
        self, tmp_path: Path
    ) -> None:
        _write_yaml(
            tmp_path / "child.yaml",
            """\
            workflow:
              name: child
              entry_point: inner
              runtime:
                provider: copilot
            agents:
              - name: inner
                prompt: "inner {{ workflow.input.item }}"
                routes:
                  - to: unpriced
              - name: unpriced
                prompt: "unpriced {{ workflow.input.item }}"
                routes:
                  - to: "$end"
            output:
              result: "done"
            """,
        )
        parent = tmp_path / "parent.yaml"
        parent.write_text("dummy", encoding="utf-8")
        provider = _usage_provider({})
        both_started = asyncio.Event()
        b_completed = asyncio.Event()
        started = 0

        async def execute(
            agent: AgentDef, context: Any, rendered_prompt: str, **kwargs: Any
        ) -> AgentOutput:
            nonlocal started
            if agent.name == "finder":
                return AgentOutput(
                    content={"items": ["a", "b"]},
                    raw_response="",
                    input_tokens=8,
                    output_tokens=2,
                    tokens_used=10,
                    model="claude-sonnet-4",
                    billing_mode="subscription",
                )
            if agent.name == "unpriced":
                return AgentOutput(
                    content={"result": "ok"},
                    raw_response="",
                    input_tokens=3,
                    output_tokens=1,
                    tokens_used=4,
                    model="unlisted-model",
                )
            item_tokens = 11 if "inner a" in rendered_prompt else 22
            started += 1
            if started == 2:
                both_started.set()
            await asyncio.wait_for(both_started.wait(), timeout=5)
            if item_tokens == 11:
                await asyncio.wait_for(b_completed.wait(), timeout=5)
            return AgentOutput(
                content={"result": "ok"},
                raw_response="",
                input_tokens=item_tokens,
                output_tokens=1 if item_tokens == 11 else 2,
                tokens_used=12 if item_tokens == 11 else 24,
                model="claude-sonnet-4",
                billing_mode="subscription" if item_tokens == 11 else "metered_api",
            )

        provider.execute = execute  # type: ignore[method-assign]
        emitter = WorkflowEventEmitter()
        events: list[WorkflowEvent] = []

        def collect(event: WorkflowEvent) -> None:
            events.append(event)
            if event.type == "subworkflow_completed" and event.data.get("slot_key") == "batch[1]":
                b_completed.set()

        emitter.subscribe(collect)
        engine = WorkflowEngine(
            _usage_config(
                [
                    AgentDef(
                        name="finder",
                        prompt="find",
                        output={"items": OutputField(type="array")},
                        routes=[RouteDef(to="batch")],
                    )
                ],
                for_each=[
                    ForEachDef.model_validate(
                        {
                            "name": "batch",
                            "type": "for_each",
                            "source": "finder.output.items",
                            "as": "item",
                            "max_concurrent": 2,
                            "agent": {
                                "name": "runner",
                                "type": "workflow",
                                "workflow": "child.yaml",
                                "input_mapping": {"item": "{{ item }}"},
                            },
                            "routes": [{"to": "$end"}],
                        }
                    )
                ],
            ),
            provider,
            event_emitter=emitter,
            workflow_path=parent,
        )
        await engine.run({})
        assert [item["slot_key"] for item in _root_completions(events)] == [
            "batch[1]",
            "batch[0]",
        ]
        by_slot = {item["slot_key"]: item for item in _root_completions(events)}
        assert {slot: item["tokens"] for slot, item in by_slot.items()} == {
            "batch[0]": 16,
            "batch[1]": 28,
        }
        assert {slot: item["unpriced_agent_count"] for slot, item in by_slot.items()} == {
            "batch[0]": 1,
            "batch[1]": 1,
        }
        assert {slot: item["billing"] for slot, item in by_slot.items()} == {
            "batch[0]": {
                "state": "mixed",
                "breakdown": {"subscription": 1, "unstated": 1},
            },
            "batch[1]": {
                "state": "mixed",
                "breakdown": {"metered_api": 1, "unstated": 1},
            },
        }
        assert by_slot["batch[0]"]["cost_usd"] is not None
        assert by_slot["batch[1]"]["cost_usd"] is not None
        assert by_slot["batch[0]"]["cost_usd"] != by_slot["batch[1]"]["cost_usd"]
        assert by_slot["batch[0]"]["cost_usd"] + by_slot["batch[1]"]["cost_usd"] == pytest.approx(
            engine.usage_tracker.get_summary().total_cost_usd
            - next(
                item.data["cost_usd"]
                for item in events
                if item.type == "agent_completed" and item.data.get("agent_name") == "finder"
            )
        )
        assert {slot: item["item_key"] for slot, item in by_slot.items()} == {
            "batch[0]": "0",
            "batch[1]": "1",
        }
        items = {
            item.data["item_key"]: item.data
            for item in events
            if item.type == "for_each_item_completed"
        }
        assert items["0"]["tokens"] == 16
        assert items["1"]["tokens"] == 28
        assert engine.usage_tracker.get_summary().total_tokens == 54
        wire = [event.to_dict() for event in events]
        for result in (_scan_events(wire), _scan_history_events(wire)):
            assert result.total_tokens == 54
            assert result.total_cost_usd == pytest.approx(
                engine.usage_tracker.get_summary().total_cost_usd
            )
            assert result.unpriced_agent_count == 2
            assert result.billing is not None
            assert dict(result.billing.breakdown) == {
                "subscription": 2,
                "metered_api": 1,
                "unstated": 2,
            }

    @pytest.mark.asyncio
    @pytest.mark.parametrize("model,tokens", [("unlisted-model", 17), ("unlisted-model", 0)])
    async def test_unpriced_and_zero_token_child(
        self, tmp_path: Path, model: str, tokens: int
    ) -> None:
        _write_yaml(
            tmp_path / "child.yaml",
            """\
            workflow:
              name: child
              entry_point: inner
              runtime:
                provider: copilot
            agents:
              - name: inner
                prompt: "inner"
                routes:
                  - to: "$end"
            output:
              result: "done"
            """,
        )
        parent = tmp_path / "parent.yaml"
        parent.write_text("dummy", encoding="utf-8")
        engine, events = await _run_usage(
            _usage_config(
                [
                    WorkflowStepDef(
                        name="delegate", workflow="child.yaml", routes=[RouteDef(to="$end")]
                    )
                ]
            ),
            _usage_provider({"inner": ({"result": "ok"}, tokens, 0, model)}),
            parent,
        )
        (completed,) = _root_completions(events)
        assert completed["tokens"] == tokens
        assert completed["cost_usd"] is None
        assert completed["unpriced_agent_count"] == int(tokens > 0)
        assert "billing" not in completed
        assert engine.usage_tracker.get_summary().has_unpriced is (tokens > 0)
        wire = [event.to_dict() for event in events]
        assert _scan_events(wire).unpriced_agent_count == int(tokens > 0)
        assert _scan_history_events(wire).unpriced_agent_count == int(tokens > 0)
        assert _scan_events(wire).total_cost_usd is None

    @pytest.mark.asyncio
    async def test_child_with_no_provider_usage_has_no_billing(self, tmp_path: Path) -> None:
        _write_yaml(
            tmp_path / "child.yaml",
            """\
            workflow:
              name: child
              entry_point: value
            agents:
              - name: value
                type: set
                value: "ready"
                routes:
                  - to: "$end"
            output:
              result: "{{ value.output }}"
            """,
        )
        parent = tmp_path / "parent.yaml"
        parent.write_text("dummy", encoding="utf-8")
        engine, events = await _run_usage(
            _usage_config(
                [
                    WorkflowStepDef(
                        name="delegate", workflow="child.yaml", routes=[RouteDef(to="$end")]
                    )
                ]
            ),
            _usage_provider({}),
            parent,
        )
        (completed,) = _root_completions(events)
        assert completed["tokens"] == 0
        assert completed["input_tokens"] == 0
        assert completed["output_tokens"] == 0
        assert completed["cost_usd"] is None
        assert completed["unpriced_agent_count"] == 0
        assert "billing" not in completed
        assert engine.usage_tracker.get_summary().agents == []
        wire = [event.to_dict() for event in events]
        for result in (_scan_events(wire), _scan_history_events(wire)):
            assert result.total_tokens == 0
            assert result.total_cost_usd is None
            assert result.billing is None


class TestSubWorkflowLinear:
    """Tests for linear workflows with sub-workflow steps."""

    @pytest.mark.asyncio
    async def test_subworkflow_runs_to_end(self, tmp_workflow_dir: Path) -> None:
        """Test linear workflow with a sub-workflow step that completes."""
        # Create the sub-workflow file
        _write_yaml(
            tmp_workflow_dir / "sub.yaml",
            """\
            workflow:
              name: sub-workflow
              entry_point: inner_agent
              runtime:
                provider: copilot
              limits:
                max_iterations: 5
            agents:
              - name: inner_agent
                prompt: "Do inner work on {{ workflow.input.topic }}"
                routes:
                  - to: "$end"
            output:
              result: "{{ inner_agent.output.result }}"
            """,
        )

        # Create the parent workflow config
        parent_path = tmp_workflow_dir / "parent.yaml"
        parent_path.write_text("dummy", encoding="utf-8")

        config = WorkflowConfig(
            workflow=WorkflowDef(
                name="parent-workflow",
                entry_point="research",
                runtime=RuntimeConfig(provider="copilot"),
                context=ContextConfig(mode="accumulate"),
                limits=LimitsConfig(max_iterations=10),
            ),
            agents=[
                WorkflowStepDef(
                    name="research",
                    workflow="sub.yaml",
                    routes=[RouteDef(to="$end")],
                ),
            ],
            output={
                "result": "{{ research.output.result }}",
            },
        )

        def mock_handler(agent, prompt, context):
            return {"result": "inner work done"}

        provider = CopilotProvider(mock_handler=mock_handler)
        engine = WorkflowEngine(config, provider, workflow_path=parent_path)
        result = await engine.run({"topic": "Python"})

        assert result["result"] == "inner work done"

    @pytest.mark.asyncio
    async def test_subworkflow_output_in_context(self, tmp_workflow_dir: Path) -> None:
        """Test sub-workflow output accessible in subsequent agent's context."""
        _write_yaml(
            tmp_workflow_dir / "sub.yaml",
            """\
            workflow:
              name: sub-wf
              entry_point: finder
              runtime:
                provider: copilot
              limits:
                max_iterations: 5
            agents:
              - name: finder
                prompt: "Find data"
                routes:
                  - to: "$end"
            output:
              findings: "{{ finder.output.findings }}"
            """,
        )

        parent_path = tmp_workflow_dir / "parent.yaml"
        parent_path.write_text("dummy", encoding="utf-8")

        config = WorkflowConfig(
            workflow=WorkflowDef(
                name="parent",
                entry_point="research",
                runtime=RuntimeConfig(provider="copilot"),
                context=ContextConfig(mode="accumulate"),
                limits=LimitsConfig(max_iterations=10),
            ),
            agents=[
                WorkflowStepDef(
                    name="research",
                    workflow="sub.yaml",
                    routes=[RouteDef(to="synthesizer")],
                ),
                AgentDef(
                    name="synthesizer",
                    prompt="Synthesize: {{ research.output.findings }}",
                    routes=[RouteDef(to="$end")],
                ),
            ],
            output={
                "synthesis": "{{ synthesizer.output.result }}",
            },
        )

        received_prompts = []

        def mock_handler(agent, prompt, context):
            received_prompts.append(prompt)
            if agent.name == "finder":
                return {"findings": "important data"}
            return {"result": "synthesis complete"}

        provider = CopilotProvider(mock_handler=mock_handler)
        engine = WorkflowEngine(config, provider, workflow_path=parent_path)
        result = await engine.run({})

        # The synthesizer should have received the sub-workflow's output in its prompt
        assert any("important data" in p for p in received_prompts)
        assert result["synthesis"] == "synthesis complete"


class TestSubWorkflowDepthLimit:
    """Tests for sub-workflow depth limit enforcement."""

    @pytest.mark.asyncio
    async def test_depth_limit_exceeded(self, tmp_workflow_dir: Path) -> None:
        """Test that exceeding max sub-workflow depth raises ExecutionError."""
        _write_yaml(
            tmp_workflow_dir / "sub.yaml",
            """\
            workflow:
              name: sub-wf
              entry_point: inner
              runtime:
                provider: copilot
              limits:
                max_iterations: 5
            agents:
              - name: inner
                prompt: "Inner"
                routes:
                  - to: "$end"
            output:
              result: "{{ inner.output.result }}"
            """,
        )

        parent_path = tmp_workflow_dir / "parent.yaml"
        parent_path.write_text("dummy", encoding="utf-8")

        config = WorkflowConfig(
            workflow=WorkflowDef(
                name="parent",
                entry_point="sub_wf",
                runtime=RuntimeConfig(provider="copilot"),
                context=ContextConfig(mode="accumulate"),
                limits=LimitsConfig(max_iterations=10),
            ),
            agents=[
                WorkflowStepDef(
                    name="sub_wf",
                    workflow="sub.yaml",
                    routes=[RouteDef(to="$end")],
                ),
            ],
        )

        provider = CopilotProvider(mock_handler=lambda agent, prompt, context: {"result": "ok"})
        engine = WorkflowEngine(
            config,
            provider,
            workflow_path=parent_path,
            _subworkflow_depth=MAX_SUBWORKFLOW_DEPTH,
        )

        with pytest.raises(ExecutionError, match="depth limit exceeded"):
            await engine.run({})


class TestSubWorkflowErrors:
    """Tests for sub-workflow error conditions."""

    @pytest.mark.asyncio
    async def test_subworkflow_file_not_found(self, tmp_workflow_dir: Path) -> None:
        """Test that missing sub-workflow file raises ExecutionError."""
        parent_path = tmp_workflow_dir / "parent.yaml"
        parent_path.write_text("dummy", encoding="utf-8")

        config = WorkflowConfig(
            workflow=WorkflowDef(
                name="parent",
                entry_point="sub_wf",
                runtime=RuntimeConfig(provider="copilot"),
                context=ContextConfig(mode="accumulate"),
                limits=LimitsConfig(max_iterations=10),
            ),
            agents=[
                WorkflowStepDef(
                    name="sub_wf",
                    workflow="nonexistent.yaml",
                    routes=[RouteDef(to="$end")],
                ),
            ],
        )

        mock_provider = MagicMock()
        engine = WorkflowEngine(config, mock_provider, workflow_path=parent_path)

        with pytest.raises(ExecutionError, match="Sub-workflow file not found"):
            await engine.run({})

    @pytest.mark.asyncio
    async def test_self_referencing_workflow_hits_depth_limit(self, tmp_workflow_dir: Path) -> None:
        """Test that a self-referencing workflow is allowed but bounded by depth limit."""
        # Write a real self-referencing workflow YAML
        parent_path = tmp_workflow_dir / "parent.yaml"
        _write_yaml(
            parent_path,
            """\
            workflow:
              name: self-ref
              entry_point: sub_wf
              runtime:
                provider: copilot
              limits:
                max_iterations: 50
            agents:
              - name: sub_wf
                type: workflow
                workflow: parent.yaml
                routes:
                  - to: "$end"
            output: {}
            """,
        )

        config = WorkflowConfig(
            workflow=WorkflowDef(
                name="parent",
                entry_point="sub_wf",
                runtime=RuntimeConfig(provider="copilot"),
                context=ContextConfig(mode="accumulate"),
                limits=LimitsConfig(max_iterations=10),
            ),
            agents=[
                WorkflowStepDef(
                    name="sub_wf",
                    workflow="parent.yaml",
                    routes=[RouteDef(to="$end")],
                ),
            ],
        )

        mock_provider = MagicMock()
        engine = WorkflowEngine(config, mock_provider, workflow_path=parent_path)

        # Self-reference is now allowed but will hit depth limit
        with pytest.raises(ExecutionError, match="depth limit exceeded"):
            await engine.run({})

    @pytest.mark.asyncio
    async def test_max_depth_per_agent(self, tmp_workflow_dir: Path) -> None:
        """Test that per-agent max_depth is enforced before global limit."""
        parent_path = tmp_workflow_dir / "parent.yaml"
        _write_yaml(
            parent_path,
            """\
            workflow:
              name: self-ref
              entry_point: sub_wf
              runtime:
                provider: copilot
              limits:
                max_iterations: 50
            agents:
              - name: sub_wf
                type: workflow
                workflow: parent.yaml
                max_depth: 2
                routes:
                  - to: "$end"
            output: {}
            """,
        )

        config = WorkflowConfig(
            workflow=WorkflowDef(
                name="parent",
                entry_point="sub_wf",
                runtime=RuntimeConfig(provider="copilot"),
                context=ContextConfig(mode="accumulate"),
                limits=LimitsConfig(max_iterations=10),
            ),
            agents=[
                WorkflowStepDef(
                    name="sub_wf",
                    workflow="parent.yaml",
                    max_depth=2,
                    routes=[RouteDef(to="$end")],
                ),
            ],
        )

        mock_provider = MagicMock()
        engine = WorkflowEngine(config, mock_provider, workflow_path=parent_path)

        with pytest.raises(ExecutionError, match="max_depth.*exceeded"):
            await engine.run({})


class TestSubWorkflowRouting:
    """Tests for routing from sub-workflow steps."""

    @pytest.mark.asyncio
    async def test_subworkflow_route_to_agent(self, tmp_workflow_dir: Path) -> None:
        """Test routing from sub-workflow to another agent."""
        _write_yaml(
            tmp_workflow_dir / "sub.yaml",
            """\
            workflow:
              name: sub-wf
              entry_point: analyzer
              runtime:
                provider: copilot
              limits:
                max_iterations: 5
            agents:
              - name: analyzer
                prompt: "Analyze"
                routes:
                  - to: "$end"
            output:
              analysis: "{{ analyzer.output.analysis }}"
            """,
        )

        parent_path = tmp_workflow_dir / "parent.yaml"
        parent_path.write_text("dummy", encoding="utf-8")

        config = WorkflowConfig(
            workflow=WorkflowDef(
                name="parent",
                entry_point="sub_wf",
                runtime=RuntimeConfig(provider="copilot"),
                context=ContextConfig(mode="accumulate"),
                limits=LimitsConfig(max_iterations=10),
            ),
            agents=[
                WorkflowStepDef(
                    name="sub_wf",
                    workflow="sub.yaml",
                    routes=[
                        RouteDef(
                            to="summarizer",
                            when="{{ output.analysis == 'needs summary' }}",
                        ),
                        RouteDef(to="$end"),
                    ],
                ),
                AgentDef(
                    name="summarizer",
                    prompt="Summarize",
                    routes=[RouteDef(to="$end")],
                ),
            ],
            output={
                "result": "{{ sub_wf.output.analysis }}",
            },
        )

        def mock_handler(agent, prompt, context):
            if agent.name == "analyzer":
                return {"analysis": "needs summary"}
            return {"result": "summarized"}

        provider = CopilotProvider(mock_handler=mock_handler)
        engine = WorkflowEngine(config, provider, workflow_path=parent_path)
        result = await engine.run({})

        assert result["result"] == "needs summary"


class TestSubWorkflowMixed:
    """Tests for mixed agent + sub-workflow workflows."""

    @pytest.mark.asyncio
    async def test_mixed_agent_and_subworkflow(self, tmp_workflow_dir: Path) -> None:
        """Test workflow with both agent and sub-workflow steps."""
        _write_yaml(
            tmp_workflow_dir / "sub.yaml",
            """\
            workflow:
              name: sub-wf
              entry_point: inner
              runtime:
                provider: copilot
              limits:
                max_iterations: 5
            agents:
              - name: inner
                prompt: "Inner work"
                routes:
                  - to: "$end"
            output:
              data: "{{ inner.output.data }}"
            """,
        )

        parent_path = tmp_workflow_dir / "parent.yaml"
        parent_path.write_text("dummy", encoding="utf-8")

        config = WorkflowConfig(
            workflow=WorkflowDef(
                name="mixed",
                entry_point="setup",
                runtime=RuntimeConfig(provider="copilot"),
                context=ContextConfig(mode="accumulate"),
                limits=LimitsConfig(max_iterations=10),
            ),
            agents=[
                AgentDef(
                    name="setup",
                    prompt="Setup the work",
                    routes=[RouteDef(to="sub_wf")],
                ),
                WorkflowStepDef(
                    name="sub_wf",
                    workflow="sub.yaml",
                    routes=[RouteDef(to="$end")],
                ),
            ],
            output={
                "data": "{{ sub_wf.output.data }}",
            },
        )

        def mock_handler(agent, prompt, context):
            if agent.name == "setup":
                return {"result": "setup done"}
            return {"data": "inner data"}

        provider = CopilotProvider(mock_handler=mock_handler)
        engine = WorkflowEngine(config, provider, workflow_path=parent_path)
        result = await engine.run({})

        assert result["data"] == "inner data"


class TestSubWorkflowDryRun:
    """Tests for dry-run plan generation with sub-workflow steps."""

    def test_dry_run_includes_workflow_type(self) -> None:
        """Test that dry-run plan includes sub-workflow steps with correct agent_type."""
        config = WorkflowConfig(
            workflow=WorkflowDef(
                name="sub-wf-dryrun",
                entry_point="sub_wf",
                runtime=RuntimeConfig(provider="copilot"),
                context=ContextConfig(mode="accumulate"),
                limits=LimitsConfig(max_iterations=10),
            ),
            agents=[
                WorkflowStepDef(
                    name="sub_wf",
                    workflow="./sub.yaml",
                    routes=[RouteDef(to="$end")],
                ),
            ],
        )

        mock_provider = MagicMock()
        engine = WorkflowEngine(config, mock_provider)
        plan = engine.build_execution_plan()

        assert len(plan.steps) == 1
        assert plan.steps[0].agent_name == "sub_wf"
        assert plan.steps[0].agent_type == "workflow"


class TestSubWorkflowIterationCounting:
    """Tests for sub-workflow iteration limit counting."""

    @pytest.mark.asyncio
    async def test_subworkflow_counts_toward_iteration_limit(self, tmp_workflow_dir: Path) -> None:
        """Test that sub-workflow step counts as one iteration in parent."""
        _write_yaml(
            tmp_workflow_dir / "sub.yaml",
            """\
            workflow:
              name: sub-wf
              entry_point: inner
              runtime:
                provider: copilot
              limits:
                max_iterations: 5
            agents:
              - name: inner
                prompt: "Inner"
                routes:
                  - to: "$end"
            output:
              result: "{{ inner.output.result }}"
            """,
        )

        parent_path = tmp_workflow_dir / "parent.yaml"
        parent_path.write_text("dummy", encoding="utf-8")

        config = WorkflowConfig(
            workflow=WorkflowDef(
                name="parent",
                entry_point="sub_wf",
                runtime=RuntimeConfig(provider="copilot"),
                context=ContextConfig(mode="accumulate"),
                limits=LimitsConfig(max_iterations=10),
            ),
            agents=[
                WorkflowStepDef(
                    name="sub_wf",
                    workflow="sub.yaml",
                    routes=[RouteDef(to="$end")],
                ),
            ],
        )

        def mock_handler(agent, prompt, context):
            return {"result": "done"}

        provider = CopilotProvider(mock_handler=mock_handler)
        engine = WorkflowEngine(config, provider, workflow_path=parent_path)
        await engine.run({})

        assert engine.limits.current_iteration == 1


class TestSubWorkflowInputMapping:
    """Tests for input_mapping on sub-workflow agents."""

    @pytest.mark.asyncio
    async def test_input_mapping_renders_expressions(self, tmp_workflow_dir: Path) -> None:
        """Test that input_mapping Jinja2 expressions are rendered and passed as strings."""
        _write_yaml(
            tmp_workflow_dir / "sub.yaml",
            """\
            workflow:
              name: sub-wf
              entry_point: inner
              runtime:
                provider: copilot
              input:
                item_id:
                  type: string
                  required: true
                title:
                  type: string
                  required: true
              limits:
                max_iterations: 5
            agents:
              - name: inner
                prompt: "Work on {{ workflow.input.item_id }}: {{ workflow.input.title }}"
                routes:
                  - to: "$end"
            output:
              result: "{{ inner.output.result }}"
            """,
        )

        parent_path = tmp_workflow_dir / "parent.yaml"
        parent_path.write_text("dummy", encoding="utf-8")

        config = WorkflowConfig(
            workflow=WorkflowDef(
                name="parent",
                entry_point="setup",
                runtime=RuntimeConfig(provider="copilot"),
                context=ContextConfig(mode="accumulate"),
                limits=LimitsConfig(max_iterations=10),
            ),
            agents=[
                AgentDef(
                    name="setup",
                    prompt="Setup",
                    routes=[RouteDef(to="sub_wf")],
                ),
                WorkflowStepDef(
                    name="sub_wf",
                    workflow="sub.yaml",
                    input_mapping={
                        "item_id": "{{ setup.output.id }}",
                        "title": "{{ setup.output.name }}",
                    },
                    routes=[RouteDef(to="$end")],
                ),
            ],
            output={"result": "{{ sub_wf.output.result }}"},
        )

        received_prompts: list[str] = []

        def mock_handler(agent, prompt, context):
            received_prompts.append(prompt)
            if agent.name == "setup":
                return {"id": "42", "name": "Fix the bug"}
            return {"result": "done"}

        provider = CopilotProvider(mock_handler=mock_handler)
        engine = WorkflowEngine(config, provider, workflow_path=parent_path)
        result = await engine.run({})

        assert result["result"] == "done"
        # The inner agent should have received the mapped values
        assert any("42" in p and "Fix the bug" in p for p in received_prompts)

    @pytest.mark.asyncio
    async def test_input_mapping_values_are_strings(self, tmp_workflow_dir: Path) -> None:
        """Test that input_mapping passes values as strings (no json.loads coercion).

        The rendered template values are always strings when entering the child
        workflow. Output template rendering may coerce them further, so we verify
        via the prompt the child agent actually receives.
        """
        _write_yaml(
            tmp_workflow_dir / "sub.yaml",
            """\
            workflow:
              name: sub-wf
              entry_point: inner
              runtime:
                provider: copilot
              input:
                count:
                  type: string
                  required: true
                flag:
                  type: string
                  required: true
              limits:
                max_iterations: 5
            agents:
              - name: inner
                prompt: "Count={{ workflow.input.count }} Flag={{ workflow.input.flag }}"
                routes:
                  - to: "$end"
            output:
              result: "{{ inner.output.result }}"
            """,
        )

        parent_path = tmp_workflow_dir / "parent.yaml"
        parent_path.write_text("dummy", encoding="utf-8")

        config = WorkflowConfig(
            workflow=WorkflowDef(
                name="parent",
                entry_point="setup",
                runtime=RuntimeConfig(provider="copilot"),
                context=ContextConfig(mode="accumulate"),
                limits=LimitsConfig(max_iterations=10),
            ),
            agents=[
                AgentDef(
                    name="setup",
                    prompt="Setup",
                    routes=[RouteDef(to="sub_wf")],
                ),
                WorkflowStepDef(
                    name="sub_wf",
                    workflow="sub.yaml",
                    input_mapping={
                        "count": "{{ setup.output.num }}",
                        "flag": "{{ setup.output.active }}",
                    },
                    routes=[RouteDef(to="$end")],
                ),
            ],
            output={"result": "{{ sub_wf.output.result }}"},
        )

        received_prompts: list[str] = []

        def mock_handler(agent, prompt, context):
            received_prompts.append(prompt)
            if agent.name == "setup":
                return {"num": "42", "active": "true"}
            return {"result": "ok"}

        provider = CopilotProvider(mock_handler=mock_handler)
        engine = WorkflowEngine(config, provider, workflow_path=parent_path)
        await engine.run({})

        # The child's inner agent should see JSON-parsed values rendered into the prompt.
        # json.loads("42") -> int 42, json.loads("true") -> bool True (Python repr)
        inner_prompt = [p for p in received_prompts if "Count=" in p][0]
        assert "Count=42" in inner_prompt
        assert "Flag=True" in inner_prompt

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("expression", "value", "text"),
        [
            ("{{ workflow.input.flag }}", True, None),
            ("{{ workflow.input.flag }}", False, None),
            ("{{ workflow.input.flag }}", None, None),
            ("{{ workflow.input.flag }}", "True", None),
            ("{{ workflow.input.flag }}", "False", None),
            ("{{ workflow.input.flag }}", "None", None),
            ("{{ workflow.input.flag }}", "Fals", None),
            pytest.param(
                "{% if workflow.input.flag %}{{ true }}{% else %}{{ false }}{% endif %}",
                "True",
                None,
                id="control-flow-text",
            ),
            pytest.param(
                "{% set ignored %}{{ false }}{% endset %}False", "False", None, id="captured-false"
            ),
            pytest.param(
                "{% set ignored %}{{ none }}{% endset %}None", "None", None, id="captured-none"
            ),
            pytest.param(
                "{% filter string %}{{ false }}{% endfilter %}", "False", None, id="filter-block"
            ),
            pytest.param(
                "{{ false }}{% set unused %}{{ true }}{% endset %}",
                False,
                None,
                id="native-before-set-block",
            ),
            pytest.param("{{ workflow.input.flag }}\n", False, None, id="line-end-false"),
            pytest.param("{{ workflow.input.flag }}\n", None, None, id="line-end-none"),
            pytest.param(
                "{% set flag = workflow.input.flag %}\n{{ flag }}\n",
                False,
                None,
                id="set-line-before",
            ),
            pytest.param("\nFalse\n", "\nFalse\n", None, id="line-end-text"),
            pytest.param("enabled={{ false }}", "enabled=False", None, id="mixed-text"),
            pytest.param("{{ false | string }}", "False", None, id="string-filter"),
            pytest.param("{{ false }}", False, "False", id="two-keys-false"),
            pytest.param("{{ none }}", None, "None", id="two-keys-none"),
        ],
    )
    async def test_input_mapping_keeps_bool_none_and_text_apart(
        self, tmp_workflow_dir: Path, expression: str, value: bool | str | None, text: str | None
    ) -> None:
        """A native bool or null stays native, and text that spells one stays text."""
        _write_yaml(
            tmp_workflow_dir / "sub.yaml",
            """\
            workflow:
              name: sub-wf
              entry_point: check
              input:
                flag:
                  type: boolean
                text:
                  type: string
            agents:
              - name: check
                type: set
                value: "{{ 'on' if workflow.input.flag else 'off' }}"
                output_type: string
                routes:
                  - to: "$end"
            output:
              flag: "{{ workflow.input.flag | json }}"
              branch: "{{ check.output }}"
              text: "{{ workflow.input.text | default(none) | json }}"
              text_branch: "{{ 'on' if workflow.input.text | default(none) else 'off' }}"
            """,
        )
        parent_path = tmp_workflow_dir / "parent.yaml"
        parent_path.write_text("dummy", encoding="utf-8")

        input_mapping = {"flag": expression}
        if text is not None:
            input_mapping["text"] = text

        config = WorkflowConfig(
            workflow=WorkflowDef(
                name="parent",
                entry_point="sub_wf",
                runtime=RuntimeConfig(provider="copilot"),
            ),
            agents=[
                WorkflowStepDef(
                    name="sub_wf",
                    workflow="sub.yaml",
                    input_mapping=input_mapping,
                    routes=[RouteDef(to="$end")],
                ),
            ],
            output={
                "flag": "{{ sub_wf.output.flag | json }}",
                "branch": "{{ sub_wf.output.branch }}",
                "text": "{{ sub_wf.output.text | json }}",
                "text_branch": "{{ sub_wf.output.text_branch }}",
            },
        )

        engine = WorkflowEngine(config, CopilotProvider(), workflow_path=parent_path)
        result = await engine.run({"flag": value})

        assert result == {
            "flag": value,
            "branch": "on" if value else "off",
            "text": text,
            "text_branch": "on" if text else "off",
        }

    @pytest.mark.asyncio
    async def test_no_input_mapping_forwards_parent_inputs(self, tmp_workflow_dir: Path) -> None:
        """Test backward compat: no input_mapping forwards parent workflow.input.*."""
        _write_yaml(
            tmp_workflow_dir / "sub.yaml",
            """\
            workflow:
              name: sub-wf
              entry_point: inner
              runtime:
                provider: copilot
              input:
                topic:
                  type: string
                  required: false
                  default: "default"
              limits:
                max_iterations: 5
            agents:
              - name: inner
                prompt: "Work on {{ workflow.input.topic }}"
                routes:
                  - to: "$end"
            output:
              topic: "{{ workflow.input.topic }}"
            """,
        )

        parent_path = tmp_workflow_dir / "parent.yaml"
        parent_path.write_text("dummy", encoding="utf-8")

        config = WorkflowConfig(
            workflow=WorkflowDef(
                name="parent",
                entry_point="sub_wf",
                runtime=RuntimeConfig(provider="copilot"),
                context=ContextConfig(mode="accumulate"),
                limits=LimitsConfig(max_iterations=10),
            ),
            agents=[
                WorkflowStepDef(
                    name="sub_wf",
                    workflow="sub.yaml",
                    # No input_mapping — should forward parent's workflow.input.*
                    routes=[RouteDef(to="$end")],
                ),
            ],
            output={"topic": "{{ sub_wf.output.topic }}"},
        )

        def mock_handler(agent, prompt, context):
            return {"result": "ok"}

        provider = CopilotProvider(mock_handler=mock_handler)
        engine = WorkflowEngine(config, provider, workflow_path=parent_path)
        result = await engine.run({"topic": "Python"})

        # Parent's workflow.input.topic should be forwarded to child
        assert result["topic"] == "Python"

    @pytest.mark.asyncio
    async def test_empty_input_mapping_passes_nothing(self, tmp_workflow_dir: Path) -> None:
        """Test that input_mapping: {} means 'pass no inputs' (not default forwarding)."""
        _write_yaml(
            tmp_workflow_dir / "sub.yaml",
            """\
            workflow:
              name: sub-wf
              entry_point: inner
              runtime:
                provider: copilot
              input:
                topic:
                  type: string
                  required: false
                  default: "fallback"
              limits:
                max_iterations: 5
            agents:
              - name: inner
                prompt: "Work on {{ workflow.input.topic }}"
                routes:
                  - to: "$end"
            output:
              topic: "{{ workflow.input.topic }}"
            """,
        )

        parent_path = tmp_workflow_dir / "parent.yaml"
        parent_path.write_text("dummy", encoding="utf-8")

        config = WorkflowConfig(
            workflow=WorkflowDef(
                name="parent",
                entry_point="sub_wf",
                runtime=RuntimeConfig(provider="copilot"),
                context=ContextConfig(mode="accumulate"),
                limits=LimitsConfig(max_iterations=10),
            ),
            agents=[
                WorkflowStepDef(
                    name="sub_wf",
                    workflow="sub.yaml",
                    input_mapping={},  # Explicitly empty — pass nothing
                    routes=[RouteDef(to="$end")],
                ),
            ],
            output={"topic": "{{ sub_wf.output.topic }}"},
        )

        def mock_handler(agent, prompt, context):
            return {"result": "ok"}

        provider = CopilotProvider(mock_handler=mock_handler)
        engine = WorkflowEngine(config, provider, workflow_path=parent_path)
        result = await engine.run({"topic": "Python"})

        # Empty input_mapping = no inputs passed, child should use its default
        assert result["topic"] == "fallback"

    @pytest.mark.asyncio
    async def test_input_mapping_error_includes_key_name(self, tmp_workflow_dir: Path) -> None:
        """Test that template errors include the failing key name."""
        _write_yaml(
            tmp_workflow_dir / "sub.yaml",
            """\
            workflow:
              name: sub-wf
              entry_point: inner
              runtime:
                provider: copilot
              input:
                value:
                  type: string
                  required: true
              limits:
                max_iterations: 5
            agents:
              - name: inner
                prompt: "Use {{ workflow.input.value }}"
                routes:
                  - to: "$end"
            output:
              result: "done"
            """,
        )

        parent_path = tmp_workflow_dir / "parent.yaml"
        parent_path.write_text("dummy", encoding="utf-8")

        config = WorkflowConfig(
            workflow=WorkflowDef(
                name="parent",
                entry_point="sub_wf",
                runtime=RuntimeConfig(provider="copilot"),
                context=ContextConfig(mode="accumulate"),
                limits=LimitsConfig(max_iterations=10),
            ),
            agents=[
                WorkflowStepDef(
                    name="sub_wf",
                    workflow="sub.yaml",
                    input_mapping={
                        "value": "{{ nonexistent_agent.output.missing }}",
                    },
                    routes=[RouteDef(to="$end")],
                ),
            ],
        )

        mock_provider = MagicMock()
        engine = WorkflowEngine(config, mock_provider, workflow_path=parent_path)

        with pytest.raises(ExecutionError, match="input_mapping key 'value'"):
            await engine.run({})

    @pytest.mark.asyncio
    async def test_no_parent_context_leaks_to_child(self, tmp_workflow_dir: Path) -> None:
        """Test that parent agent outputs are NOT injected into child context."""
        _write_yaml(
            tmp_workflow_dir / "sub.yaml",
            """\
            workflow:
              name: sub-wf
              entry_point: inner
              runtime:
                provider: copilot
              input:
                data:
                  type: string
                  required: true
              limits:
                max_iterations: 5
            agents:
              - name: inner
                prompt: "Use {{ workflow.input.data }}"
                routes:
                  - to: "$end"
            output:
              result: "{{ inner.output.result }}"
            """,
        )

        parent_path = tmp_workflow_dir / "parent.yaml"
        parent_path.write_text("dummy", encoding="utf-8")

        config = WorkflowConfig(
            workflow=WorkflowDef(
                name="parent",
                entry_point="setup",
                runtime=RuntimeConfig(provider="copilot"),
                context=ContextConfig(mode="accumulate"),
                limits=LimitsConfig(max_iterations=10),
            ),
            agents=[
                AgentDef(
                    name="setup",
                    prompt="Setup",
                    routes=[RouteDef(to="sub_wf")],
                ),
                WorkflowStepDef(
                    name="sub_wf",
                    workflow="sub.yaml",
                    input_mapping={"data": "{{ setup.output.value }}"},
                    routes=[RouteDef(to="$end")],
                ),
            ],
            output={"result": "{{ sub_wf.output.result }}"},
        )

        child_contexts: list[dict] = []

        def mock_handler(agent, prompt, context):
            if agent.name == "setup":
                return {"value": "hello"}
            # Capture what the child's inner agent can see
            child_contexts.append(dict(context))
            return {"result": "done"}

        provider = CopilotProvider(mock_handler=mock_handler)
        engine = WorkflowEngine(config, provider, workflow_path=parent_path)
        await engine.run({})

        # Parent's "setup" agent should NOT appear in child's context
        assert len(child_contexts) == 1
        assert "setup" not in child_contexts[0]


class TestSubWorkflowDashboardPath:
    """Tests for engine-driven parent_path / slot_key on dashboard events.

    These keep concurrent for_each-of-workflow iterations addressable in the
    web dashboard without depending on a single shared activeContextPath.
    """

    @pytest.mark.asyncio
    async def test_for_each_subworkflow_emits_distinct_slot_keys(
        self, tmp_workflow_dir: Path
    ) -> None:
        """For-each iterations each get a unique bracketed slot_key."""
        _write_yaml(
            tmp_workflow_dir / "sub.yaml",
            """\
            workflow:
              name: sub-workflow
              entry_point: inner
              runtime:
                provider: copilot
              limits:
                max_iterations: 5
            agents:
              - name: inner
                prompt: "inner {{ workflow.input.item }}"
                routes:
                  - to: "$end"
            output:
              result: "{{ workflow.input.item }}"
            """,
        )

        parent_path = tmp_workflow_dir / "parent.yaml"
        parent_path.write_text("dummy", encoding="utf-8")

        from conductor.config.schema import ForEachDef, OutputField

        config = WorkflowConfig(
            workflow=WorkflowDef(
                name="parent",
                entry_point="finder",
                runtime=RuntimeConfig(provider="copilot"),
                limits=LimitsConfig(max_iterations=20),
            ),
            agents=[
                AgentDef(
                    name="finder",
                    prompt="find",
                    output={"items": OutputField(type="array")},
                    routes=[RouteDef(to="batch")],
                ),
            ],
            for_each=[
                ForEachDef(
                    name="batch",
                    type="for_each",
                    source="finder.output.items",
                    **{"as": "item"},
                    max_concurrent=1,
                    agent=WorkflowStepDef(
                        name="runner",
                        workflow="sub.yaml",
                        input_mapping={"item": "{{ item }}"},
                    ),
                    routes=[RouteDef(to="$end")],
                ),
            ],
            output={"done": "1"},
        )

        events: list[tuple[str, dict]] = []
        emitter = MagicMock()
        emitter.emit.side_effect = lambda ev: events.append((ev.type, dict(ev.data)))

        def _handler(agent, prompt, context):
            if agent.name == "finder":
                return {"items": ["a", "b", "c"]}
            return {"result": "ok"}

        provider = CopilotProvider(mock_handler=_handler)
        engine = WorkflowEngine(config, provider, workflow_path=parent_path, event_emitter=emitter)
        await engine.run({})

        started = [d for t, d in events if t == "subworkflow_started"]
        assert len(started) == 3, f"expected 3 iterations, got {len(started)}"
        slot_keys = sorted(d["slot_key"] for d in started)
        assert slot_keys == ["batch[0]", "batch[1]", "batch[2]"]
        for d in started:
            assert d["parent_path"] == []
            assert d["agent_name"] == "batch"
            assert d.get("iteration") in (1, 2, 3)
            assert d.get("item_key") in ("0", "1", "2")

        completed = [d for t, d in events if t == "subworkflow_completed"]
        assert len(completed) == 3
        completed_slots = sorted(d["slot_key"] for d in completed)
        assert completed_slots == ["batch[0]", "batch[1]", "batch[2]"]

    @pytest.mark.asyncio
    async def test_sequential_subworkflow_emits_parent_path_and_slot_key(
        self, tmp_workflow_dir: Path
    ) -> None:
        """Sequential sub-workflow emits parent_path=[] and slot_key=agent.name."""
        _write_yaml(
            tmp_workflow_dir / "sub.yaml",
            """\
            workflow:
              name: sub
              entry_point: inner
              runtime:
                provider: copilot
              limits:
                max_iterations: 5
            agents:
              - name: inner
                prompt: "inner"
                routes:
                  - to: "$end"
            output:
              result: "done"
            """,
        )

        parent_path = tmp_workflow_dir / "parent.yaml"
        parent_path.write_text("dummy", encoding="utf-8")

        config = WorkflowConfig(
            workflow=WorkflowDef(
                name="parent",
                entry_point="research",
                runtime=RuntimeConfig(provider="copilot"),
                limits=LimitsConfig(max_iterations=10),
            ),
            agents=[
                WorkflowStepDef(
                    name="research",
                    workflow="sub.yaml",
                    routes=[RouteDef(to="$end")],
                ),
            ],
            output={"result": "{{ research.output.result }}"},
        )

        events: list[tuple[str, dict]] = []
        emitter = MagicMock()
        emitter.emit.side_effect = lambda ev: events.append((ev.type, dict(ev.data)))

        provider = CopilotProvider(mock_handler=lambda agent, prompt, context: {"result": "ok"})
        engine = WorkflowEngine(config, provider, workflow_path=parent_path, event_emitter=emitter)
        await engine.run({})

        started = [d for t, d in events if t == "subworkflow_started"]
        completed = [d for t, d in events if t == "subworkflow_completed"]
        assert len(started) == 1, f"expected 1 subworkflow_started, got {len(started)}"
        assert started[0]["agent_name"] == "research"
        assert started[0]["parent_path"] == []
        assert started[0]["slot_key"] == "research"
        assert len(completed) == 1
        assert completed[0]["parent_path"] == []
        assert completed[0]["slot_key"] == "research"

        # The child engine auto-stamps subworkflow_path on every event it emits
        # so the dashboard can route per-context state correctly.
        child_workflow_completed = [
            d
            for t, d in events
            if t == "workflow_completed" and d.get("subworkflow_path") == ["research"]
        ]
        assert len(child_workflow_completed) == 1

    @pytest.mark.asyncio
    async def test_subworkflow_failed_event_carries_parent_path_and_slot_key(
        self, tmp_workflow_dir: Path
    ) -> None:
        """When a sub-workflow raises, subworkflow_failed carries dashboard fields.

        The success path is asserted in
        ``test_sequential_subworkflow_emits_parent_path_and_slot_key`` —
        this complements it by exercising the exception branch in
        ``WorkflowEngine`` (which emits subworkflow_failed before re-raising).
        """
        _write_yaml(
            tmp_workflow_dir / "sub.yaml",
            """\
            workflow:
              name: sub-broken
              entry_point: inner
              runtime:
                provider: copilot
              limits:
                max_iterations: 5
            agents:
              - name: inner
                prompt: "inner"
                routes:
                  - to: nonexistent_target
            output:
              result: "{{ inner.output.result }}"
            """,
        )

        parent_path = tmp_workflow_dir / "parent.yaml"
        parent_path.write_text("dummy", encoding="utf-8")

        config = WorkflowConfig(
            workflow=WorkflowDef(
                name="parent",
                entry_point="research",
                runtime=RuntimeConfig(provider="copilot"),
                limits=LimitsConfig(max_iterations=10),
            ),
            agents=[
                WorkflowStepDef(
                    name="research",
                    workflow="sub.yaml",
                    routes=[RouteDef(to="$end")],
                ),
            ],
            output={"result": "{{ research.output.result }}"},
        )

        events: list[tuple[str, dict]] = []
        emitter = MagicMock()
        emitter.emit.side_effect = lambda ev: events.append((ev.type, dict(ev.data)))

        provider = CopilotProvider(mock_handler=lambda agent, prompt, context: {"result": "ok"})
        engine = WorkflowEngine(config, provider, workflow_path=parent_path, event_emitter=emitter)

        with pytest.raises(ExecutionError):
            await engine.run({})

        failed = [d for t, d in events if t == "subworkflow_failed"]
        assert len(failed) == 1, f"expected 1 subworkflow_failed event, got {len(failed)}"
        assert failed[0]["agent_name"] == "research"
        assert failed[0]["parent_path"] == []
        assert failed[0]["slot_key"] == "research"
        assert "error_type" in failed[0]
        assert "message" in failed[0]

    @pytest.mark.asyncio
    async def test_nested_subworkflow_path_accumulates(self, tmp_workflow_dir: Path) -> None:
        """At depth >= 2, subworkflow_path on auto-stamped events chains correctly.

        Parent -> mid (workflow) -> leaf (workflow). Events emitted by the
        leaf engine must carry subworkflow_path = ["mid", "leaf"], proving
        ``_dashboard_context_path`` accumulates across nesting levels.
        """
        _write_yaml(
            tmp_workflow_dir / "leaf.yaml",
            """\
            workflow:
              name: leaf
              entry_point: leaf_inner
              runtime:
                provider: copilot
              limits:
                max_iterations: 5
            agents:
              - name: leaf_inner
                prompt: "leaf"
                routes:
                  - to: "$end"
            output:
              result: "leaf_done"
            """,
        )
        _write_yaml(
            tmp_workflow_dir / "mid.yaml",
            """\
            workflow:
              name: mid
              entry_point: leaf
              runtime:
                provider: copilot
              limits:
                max_iterations: 5
            agents:
              - name: leaf
                type: workflow
                workflow: leaf.yaml
                routes:
                  - to: "$end"
            output:
              result: "{{ leaf.output.result }}"
            """,
        )

        parent_path = tmp_workflow_dir / "parent.yaml"
        parent_path.write_text("dummy", encoding="utf-8")

        config = WorkflowConfig(
            workflow=WorkflowDef(
                name="parent",
                entry_point="mid",
                runtime=RuntimeConfig(provider="copilot"),
                limits=LimitsConfig(max_iterations=10),
            ),
            agents=[
                WorkflowStepDef(
                    name="mid",
                    workflow="mid.yaml",
                    routes=[RouteDef(to="$end")],
                ),
            ],
            output={"result": "{{ mid.output.result }}"},
        )

        events: list[tuple[str, dict]] = []
        emitter = MagicMock()
        emitter.emit.side_effect = lambda ev: events.append((ev.type, dict(ev.data)))

        provider = CopilotProvider(mock_handler=lambda a, p, c: {"result": "ok"})
        engine = WorkflowEngine(config, provider, workflow_path=parent_path, event_emitter=emitter)
        await engine.run({})

        # Events from the leaf engine must carry the full slot-key chain.
        leaf_workflow_completed = [
            d
            for t, d in events
            if t == "workflow_completed" and d.get("subworkflow_path") == ["mid", "leaf"]
        ]
        assert len(leaf_workflow_completed) == 1, (
            "expected workflow_completed from depth-2 engine carrying "
            "subworkflow_path=['mid', 'leaf']"
        )

        # Mid engine emits its own workflow_completed at depth 1.
        mid_workflow_completed = [
            d
            for t, d in events
            if t == "workflow_completed" and d.get("subworkflow_path") == ["mid"]
        ]
        assert len(mid_workflow_completed) == 1

        # Root engine's workflow_completed has no subworkflow_path stamp.
        root_workflow_completed = [
            d for t, d in events if t == "workflow_completed" and "subworkflow_path" not in d
        ]
        assert len(root_workflow_completed) == 1

        # Nested subworkflow_started carries parent_path = ["mid"].
        nested_started = [
            d for t, d in events if t == "subworkflow_started" and d.get("parent_path") == ["mid"]
        ]
        assert len(nested_started) == 1
        assert nested_started[0]["agent_name"] == "leaf"
        assert nested_started[0]["slot_key"] == "leaf"

    @pytest.mark.asyncio
    async def test_concurrent_for_each_subworkflow_emits_distinct_slot_keys(
        self, tmp_workflow_dir: Path
    ) -> None:
        """For-each iterations get distinct slot_keys even with max_concurrent > 1.

        The existing ``test_for_each_subworkflow_emits_distinct_slot_keys``
        runs with max_concurrent=1 (sequential). This variant uses
        max_concurrent=3 so iterations actually overlap, proving that
        slot_key uniqueness is not an artifact of serial execution.
        """
        _write_yaml(
            tmp_workflow_dir / "sub.yaml",
            """\
            workflow:
              name: sub-workflow
              entry_point: inner
              runtime:
                provider: copilot
              limits:
                max_iterations: 5
            agents:
              - name: inner
                prompt: "inner {{ workflow.input.item }}"
                routes:
                  - to: "$end"
            output:
              result: "{{ workflow.input.item }}"
            """,
        )

        parent_path = tmp_workflow_dir / "parent.yaml"
        parent_path.write_text("dummy", encoding="utf-8")

        from conductor.config.schema import ForEachDef, OutputField

        config = WorkflowConfig(
            workflow=WorkflowDef(
                name="parent",
                entry_point="finder",
                runtime=RuntimeConfig(provider="copilot"),
                limits=LimitsConfig(max_iterations=20),
            ),
            agents=[
                AgentDef(
                    name="finder",
                    prompt="find",
                    output={"items": OutputField(type="array")},
                    routes=[RouteDef(to="batch")],
                ),
            ],
            for_each=[
                ForEachDef(
                    name="batch",
                    type="for_each",
                    source="finder.output.items",
                    **{"as": "item"},
                    max_concurrent=3,
                    agent=WorkflowStepDef(
                        name="runner",
                        workflow="sub.yaml",
                        input_mapping={"item": "{{ item }}"},
                    ),
                    routes=[RouteDef(to="$end")],
                ),
            ],
            output={"done": "1"},
        )

        events: list[tuple[str, dict]] = []
        emitter = MagicMock()
        emitter.emit.side_effect = lambda ev: events.append((ev.type, dict(ev.data)))

        def _handler(agent, prompt, context):
            if agent.name == "finder":
                return {"items": ["x", "y", "z"]}
            return {"result": "ok"}

        provider = CopilotProvider(mock_handler=_handler)
        engine = WorkflowEngine(config, provider, workflow_path=parent_path, event_emitter=emitter)
        await engine.run({})

        started = [d for t, d in events if t == "subworkflow_started"]
        assert len(started) == 3
        slot_keys = {d["slot_key"] for d in started}
        assert slot_keys == {"batch[0]", "batch[1]", "batch[2]"}, (
            "concurrent iterations must each get a distinct slot_key"
        )

        # Each iteration's child engine must auto-stamp its own slot key
        # on outgoing events (this is what keeps concurrent dashboard
        # contexts isolated under for_each-of-workflow).
        child_completed_paths = {
            tuple(d["subworkflow_path"])
            for t, d in events
            if t == "workflow_completed" and "subworkflow_path" in d
        }
        assert child_completed_paths == {
            ("batch[0]",),
            ("batch[1]",),
            ("batch[2]",),
        }

    @pytest.mark.parametrize("reverse", [False, True])
    async def test_concurrent_for_each_subworkflow_gates_follow_presentation_order(
        self, tmp_workflow_dir: Path, reverse: bool
    ) -> None:
        """A real dashboard routes answers to concurrent child resolvers."""
        from conductor.engine.workflow import RunContext
        from conductor.web.server import WebDashboard

        _write_yaml(
            tmp_workflow_dir / "child.yaml",
            """\
            workflow:
              name: child
              entry_point: review
              runtime:
                provider: copilot
              input:
                item: {type: string}
              limits:
                max_iterations: 5
            agents:
              - name: review
                type: human_gate
                prompt: "Review {{ workflow.input.item }}?"
                options:
                  - {label: Approve, value: approve, route: "$end"}
                  - {label: Reject, value: reject, route: "$end"}
            output:
              item: "{{ workflow.input.item }}"
              decision: "{{ review.output.selected }}"
            """,
        )
        parent_path = tmp_workflow_dir / "parent.yaml"
        parent_path.write_text("dummy", encoding="utf-8")
        config = WorkflowConfig(
            workflow=WorkflowDef(
                name="parent-gates",
                entry_point="batch",
                runtime=RuntimeConfig(provider="copilot"),
                input={"items": InputDef(type="array", default=["oldest", "newest"])},
                limits=LimitsConfig(max_iterations=10),
            ),
            agents=[],
            for_each=[
                ForEachDef(
                    name="batch",
                    type="for_each",
                    source="workflow.input.items",
                    **{"as": "item"},
                    max_concurrent=2,
                    agent=WorkflowStepDef(
                        name="runner",
                        workflow="child.yaml",
                        input_mapping={"item": "{{ item }}"},
                    ),
                    routes=[RouteDef(to="$end")],
                )
            ],
            output={
                "first_decision": "{{ batch.outputs[0].decision }}",
                "second_decision": "{{ batch.outputs[1].decision }}",
            },
        )
        emitter = WorkflowEventEmitter()
        dashboard = WebDashboard(emitter, host="127.0.0.1", port=0)
        presentations: list[list[str]] = []
        first_presented = asyncio.Event()
        all_presented = asyncio.Event()

        def _record(event: WorkflowEvent) -> None:
            if event.type == "gate_presented":
                presentations.append(event.data["subworkflow_path"])
                if event.data["prompt"] == "Review newest?":
                    first_presented.set()
                if len(presentations) == 2:
                    all_presented.set()

        emitter.subscribe(_record)
        engine = WorkflowEngine(
            config,
            CopilotProvider(mock_handler=lambda *args: {}),
            workflow_path=parent_path,
            event_emitter=emitter,
            web_dashboard=dashboard,
            run_context=RunContext(bg_mode=True),
        )

        if reverse:
            execute = engine._execute_subworkflow_with_inputs

            async def _reverse(agent, inputs, slot_key=None):
                if inputs["item"] == "oldest":
                    await asyncio.wait_for(first_presented.wait(), timeout=5)
                return await execute(agent, inputs, slot_key)

            engine._execute_subworkflow_with_inputs = _reverse

        run = asyncio.create_task(engine.run({}))
        try:
            await asyncio.wait_for(all_presented.wait(), timeout=5)
        except BaseException:
            run.cancel()
            await asyncio.gather(run, return_exceptions=True)
            raise

        status = dashboard.gate_status_payload()
        gates = status["gates"]
        assert [gate["subworkflow_path"] for gate in gates] == presentations
        assert {tuple(gate["subworkflow_path"]) for gate in gates} == {("batch[0]",), ("batch[1]",)}
        if reverse:
            assert presentations == [["batch[1]"], ["batch[0]"]]
        answers = {"batch[0]": "reject", "batch[1]": "approve"}
        for gate in gates:
            path = gate["subworkflow_path"][0]
            outcome = dashboard.submit_gate_response(
                {
                    "agent_name": gate["agent_name"],
                    "selected_value": answers[path],
                    "prompt_id": gate["prompt_id"],
                }
            )
            assert outcome.accepted

        result = await asyncio.wait_for(run, timeout=5)
        assert result == {
            "first_decision": "reject",
            "second_decision": "approve",
        }
        assert dashboard.gate_status_payload()["waiting"] is False


async def _gate_presentations(dashboard, count: int) -> None:
    """Assert the current number of real engine registrations without waiting."""
    if len(dashboard.gate_status_payload()["gates"]) != count:
        pytest.fail(f"{count} concurrent human gates were not presented")


async def _wait_for_event(engine, events, event_type: str, predicate=lambda data: True) -> None:
    """Wait for an event, including one already written before subscription."""
    seen = asyncio.Event()

    def _check(event):
        if event.type == event_type and predicate(event.data):
            seen.set()

    for event in events:
        _check(event)
    engine._event_emitter.subscribe(_check)
    try:
        await asyncio.wait_for(seen.wait(), timeout=5)
    finally:
        engine._event_emitter.unsubscribe(_check)


class TestDuplicateForEachGateSlots:
    @pytest.mark.parametrize("key_by", [False, True])
    async def test_unique_or_index_slots_and_output_keys_are_unchanged(
        self, tmp_path: Path, key_by: bool
    ) -> None:
        events, dashboard, engine = self._setup(tmp_path, ("one", "two"), key_by=key_by)
        run = asyncio.create_task(engine.run({}))
        try:
            await _wait_for_event(
                engine,
                events,
                "gate_presented",
                lambda data: sum(e.type == "gate_presented" for e in events) == 2,
            )
            expected = {"batch[one]", "batch[two]"} if key_by else {"batch[0]", "batch[1]"}
            assert {
                e.data["slot_key"] for e in events if e.type == "subworkflow_started"
            } == expected
            assert {e.data["item_key"] for e in events if e.type == "subworkflow_started"} == (
                {"one", "two"} if key_by else {"0", "1"}
            )
            for gate in dashboard.gate_status_payload()["gates"]:
                assert dashboard.submit_gate_response(
                    {
                        "agent_name": gate["agent_name"],
                        "selected_value": "approve",
                        "prompt_id": gate["prompt_id"],
                    }
                ).accepted
            await asyncio.wait_for(run, timeout=5)
            assert {
                e.data["slot_key"] for e in events if e.type == "subworkflow_completed"
            } == expected
            output = engine.context.to_dict()["agent_outputs"]["batch"]["outputs"]
            if key_by:
                assert set(output) == {"one", "two"}
            else:
                assert len(output) == 2
        finally:
            if not run.done():
                run.cancel()
                await asyncio.gather(run, return_exceptions=True)

    @pytest.mark.parametrize("answer_first", [0, 1])
    @pytest.mark.parametrize(
        ("keys", "expected"),
        [
            (("same", "same"), ["batch[same]", "batch[same#1]"]),
            (("same", "same#1", "same"), ["batch[same]", "batch[same#1]", "batch[same#2]"]),
            (("same#1", "same", "same"), ["batch[same#1]", "batch[same]", "batch[same#2]"]),
        ],
    )
    async def test_duplicate_visible_keys_keep_both_gates_and_fleet_status(
        self, tmp_path: Path, answer_first: int, keys: tuple[str, ...], expected: list[str]
    ) -> None:
        events, dashboard, engine = self._setup(tmp_path, keys)
        run = asyncio.create_task(engine.run({}))
        try:
            await _wait_for_event(
                engine,
                events,
                "gate_presented",
                lambda data: sum(e.type == "gate_presented" for e in events) == len(keys),
            )
            await _gate_presentations(dashboard, len(keys))
            status = dashboard.gate_status_payload()
            slots = [gate["subworkflow_path"][0] for gate in status["gates"]]
            assert len(set(slots)) == len(keys)
            assert set(slots) == set(expected)
            assert [
                e.data["subworkflow_path"][0] for e in events if e.type == "gate_presented"
            ] == slots
            snapshot = _scan_events([e.to_dict() for e in events])
            assert len(snapshot.open_gates) == len(keys)
            remaining_slots = set(slots)
            order = [answer_first, *[i for i in range(len(keys)) if i != answer_first]]
            for index in order:
                gate = next(g for g in status["gates"] if g["subworkflow_path"][0] == slots[index])
                assert dashboard.submit_gate_response(
                    {
                        "agent_name": gate["agent_name"],
                        "selected_value": "approve",
                        "prompt_id": gate["prompt_id"],
                    }
                ).accepted
                remaining_slots.remove(slots[index])
                await _wait_for_event(
                    engine,
                    events,
                    "subworkflow_completed",
                    lambda data, slot=slots[index]: data.get("slot_key") == slot,
                )
                await _gate_presentations(dashboard, len(remaining_slots))
                remaining = dashboard.gate_status_payload()
                assert {g["subworkflow_path"][0] for g in remaining["gates"]} == remaining_slots
                snapshot = _scan_events([e.to_dict() for e in events])
                assert len(snapshot.open_gates) == len(remaining_slots)
                assert snapshot.status == ("at-gate" if remaining_slots else "running")
            await asyncio.wait_for(run, timeout=5)
        finally:
            if not run.done():
                run.cancel()
                await asyncio.gather(run, return_exceptions=True)

    @pytest.mark.parametrize("resume", [False, True])
    async def test_secret_slot_keys_are_redacted_in_engine_status_and_cli(
        self, tmp_path: Path, resume: bool
    ) -> None:
        from unittest.mock import patch

        from typer.testing import CliRunner

        from conductor.cli.app import app
        from conductor.engine.checkpoint import CheckpointManager
        from conductor.engine.context import WorkflowContext
        from conductor.engine.limits import LimitEnforcer
        from conductor.redaction import RunRedactor

        secrets = ("private-alpha-123", "private-beta-456")
        redactor = RunRedactor()
        events, dashboard, engine = self._setup(tmp_path, secrets, redactor=redactor)
        engine._gate_poll_interval = 0.01
        run = asyncio.create_task(engine.run({}))
        try:
            await _wait_for_event(
                engine,
                events,
                "gate_presented",
                lambda data: sum(e.type == "gate_presented" for e in events) == 2,
            )
            await _gate_presentations(dashboard, 2)
            if resume:
                run.cancel()
                await asyncio.gather(run, return_exceptions=True)
                with patch.object(CheckpointManager, "get_checkpoints_dir", return_value=tmp_path):
                    path = engine._write_checkpoint(None, "failure")
                assert path is not None
                cp = CheckpointManager.load_checkpoint(path)
                events, dashboard, engine = self._setup(tmp_path, secrets, redactor=redactor)
                engine._gate_poll_interval = 0.01
                engine.set_context(WorkflowContext.from_dict(cp.context))
                engine.set_limits(
                    LimitEnforcer.from_dict(
                        cp.limits, timeout_seconds=None, budget_usd=None, budget_mode="audit"
                    )
                )
                run = asyncio.create_task(engine.resume(cp.current_agent, checkpoint=cp))
                await _wait_for_event(
                    engine,
                    events,
                    "gate_presented",
                    lambda data: sum(e.type == "gate_presented" for e in events) == 2,
                )
                await _gate_presentations(dashboard, 2)
            status = dashboard.gate_status_payload()
            paths = [gate["subworkflow_path"][0] for gate in status["gates"]]
            assert set(paths) == {"batch[***redacted***]", "batch[***redacted***#1]"}
            assert [
                e.data["subworkflow_path"][0] for e in events if e.type == "gate_presented"
            ] == paths
            assert all(secret not in json.dumps(status) for secret in secrets)
            response = MagicMock()
            response.status_code = 200
            response.json.return_value = status
            with patch("httpx.get", return_value=response), patch("httpx.post") as post:
                result = CliRunner().invoke(
                    app, ["gate", "respond", "-p", "8080", "-c", "approve", "--agent", "wrong"]
                )
            assert result.exit_code == 1
            assert "batch[***redacted***]" in result.output
            assert all(secret not in result.output for secret in secrets)
            post.assert_not_called()
            for gate in status["gates"]:
                assert dashboard.submit_gate_response(
                    {
                        "agent_name": gate["agent_name"],
                        "selected_value": "approve",
                        "prompt_id": gate["prompt_id"],
                    }
                ).accepted
            await asyncio.wait_for(run, timeout=5)
        finally:
            if not run.done():
                run.cancel()
                await asyncio.gather(run, return_exceptions=True)

    async def test_fail_fast_removes_the_parked_duplicate_sibling(self, tmp_path: Path) -> None:
        events, dashboard, engine = self._setup(tmp_path, ("same", "same"))
        run = asyncio.create_task(engine.run({}))
        try:
            await _wait_for_event(
                engine,
                events,
                "gate_presented",
                lambda data: sum(e.type == "gate_presented" for e in events) == 2,
            )
            await _gate_presentations(dashboard, 2)
            gate = dashboard.gate_status_payload()["gates"][0]
            assert dashboard.submit_gate_response(
                {
                    "agent_name": gate["agent_name"],
                    "selected_value": "reject",
                    "prompt_id": gate["prompt_id"],
                }
            ).accepted
            with pytest.raises(ExecutionError):
                await asyncio.wait_for(run, timeout=5)
            assert dashboard.gate_status_payload()["waiting"] is False
            snapshot = _scan_events([e.to_dict() for e in events])
            assert snapshot.status == "failed"
            assert snapshot.open_gates == []
            assert len({e.data["slot_key"] for e in events if e.type == "subworkflow_started"}) == 2
            assert [e.data["slot_key"] for e in events if e.type == "subworkflow_failed"] == gate[
                "subworkflow_path"
            ]
        finally:
            if not run.done():
                run.cancel()
                await asyncio.gather(run, return_exceptions=True)

    async def test_nested_duplicate_groups_keep_their_own_slot_identities(
        self, tmp_path: Path
    ) -> None:
        events, dashboard, engine = self._setup(tmp_path, ("same", "same"), nested=True)
        run = asyncio.create_task(engine.run({}))
        try:
            await _wait_for_event(
                engine,
                events,
                "gate_presented",
                lambda data: sum(e.type == "gate_presented" for e in events) == 4,
            )
            await _gate_presentations(dashboard, 4)
            paths = {tuple(g["subworkflow_path"]) for g in dashboard.gate_status_payload()["gates"]}
            assert paths == {
                (outer, inner)
                for outer in ("batch[same]", "batch[same#1]")
                for inner in ("inner[same]", "inner[same#1]")
            }
            for gate in dashboard.gate_status_payload()["gates"]:
                assert dashboard.submit_gate_response(
                    {
                        "agent_name": gate["agent_name"],
                        "selected_value": "approve",
                        "prompt_id": gate["prompt_id"],
                    }
                ).accepted
            await asyncio.wait_for(run, timeout=5)
            assert _scan_events([e.to_dict() for e in events]).open_gates == []
        finally:
            if not run.done():
                run.cancel()
                await asyncio.gather(run, return_exceptions=True)

    @staticmethod
    def _setup(tmp_path: Path, keys: tuple[str, ...], *, redactor=None, nested=False, key_by=True):
        from conductor.engine.workflow import RunContext
        from conductor.web.server import WebDashboard

        leaf = """
            workflow:
              name: child
              entry_point: review
              runtime: {provider: copilot}
              input:
                item: {type: object}
            agents:
              - name: review
                type: human_gate
                prompt: "Review {{ workflow.input.item.value }}?"
                options:
                  - {label: Approve, value: approve, route: "$end"}
                  - {label: Reject, value: reject, route: fail}
              - name: fail
                type: terminate
                status: failed
                reason: intentional
            output:
              value: "{{ workflow.input.item.value }}"
        """
        if nested:
            _write_yaml(tmp_path / "leaf.yaml", leaf)
            _write_yaml(
                tmp_path / "child.yaml",
                """
                workflow:
                  name: nested
                  entry_point: inner
                  runtime: {provider: copilot}
                  input:
                    item: {type: object}
                agents: []
                for_each:
                  - name: inner
                    type: for_each
                    source: workflow.input.item.items
                    as: part
                    key_by: key
                    max_concurrent: 2
                    agent:
                      name: leaf
                      type: workflow
                      workflow: leaf.yaml
                      input_mapping: {item: "{{ part | tojson }}"}
                    routes: [{to: "$end"}]
            """,
            )
        else:
            _write_yaml(tmp_path / "child.yaml", leaf)
        parent = tmp_path / "parent.yaml"
        parent.write_text("dummy")
        config = WorkflowConfig(
            workflow=WorkflowDef(
                name="parent",
                entry_point="batch",
                runtime=RuntimeConfig(provider="copilot"),
                input={
                    "items": InputDef(
                        type="array",
                        default=[
                            {
                                "key": key,
                                "value": str(index),
                                "items": [
                                    {"key": "same", "value": f"{index}-0"},
                                    {"key": "same", "value": f"{index}-1"},
                                ],
                            }
                            for index, key in enumerate(keys)
                        ],
                    )
                },
            ),
            agents=[],
            for_each=[
                ForEachDef(
                    name="batch",
                    type="for_each",
                    source="workflow.input.items",
                    **{"as": "item"},
                    key_by="key" if key_by else None,
                    max_concurrent=len(keys),
                    agent=WorkflowStepDef(
                        name="runner",
                        workflow="child.yaml",
                        input_mapping={"item": "{{ item | tojson }}"},
                    ),
                    routes=[RouteDef(to="$end")],
                )
            ],
        )
        events: list[WorkflowEvent] = []
        emitter = WorkflowEventEmitter()
        emitter.subscribe(events.append)
        if redactor is not None:

            def _register(event):
                if event.type == "workflow_started":
                    redactor.register(keys)

            emitter.subscribe(_register)
        dashboard = WebDashboard(emitter, host="127.0.0.1", port=0)
        engine = WorkflowEngine(
            config,
            CopilotProvider(mock_handler=lambda *args: {}),
            workflow_path=parent,
            event_emitter=emitter,
            web_dashboard=dashboard,
            run_context=RunContext(bg_mode=True),
            redactor=redactor,
        )
        return events, dashboard, engine


class TestRegistrySubWorkflowResolution:
    """Tests for _resolve_subworkflow_path with registry references."""

    @pytest.mark.asyncio
    async def test_registry_ref_resolved_and_executed(
        self, tmp_workflow_dir: Path, tmp_path: Path
    ) -> None:
        """Registry reference fetches workflow and executes it.

        Mocks only ``fetch_workflow`` so that the engine's real
        ``_resolve_subworkflow_path`` runs end-to-end: real ``resolve_ref``
        parses the ``analysis@team-a#v1.0.0`` syntax, real precedence check
        confirms no local file shadows it, and the registry branch is taken.
        """
        from unittest.mock import patch

        # Write a real cached sub-workflow to a temp location
        cached_sub = tmp_path / "sub.yaml"
        _write_yaml(
            cached_sub,
            """\
            workflow:
              name: sub-from-registry
              entry_point: inner
              runtime:
                provider: copilot
              limits:
                max_iterations: 10
            agents:
              - name: inner
                type: agent
                prompt: do it
                routes:
                  - to: "$end"
            output:
              result: "{{ inner.output.result }}"
            """,
        )

        parent_path = tmp_workflow_dir / "parent.yaml"
        parent_path.write_text("dummy", encoding="utf-8")

        config = WorkflowConfig(
            workflow=WorkflowDef(
                name="parent",
                entry_point="sub_wf",
                runtime=RuntimeConfig(provider="copilot"),
                context=ContextConfig(mode="accumulate"),
                limits=LimitsConfig(max_iterations=10),
            ),
            agents=[
                WorkflowStepDef(
                    name="sub_wf",
                    workflow="analysis@team-a#v1.0.0",
                    routes=[RouteDef(to="$end")],
                ),
            ],
            output={"result": "{{ sub_wf.output.result }}"},
        )

        # Set up a real registry config so resolve_ref can find "team-a"
        from conductor.registry.config import RegistriesConfig, RegistryEntry, RegistryType

        registry_config = RegistriesConfig(
            registries={
                "team-a": RegistryEntry(
                    type=RegistryType.github,
                    source="https://github.com/example/team-a",
                ),
            },
        )

        def mock_handler(agent, prompt, context):
            return {"result": "registry-result"}

        from conductor.providers.copilot import CopilotProvider

        provider = CopilotProvider(mock_handler=mock_handler)

        # Patch the registry config loader (used by resolve_ref) and
        # fetch_workflow (the network boundary). Real resolve_ref parses
        # the ref string and looks up the registry; real
        # _resolve_subworkflow_path is exercised end-to-end.
        with (
            patch("conductor.registry.resolver.load_config", return_value=registry_config),
            patch("conductor.registry.cache.fetch_workflow", return_value=cached_sub),
        ):
            engine = WorkflowEngine(config, provider, workflow_path=parent_path)
            result = await engine.run({})

        assert result.get("result") == "registry-result"

    @pytest.mark.asyncio
    async def test_registry_fetch_failure_raises_execution_error(
        self, tmp_workflow_dir: Path
    ) -> None:
        """Registry fetch failure is wrapped in ExecutionError with agent context."""
        from unittest.mock import patch

        from conductor.exceptions import ExecutionError
        from conductor.registry.errors import RegistryError

        parent_path = tmp_workflow_dir / "parent.yaml"
        parent_path.write_text("dummy", encoding="utf-8")

        config = WorkflowConfig(
            workflow=WorkflowDef(
                name="parent",
                entry_point="sub_wf",
                runtime=RuntimeConfig(provider="copilot"),
                context=ContextConfig(mode="accumulate"),
                limits=LimitsConfig(max_iterations=10),
            ),
            agents=[
                WorkflowStepDef(
                    name="sub_wf",
                    workflow="missing@unknown-registry#v1.0.0",
                    routes=[RouteDef(to="$end")],
                ),
            ],
        )

        mock_provider = MagicMock()
        engine = WorkflowEngine(config, mock_provider, workflow_path=parent_path)

        # Patch resolve_ref to return a registry kind, then patch fetch_workflow to fail
        from conductor.registry.config import RegistryEntry, RegistryType
        from conductor.registry.resolver import ResolvedRef

        fake_entry = RegistryEntry(type=RegistryType.github, source="https://github.com/x/y")
        fake_resolved = ResolvedRef(
            kind="registry",
            workflow="missing",
            registry_name="unknown-registry",
            ref="v1.0.0",
            registry_entry=fake_entry,
        )

        with (
            patch("conductor.registry.resolver.resolve_ref", return_value=fake_resolved),
            patch(
                "conductor.registry.cache.fetch_workflow",
                side_effect=RegistryError("not found"),
            ),
            pytest.raises(ExecutionError, match="Failed to fetch sub-workflow"),
        ):
            await engine.run({})

    @pytest.mark.asyncio
    async def test_local_file_takes_precedence_over_registry(self, tmp_workflow_dir: Path) -> None:
        """An extensionless name that matches a local file is not treated as registry ref."""
        # Create a local file named "analysis" (no extension) beside the parent
        analysis_path = tmp_workflow_dir / "analysis"
        _write_yaml(
            analysis_path,
            """\
            workflow:
              name: analysis
              entry_point: step
              runtime:
                provider: copilot
              limits:
                max_iterations: 10
            agents:
              - name: step
                type: agent
                prompt: analyze
                routes:
                  - to: "$end"
            output:
              result: "{{ step.output.result }}"
            """,
        )

        parent_path = tmp_workflow_dir / "parent.yaml"
        parent_path.write_text("dummy", encoding="utf-8")

        config = WorkflowConfig(
            workflow=WorkflowDef(
                name="parent",
                entry_point="sub_wf",
                runtime=RuntimeConfig(provider="copilot"),
                context=ContextConfig(mode="accumulate"),
                limits=LimitsConfig(max_iterations=10),
            ),
            agents=[
                WorkflowStepDef(
                    name="sub_wf",
                    workflow="analysis",  # extensionless — local file wins
                    routes=[RouteDef(to="$end")],
                ),
            ],
            output={"result": "{{ sub_wf.output.result }}"},
        )

        from conductor.providers.copilot import CopilotProvider

        provider = CopilotProvider(mock_handler=lambda agent, prompt, context: {"result": "local"})

        # Patch resolve_ref to verify it is NOT called when a local file
        # exists — the precedence check must short-circuit before parsing.
        from unittest.mock import patch

        with patch("conductor.registry.resolver.resolve_ref") as mock_resolve_ref:
            engine = WorkflowEngine(config, provider, workflow_path=parent_path)
            result = await engine.run({})

        assert result.get("result") == "local"
        mock_resolve_ref.assert_not_called()

    @pytest.mark.asyncio
    async def test_malformed_registry_ref_raises_execution_error(
        self, tmp_workflow_dir: Path
    ) -> None:
        """Malformed registry ref raises ExecutionError with helpful message."""
        parent_path = tmp_workflow_dir / "parent.yaml"
        parent_path.write_text("dummy", encoding="utf-8")

        config = WorkflowConfig(
            workflow=WorkflowDef(
                name="parent",
                entry_point="sub_wf",
                runtime=RuntimeConfig(provider="copilot"),
                context=ContextConfig(mode="accumulate"),
                limits=LimitsConfig(max_iterations=10),
            ),
            agents=[
                WorkflowStepDef(
                    name="sub_wf",
                    workflow="a@b@c",  # two '@' signs — malformed
                    routes=[RouteDef(to="$end")],
                ),
            ],
        )

        mock_provider = MagicMock()
        engine = WorkflowEngine(config, mock_provider, workflow_path=parent_path)

        with pytest.raises(ExecutionError, match="Failed to resolve sub-workflow"):
            await engine.run({})

    @pytest.mark.asyncio
    async def test_resume_re_resolves_registry_ref_to_same_path(
        self, tmp_workflow_dir: Path, tmp_path: Path
    ) -> None:
        """On resume, a registry sub-workflow ref is re-resolved cleanly.

        Verifies the documented compatibility behavior: ``_resolve_subworkflow_path``
        is called again during ``engine.resume()``, and for a SHA-pinned (or cached)
        registry ref, ``fetch_workflow`` returns the same local cached path it
        returned on the original run. This is the determinism guarantee for resume.
        """
        from unittest.mock import patch

        from conductor.engine.checkpoint import CheckpointManager
        from conductor.engine.context import WorkflowContext
        from conductor.engine.limits import LimitEnforcer
        from conductor.exceptions import ProviderError
        from conductor.providers.copilot import CopilotProvider
        from conductor.registry.config import RegistryEntry, RegistryType
        from conductor.registry.resolver import ResolvedRef

        # Set up a real cached sub-workflow file
        cached_sub = tmp_path / "cache" / "team-a" / "analysis" / "abcdef123456" / "analysis.yaml"
        cached_sub.parent.mkdir(parents=True)
        _write_yaml(
            cached_sub,
            """\
            workflow:
              name: analysis
              entry_point: do_work
              runtime:
                provider: copilot
              limits:
                max_iterations: 10
            agents:
              - name: do_work
                type: agent
                prompt: analyze
                routes:
                  - to: "$end"
            output:
              result: "{{ do_work.output.result }}"
            """,
        )

        parent_path = tmp_workflow_dir / "parent.yaml"
        parent_path.write_text("dummy", encoding="utf-8")

        config = WorkflowConfig(
            workflow=WorkflowDef(
                name="parent",
                entry_point="planner",
                runtime=RuntimeConfig(provider="copilot"),
                context=ContextConfig(mode="accumulate"),
                limits=LimitsConfig(max_iterations=10),
            ),
            agents=[
                AgentDef(
                    name="planner",
                    type="agent",
                    prompt="plan",
                    routes=[RouteDef(to="sub_wf")],
                ),
                WorkflowStepDef(
                    name="sub_wf",
                    workflow="analysis@team-a#v1.0.0",
                    routes=[RouteDef(to="$end")],
                ),
            ],
            output={"result": "{{ sub_wf.output.result }}"},
        )

        # Track fetch_workflow calls and the paths returned on each call
        fetch_call_paths: list[Path] = []

        def tracked_fetch(*args, **kwargs):
            fetch_call_paths.append(cached_sub)
            return cached_sub

        fake_entry = RegistryEntry(type=RegistryType.github, source="https://github.com/x/y")
        fake_resolved = ResolvedRef(
            kind="registry",
            workflow="analysis",
            registry_name="team-a",
            ref="v1.0.0",
            registry_entry=fake_entry,
        )

        # First run: planner succeeds, sub_wf inner agent fails
        run_count = {"do_work": 0}

        def failing_handler(agent, prompt, context):
            if agent.name == "planner":
                return {"plan": "do analysis"}
            if agent.name == "do_work":
                run_count["do_work"] += 1
                if run_count["do_work"] == 1:
                    raise ProviderError("transient failure")
                return {"result": "analysis-complete"}
            return {}

        provider = CopilotProvider(mock_handler=failing_handler)
        engine = WorkflowEngine(config, provider, workflow_path=parent_path)

        with (
            patch("conductor.registry.resolver.resolve_ref", return_value=fake_resolved),
            patch("conductor.registry.cache.fetch_workflow", side_effect=tracked_fetch),
            patch.object(CheckpointManager, "get_checkpoints_dir", return_value=tmp_path),
            pytest.raises(ProviderError, match="transient failure"),
        ):
            await engine.run({})

        # Sub-workflow was reached (fetch was called) but inner agent failed
        assert len(fetch_call_paths) == 1, "fetch_workflow should have been called once"
        first_path = fetch_call_paths[0]

        checkpoint_path = engine._last_checkpoint_path
        assert checkpoint_path is not None

        # Resume: re-create engine, restore state, run again
        cp = CheckpointManager.load_checkpoint(checkpoint_path)
        engine2 = WorkflowEngine(config, provider, workflow_path=parent_path)
        engine2.set_context(WorkflowContext.from_dict(cp.context))
        engine2.set_limits(
            LimitEnforcer.from_dict(
                cp.limits,
                timeout_seconds=config.workflow.limits.timeout_seconds,
                budget_usd=config.workflow.limits.budget_usd,
                budget_mode=config.workflow.limits.budget_mode,
            )
        )

        with (
            patch("conductor.registry.resolver.resolve_ref", return_value=fake_resolved),
            patch("conductor.registry.cache.fetch_workflow", side_effect=tracked_fetch),
            patch.object(CheckpointManager, "get_checkpoints_dir", return_value=tmp_path),
        ):
            result = await engine2.resume(cp.current_agent)

        # fetch_workflow was called again on resume — and returned the SAME
        # cached path. This is the deterministic-resume guarantee for cached
        # registry refs.
        assert len(fetch_call_paths) == 2, "fetch_workflow should be called again on resume"
        assert fetch_call_paths[1] == first_path, (
            "resume must resolve the registry ref to the same cached path as the original run"
        )
        assert result["result"] == "analysis-complete"

    @pytest.mark.asyncio
    async def test_adhoc_ref_resolved_and_executed(
        self, tmp_workflow_dir: Path, tmp_path: Path
    ) -> None:
        """Ad-hoc registry reference (owner/repo in registry slot) fetches and executes.

        Sub-workflow agent with `workflow: "analysis@myorg/workflows#v1.0.0"`
        where the registry slot contains a literal owner/repo path.
        Mocks only ``fetch_workflow_adhoc`` so the engine's real
        ``_resolve_subworkflow_path`` and ``resolve_ref`` run end-to-end,
        exercising the parsing of the adhoc format.
        """
        from unittest.mock import patch

        # Write a real cached sub-workflow to a temp location
        cached_sub = tmp_path / "sub.yaml"
        _write_yaml(
            cached_sub,
            """\
            workflow:
              name: sub-from-adhoc
              entry_point: inner
              runtime:
                provider: copilot
              limits:
                max_iterations: 10
            agents:
              - name: inner
                type: agent
                prompt: do it
                routes:
                  - to: "$end"
            output:
              result: "{{ inner.output.result }}"
            """,
        )

        parent_path = tmp_workflow_dir / "parent.yaml"
        parent_path.write_text("dummy", encoding="utf-8")

        config = WorkflowConfig(
            workflow=WorkflowDef(
                name="parent",
                entry_point="sub_wf",
                runtime=RuntimeConfig(provider="copilot"),
                context=ContextConfig(mode="accumulate"),
                limits=LimitsConfig(max_iterations=10),
            ),
            agents=[
                WorkflowStepDef(
                    name="sub_wf",
                    workflow="analysis@myorg/workflows#v1.0.0",
                    routes=[RouteDef(to="$end")],
                ),
            ],
            output={"result": "{{ sub_wf.output.result }}"},
        )

        def mock_handler(agent, prompt, context):
            return {"result": "adhoc-result"}

        from conductor.providers.copilot import CopilotProvider

        provider = CopilotProvider(mock_handler=mock_handler)

        # Patch fetch_workflow_adhoc so it returns the cached sub-workflow path.
        # Real resolve_ref parses the ref string and creates an adhoc kind.
        with patch(
            "conductor.registry.cache.fetch_workflow_adhoc", return_value=cached_sub
        ) as mock_adhoc_fetch:
            engine = WorkflowEngine(config, provider, workflow_path=parent_path)
            result = await engine.run({})

        assert result.get("result") == "adhoc-result"
        # Verify fetch_workflow_adhoc was called with the right args
        mock_adhoc_fetch.assert_called_once()
        call_kwargs = mock_adhoc_fetch.call_args[1]
        assert call_kwargs["owner"] == "myorg"
        assert call_kwargs["repo"] == "workflows"
        assert call_kwargs["workflow_name"] == "analysis"
        assert call_kwargs["ref"] == "v1.0.0"

    @pytest.mark.asyncio
    async def test_adhoc_fetch_failure_raises_execution_error(self, tmp_workflow_dir: Path) -> None:
        """Ad-hoc registry fetch failure is wrapped in ExecutionError."""
        from unittest.mock import patch

        from conductor.registry.errors import RegistryError

        parent_path = tmp_workflow_dir / "parent.yaml"
        parent_path.write_text("dummy", encoding="utf-8")

        config = WorkflowConfig(
            workflow=WorkflowDef(
                name="parent",
                entry_point="sub_wf",
                runtime=RuntimeConfig(provider="copilot"),
                context=ContextConfig(mode="accumulate"),
                limits=LimitsConfig(max_iterations=10),
            ),
            agents=[
                WorkflowStepDef(
                    name="sub_wf",
                    workflow="missing@acme/tools#latest",
                    routes=[RouteDef(to="$end")],
                ),
            ],
        )

        mock_provider = MagicMock()
        engine = WorkflowEngine(config, mock_provider, workflow_path=parent_path)

        with (
            patch(
                "conductor.registry.cache.fetch_workflow_adhoc",
                side_effect=RegistryError("workflow not found in repository"),
            ),
            pytest.raises(ExecutionError, match="Failed to fetch sub-workflow"),
        ):
            await engine.run({})


class TestCrossWorkflowRegistryRef:
    """Cross-workflow relative refs between workflows in the same registry.

    These exercise the auto-fetch hook in ``_resolve_subworkflow_path`` that
    handles refs like ``../document-review/workflow.yaml`` from a parent
    workflow that lives inside a registry SHA cache directory.
    """

    @pytest.mark.asyncio
    async def test_relative_ref_to_sibling_workflow_in_registry_cache(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Reproduces the bug: parent at sdd-plan/plan.yaml refs ../document-review/workflow.yaml.

        With the fixed cache layout, both workflows share a per-SHA root and
        the relative path resolves correctly. The sub-workflow file is
        auto-fetched on demand by ``auto_fetch_relative_workflow`` because
        only the parent was previously cached.
        """
        import json
        from unittest.mock import patch

        from conductor.registry.cache import (
            CACHE_LAYOUT_VERSION,
            _readiness_marker_payload,
            _sentinel_path,
        )

        # Point CONDUCTOR_HOME at a temp dir so the cache lives there.
        home = tmp_path / "conductor_home"
        home.mkdir()
        monkeypatch.setenv("CONDUCTOR_HOME", str(home))

        sha = "a" * 40
        sha_dir = sha[:12]
        cache_base = home / "cache" / "registries"
        official_sha_root = cache_base / "official" / sha_dir

        # Pre-cache the parent workflow (sdd-plan/plan.yaml) only.
        parent_dir = official_sha_root / "sdd-plan"
        parent_dir.mkdir(parents=True)
        parent_path = parent_dir / "plan.yaml"
        _write_yaml(
            parent_path,
            """\
            workflow:
              name: sdd-plan
              entry_point: sub
              runtime:
                provider: copilot
              limits:
                max_iterations: 10
            agents:
              - name: sub
                type: workflow
                workflow: ../document-review/workflow.yaml
                routes:
                  - to: "$end"
            output:
              result: "{{ sub.output.verdict }}"
            """,
        )

        # Pre-write source.json + cached index + sentinel for sdd-plan.
        meta_dir = cache_base / "official" / "_meta" / sha_dir
        meta_dir.mkdir(parents=True)
        (meta_dir / "source.json").write_text(
            json.dumps(
                {
                    "cache_layout_version": CACHE_LAYOUT_VERSION,
                    "registry_type": "github",
                    "source": "myorg/workflows",
                    "full_sha": sha,
                },
                sort_keys=True,
                indent=2,
            )
        )
        (meta_dir / "index.yaml").write_text(
            "workflows:\n"
            "  sdd-plan:\n    description: ''\n    path: sdd-plan/plan.yaml\n"
            "  document-review:\n    description: ''\n    path: document-review/workflow.yaml\n"
        )
        sdd_plan_sentinel = _sentinel_path("official", sha, "sdd-plan")
        sdd_plan_sentinel.parent.mkdir(parents=True, exist_ok=True)
        sdd_plan_sentinel.write_text(_readiness_marker_payload({}))

        # Document-review YAML that the engine will auto-fetch.
        sub_yaml = textwrap.dedent(
            """\
            workflow:
              name: document-review
              entry_point: reviewer
              runtime:
                provider: copilot
              limits:
                max_iterations: 10
            agents:
              - name: reviewer
                type: agent
                prompt: review the doc
                routes:
                  - to: "$end"
            output:
              verdict: "{{ reviewer.output.verdict }}"
            """
        )

        from conductor.registry.index import RegistryIndex, WorkflowInfo

        index_obj = RegistryIndex(
            workflows={
                "sdd-plan": WorkflowInfo(description="", path="sdd-plan/plan.yaml"),
                "document-review": WorkflowInfo(
                    description="", path="document-review/workflow.yaml"
                ),
            }
        )

        def fake_fetch_github(entry, workflow_path, sha_arg, dest_dir):
            target = dest_dir / workflow_path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(sub_yaml)
            # Auto-fetch acquires the sub-workflow's whole containing
            # directory (issue #530), not just the workflow file — add a
            # nested asset here so this test also proves that a nested
            # file surviving _fetch_github's staging is promoted into the
            # shared SHA mirror unchanged, without altering the engine's
            # own resolution semantics (which only ever reads the .yaml).
            nested = dest_dir / "document-review" / "prompts" / "review.md"
            nested.parent.mkdir(parents=True, exist_ok=True)
            nested.write_text("Review the document thoroughly.\n")

        def mock_handler(agent, prompt, context):
            return {"verdict": "approved"}

        provider = CopilotProvider(mock_handler=mock_handler)

        # Load the parent workflow from the cached path and run it.
        from conductor.config.loader import load_config

        config = load_config(parent_path)

        with (
            patch("conductor.registry.cache.materialize_to_sha", return_value=sha),
            patch("conductor.registry.cache.resolve_ref", return_value=sha),
            patch("conductor.registry.cache.load_index", return_value=index_obj),
            patch("conductor.registry.cache._fetch_github", side_effect=fake_fetch_github),
        ):
            engine = WorkflowEngine(config, provider, workflow_path=parent_path)
            result = await engine.run({})

        assert result.get("result") == "approved"

        # Verify the sibling was actually auto-fetched into the shared SHA root.
        sibling = official_sha_root / "document-review" / "workflow.yaml"
        assert sibling.exists()
        # Its nested asset was promoted alongside it, at its original
        # repo-relative path.
        nested_asset = official_sha_root / "document-review" / "prompts" / "review.md"
        assert nested_asset.is_file()
        assert nested_asset.read_text() == "Review the document thoroughly.\n"
        # And its sentinel was written.
        assert _sentinel_path("official", sha, "document-review").exists()

    @staticmethod
    def _seed_registry_cache(
        home: Path, *, child_ref: str, child_rel: str, index_yaml: str
    ) -> tuple[Path, Path, str]:
        """Cache a ready ``sdd-plan`` parent plus an already-present child YAML."""
        import json

        from conductor.registry.cache import (
            CACHE_LAYOUT_VERSION,
            _readiness_marker_payload,
            _sentinel_path,
        )

        sha = "a" * 40
        cache_base = home / "cache" / "registries"
        sha_root = cache_base / "official" / sha[:12]
        parent_path = sha_root / "sdd-plan" / "plan.yaml"
        parent_path.parent.mkdir(parents=True)
        _write_yaml(
            parent_path,
            f"""\
            workflow:
              name: sdd-plan
              entry_point: sub
              runtime:
                provider: copilot
              limits:
                max_iterations: 10
            agents:
              - name: sub
                type: workflow
                workflow: {child_ref}
                routes:
                  - to: "$end"
            output:
              result: "{{{{ sub.output.verdict }}}}"
            """,
        )
        child_path = sha_root / child_rel
        child_path.parent.mkdir(parents=True, exist_ok=True)
        _write_yaml(
            child_path,
            """\
            workflow:
              name: document-review
              entry_point: reviewer
              runtime:
                provider: copilot
              limits:
                max_iterations: 10
            agents:
              - name: reviewer
                type: agent
                prompt: review the doc
                routes:
                  - to: "$end"
            output:
              verdict: "{{ reviewer.output.verdict }}"
            """,
        )
        meta_dir = cache_base / "official" / "_meta" / sha[:12]
        meta_dir.mkdir(parents=True)
        (meta_dir / "source.json").write_text(
            json.dumps(
                {
                    "cache_layout_version": CACHE_LAYOUT_VERSION,
                    "registry_type": "github",
                    "source": "myorg/workflows",
                    "full_sha": sha,
                }
            )
        )
        (meta_dir / "index.yaml").write_text(index_yaml)
        sentinel = _sentinel_path("official", sha, "sdd-plan")
        sentinel.parent.mkdir(parents=True, exist_ok=True)
        sentinel.write_text(_readiness_marker_payload({}))
        return parent_path, sha_root, sha

    @pytest.mark.asyncio
    async def test_existing_child_with_missing_requirement_is_repaired_first(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from unittest.mock import patch

        from conductor.config.loader import load_config
        from conductor.registry.cache import _sentinel_path, get_cached_workflow_path
        from conductor.registry.index import RegistryIndex, WorkflowInfo

        home = tmp_path / "conductor_home"
        home.mkdir()
        monkeypatch.setenv("CONDUCTOR_HOME", str(home))
        index_yaml = (
            "workflows:\n"
            "  sdd-plan:\n    description: ''\n    path: sdd-plan/plan.yaml\n"
            "  document-review:\n    description: ''\n    path: document-review/workflow.yaml\n"
            "    requires: [shared]\n"
            "  shared:\n    description: ''\n    path: shared/workflow.yaml\n"
        )
        parent_path, sha_root, sha = self._seed_registry_cache(
            home,
            child_ref="../document-review/workflow.yaml",
            child_rel="document-review/workflow.yaml",
            index_yaml=index_yaml,
        )
        index_obj = RegistryIndex(
            workflows={
                "sdd-plan": WorkflowInfo(path="sdd-plan/plan.yaml"),
                "document-review": WorkflowInfo(
                    path="document-review/workflow.yaml", requires=["shared"]
                ),
                "shared": WorkflowInfo(path="shared/workflow.yaml"),
            }
        )
        child_bytes = (sha_root / "document-review" / "workflow.yaml").read_bytes()
        fetched: list[str] = []

        def fake_fetch_github(entry, workflow_path, sha_arg, dest_dir):
            assert sha_arg == sha
            fetched.append(workflow_path)
            if workflow_path.startswith("shared/"):
                (dest_dir / "shared" / "lib").mkdir(parents=True)
                (dest_dir / "shared" / "workflow.yaml").write_text("workflow: {name: shared}\n")
                (dest_dir / "shared" / "lib" / "helper.py").write_text("X = 1\n")
            else:
                target = dest_dir / workflow_path
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(child_bytes)

        helper = sha_root / "shared" / "lib" / "helper.py"
        seen: list[bool] = []

        def mock_handler(agent, prompt, context):
            seen.append(helper.is_file())
            return {"verdict": "approved"}

        config = load_config(parent_path)
        with (
            patch("conductor.registry.cache.materialize_to_sha", return_value=sha),
            patch("conductor.registry.cache.resolve_ref", return_value=sha),
            patch("conductor.registry.cache.load_index", return_value=index_obj),
            patch("conductor.registry.cache._fetch_github", side_effect=fake_fetch_github),
        ):
            engine = WorkflowEngine(
                config, CopilotProvider(mock_handler=mock_handler), workflow_path=parent_path
            )
            result = await engine.run({})

        assert result.get("result") == "approved"
        assert seen == [True]
        assert sorted(fetched) == ["document-review/workflow.yaml", "shared/workflow.yaml"]
        assert _sentinel_path("official", sha, "document-review").exists()
        assert get_cached_workflow_path("official", "document-review", sha) is not None

    @pytest.mark.asyncio
    async def test_existing_child_requirement_download_failure_stops_parent(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from unittest.mock import patch

        from conductor.config.loader import load_config
        from conductor.registry.errors import RegistryError
        from conductor.registry.index import RegistryIndex, WorkflowInfo

        home = tmp_path / "conductor_home"
        home.mkdir()
        monkeypatch.setenv("CONDUCTOR_HOME", str(home))
        child_ref = "../document-review/workflow.yaml"
        parent_path, sha_root, sha = self._seed_registry_cache(
            home,
            child_ref=child_ref,
            child_rel="document-review/workflow.yaml",
            index_yaml=(
                "workflows:\n"
                "  sdd-plan:\n    description: ''\n    path: sdd-plan/plan.yaml\n"
                "  document-review:\n    description: ''\n    path: document-review/workflow.yaml\n"
                "    requires: [shared]\n"
                "  shared:\n    description: ''\n    path: shared/workflow.yaml\n"
            ),
        )
        index_obj = RegistryIndex(
            workflows={
                "sdd-plan": WorkflowInfo(path="sdd-plan/plan.yaml"),
                "document-review": WorkflowInfo(
                    path="document-review/workflow.yaml", requires=["shared"]
                ),
                "shared": WorkflowInfo(path="shared/workflow.yaml"),
            }
        )
        child_bytes = (sha_root / "document-review" / "workflow.yaml").read_bytes()
        asset_path = "shared/lib/helper.py"
        download_failure = RegistryError("connection reset while downloading required asset")

        def list_files(owner, repo, directory, ref):
            assert (owner, repo, ref) == ("myorg", "workflows", sha)
            return {
                "document-review": ["document-review/workflow.yaml"],
                "shared": ["shared/workflow.yaml", asset_path],
            }[directory]

        def fetch_file(owner, repo, path, ref):
            assert (owner, repo, ref) == ("myorg", "workflows", sha)
            if path == asset_path:
                raise download_failure
            return {
                "document-review/workflow.yaml": child_bytes,
                "shared/workflow.yaml": b"workflow: {name: shared}\n",
            }[path]

        provider = CopilotProvider(mock_handler=lambda *_a: {"verdict": "unexpected"})
        engine = WorkflowEngine(load_config(parent_path), provider, workflow_path=parent_path)
        with (
            patch("conductor.registry.cache.materialize_to_sha", return_value=sha),
            patch("conductor.registry.cache.resolve_ref", return_value=sha),
            patch("conductor.registry.cache.load_index", return_value=index_obj),
            patch("conductor.registry.cache.list_files_recursive", side_effect=list_files),
            patch("conductor.registry.cache.fetch_file", side_effect=fetch_file) as download,
            patch.object(provider, "execute") as execute,
            pytest.raises(ExecutionError) as exc_info,
        ):
            await engine.run({})

        message = str(exc_info.value)
        assert f"sub-workflow '{child_ref}'" in message
        assert "referenced by agent 'sub'" in message
        assert asset_path in message
        assert str(download_failure) in message
        download.assert_any_call("myorg", "workflows", asset_path, ref=sha)
        execute.assert_not_called()

    @pytest.mark.asyncio
    async def test_existing_unindexed_nested_child_runs_unchanged(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from unittest.mock import patch

        from conductor.config.loader import load_config

        home = tmp_path / "conductor_home"
        home.mkdir()
        monkeypatch.setenv("CONDUCTOR_HOME", str(home))
        parent_path, _sha_root, _sha = self._seed_registry_cache(
            home,
            child_ref="nested/child.yaml",
            child_rel="sdd-plan/nested/child.yaml",
            index_yaml=(
                "workflows:\n  sdd-plan:\n    description: ''\n    path: sdd-plan/plan.yaml\n"
            ),
        )

        def no_network(*_args, **_kwargs):
            raise AssertionError("an unindexed nested child must not trigger a fetch")

        config = load_config(parent_path)
        with (
            patch("conductor.registry.cache.load_index", side_effect=no_network),
            patch("conductor.registry.cache._fetch_github", side_effect=no_network),
            patch("conductor.registry.cache.materialize_to_sha", side_effect=no_network),
        ):
            provider = CopilotProvider(mock_handler=lambda *_a: {"verdict": "nested"})
            engine = WorkflowEngine(config, provider, workflow_path=parent_path)
            result = await engine.run({})

        assert result.get("result") == "nested"


class TestSubWorkflowTerminate:
    """Sub-workflow terminate semantics (issue #219).

    A ``type: terminate`` step inside a child sub-workflow MUST stay scoped to
    that child. From the parent's perspective:

    - ``status: success`` → child returns its rendered output cleanly; the
      parent continues with its next routes as if a normal `$end` had been
      reached inside the child.
    - ``status: failed`` → child raises ``WorkflowTerminated``; the parent's
      ``_run_child_engine`` converts that to a normal ``ExecutionError`` so
      the parent treats it like any other sub-workflow failure (parent
      ``subworkflow_failed`` event fires; parent's outer ``workflow_failed``
      does NOT carry ``is_explicit: true``).

    Without this conversion, a child terminate would bubble all the way out
    and the parent's `workflow_failed` would falsely attribute the explicit
    termination to the parent (whose author never opted in).
    """

    @pytest.mark.asyncio
    async def test_child_success_terminate_returns_output(self, tmp_workflow_dir: Path) -> None:
        """A child `terminate status: success` returns its output_template to the parent."""
        _write_yaml(
            tmp_workflow_dir / "sub.yaml",
            """\
            workflow:
              name: sub
              entry_point: bye
              runtime:
                provider: copilot
              limits:
                max_iterations: 5
            agents:
              - name: bye
                type: terminate
                status: success
                reason: "Document is already current."
                output_template:
                  result: "no-op"
                  reason: "{{ bye.output.reason }}"
            """,
        )
        parent_path = tmp_workflow_dir / "parent.yaml"
        parent_path.write_text("dummy", encoding="utf-8")

        config = WorkflowConfig(
            workflow=WorkflowDef(
                name="parent",
                entry_point="research",
                runtime=RuntimeConfig(provider="copilot"),
                context=ContextConfig(mode="accumulate"),
                limits=LimitsConfig(max_iterations=10),
            ),
            agents=[
                WorkflowStepDef(
                    name="research",
                    workflow="sub.yaml",
                    routes=[RouteDef(to="$end")],
                ),
            ],
            output={
                "child_result": "{{ research.output.result }}",
                "child_reason": "{{ research.output.reason }}",
            },
        )

        engine = WorkflowEngine(config, CopilotProvider(), workflow_path=parent_path)
        result = await engine.run({})
        assert result == {
            "child_result": "no-op",
            "child_reason": "Document is already current.",
        }

    @pytest.mark.asyncio
    async def test_child_failed_terminate_surfaces_as_execution_error(
        self, tmp_workflow_dir: Path
    ) -> None:
        """Failed-terminate in a child must propagate as ExecutionError to the parent.

        The parent's outer handler treats it like any other sub-workflow
        failure (parent's workflow_failed has NO ``is_explicit: true``). This
        protects parent authors from accidentally inheriting child-only
        termination semantics.
        """
        _write_yaml(
            tmp_workflow_dir / "sub.yaml",
            """\
            workflow:
              name: sub
              entry_point: abort
              runtime:
                provider: copilot
              limits:
                max_iterations: 5
            agents:
              - name: abort
                type: terminate
                status: failed
                reason: "Child refused to run."
            """,
        )
        parent_path = tmp_workflow_dir / "parent.yaml"
        parent_path.write_text("dummy", encoding="utf-8")

        config = WorkflowConfig(
            workflow=WorkflowDef(
                name="parent",
                entry_point="research",
                runtime=RuntimeConfig(provider="copilot"),
                context=ContextConfig(mode="accumulate"),
                limits=LimitsConfig(max_iterations=10),
            ),
            agents=[
                WorkflowStepDef(
                    name="research",
                    workflow="sub.yaml",
                    routes=[RouteDef(to="$end")],
                ),
            ],
            output={},
        )

        events: list[WorkflowEvent] = []
        emitter = WorkflowEventEmitter()
        emitter.subscribe(events.append)

        engine = WorkflowEngine(
            config, CopilotProvider(), workflow_path=parent_path, event_emitter=emitter
        )

        with pytest.raises(ExecutionError) as excinfo:
            await engine.run({})

        # The parent sees a sub-workflow failure, not its own explicit termination.
        assert "Child refused to run." in str(excinfo.value)
        assert "research" in str(excinfo.value)

        # The downgrade must produce a plain ExecutionError, NOT pass through
        # a WorkflowTerminated subtype. Without this assertion the existing
        # `pytest.raises(ExecutionError)` would pass even if the boundary
        # conversion silently leaked a child's WorkflowTerminated (which IS
        # an ExecutionError subclass) to the parent.
        from conductor.exceptions import WorkflowTerminated

        assert not isinstance(excinfo.value, WorkflowTerminated), (
            "boundary downgrade must convert WorkflowTerminated to plain ExecutionError"
        )

        # The child's rendered output must be preserved as an attribute on
        # the downgraded error so debugging surfaces can
        # inspect what the child intended to emit (see issue #219 PR review:
        # "child sub-workflow's `output` dict is silently discarded").
        assert hasattr(excinfo.value, "terminated_output"), (
            "downgraded ExecutionError must carry `terminated_output` attribute"
        )
        assert excinfo.value.terminated_output == {}
        assert excinfo.value.terminated_reason == "Child refused to run."
        assert excinfo.value.terminated_by == "abort"

        # subworkflow_failed must fire so the dashboard shows the child as failed.
        assert any(e.type == "subworkflow_failed" for e in events), (
            f"expected subworkflow_failed; got {[e.type for e in events]}"
        )

        # The parent's OWN `workflow_failed` must NOT inherit is_explicit.
        # Child engines share the parent's emitter and emit their own
        # `workflow_failed` with `subworkflow_path` set; we filter those out
        # to look only at parent-level events (no subworkflow_path).
        outer = [
            e for e in events if e.type == "workflow_failed" and not e.data.get("subworkflow_path")
        ]
        assert outer, "expected parent's workflow_failed event"
        assert all(not e.data.get("is_explicit") for e in outer), (
            f"parent must not inherit is_explicit from child terminate; got: "
            f"{[e.data for e in outer]}"
        )
        # Parent's error_type should be SubworkflowTerminatedError — child's
        # termination is downgraded at the boundary so the parent treats it
        # normally. SubworkflowTerminatedError IS-A ExecutionError so the
        # outer ConductorError handler picks it up via the same code path as
        # any other sub-workflow failure, but the distinct class name makes
        # the cause visible to event consumers.
        assert all(e.data.get("error_type") == "SubworkflowTerminatedError" for e in outer), (
            f"parent error_type should be SubworkflowTerminatedError; got: "
            f"{[e.data.get('error_type') for e in outer]}"
        )

    @pytest.mark.asyncio
    async def test_child_failed_terminate_preserves_output_dict(
        self, tmp_workflow_dir: Path
    ) -> None:
        """The child's rendered `output_template` is preserved across the boundary.

        The boundary downgrade in `_run_child_engine` attaches the child's
        rendered output to the converted ExecutionError as
        `terminated_output`. Without this, parent debugging surfaces lose
        every structured field the child author put in `output_template:`
        — defeating the point of having `output_template` on a failed
        terminate at all.
        """
        from conductor.exceptions import WorkflowTerminated

        _write_yaml(
            tmp_workflow_dir / "sub.yaml",
            """\
            workflow:
              name: sub
              entry_point: abort
              runtime:
                provider: copilot
              limits:
                max_iterations: 5
            agents:
              - name: abort
                type: terminate
                status: failed
                reason: "structured failure"
                output_template:
                  error_code: "E_UPSTREAM"
                  retry_after: "60"
            """,
        )
        parent_path = tmp_workflow_dir / "parent.yaml"
        parent_path.write_text("dummy", encoding="utf-8")

        config = WorkflowConfig(
            workflow=WorkflowDef(
                name="parent",
                entry_point="research",
                runtime=RuntimeConfig(provider="copilot"),
                context=ContextConfig(mode="accumulate"),
                limits=LimitsConfig(max_iterations=10),
            ),
            agents=[
                WorkflowStepDef(
                    name="research",
                    workflow="sub.yaml",
                    routes=[RouteDef(to="$end")],
                ),
            ],
            output={},
        )
        engine = WorkflowEngine(config, CopilotProvider(), workflow_path=parent_path)

        with pytest.raises(ExecutionError) as excinfo:
            await engine.run({})

        # Verify each structured field the child author set survives.
        assert excinfo.value.terminated_output == {
            "error_code": "E_UPSTREAM",
            # `_maybe_parse_json` coerces "60" to int 60 — same shape as the
            # child engine would have returned to the parent on success.
            "retry_after": 60,
        }
        assert excinfo.value.terminated_reason == "structured failure"
        # The original WorkflowTerminated is preserved on __cause__ for any
        # consumer that wants the full chain.
        assert isinstance(excinfo.value.__cause__, WorkflowTerminated)
        assert excinfo.value.__cause__.output == {
            "error_code": "E_UPSTREAM",
            "retry_after": 60,
        }

    @pytest.mark.asyncio
    @pytest.mark.parametrize("mode", ["fail_fast", "collect_errors"])
    async def test_failed_terminate_in_for_each_workflow_iteration(
        self, tmp_workflow_dir: Path, mode: str
    ) -> None:
        """The for_each-of-workflow path (`_execute_subworkflow_with_inputs`) downgrades too.

        The original PR routed both sub-workflow execution helpers through
        `_run_child_engine`, but the original test suite only exercised the
        sequential `_execute_subworkflow` path. This test drives the
        per-iteration `_execute_subworkflow_with_inputs` path with a
        failed-terminate child to verify the boundary downgrade applies
        there too.
        """
        from conductor.exceptions import WorkflowTerminated

        _write_yaml(
            tmp_workflow_dir / "sub.yaml",
            """\
            workflow:
              name: sub
              entry_point: bail
              input:
                item:
                  type: string
                  required: true
              runtime:
                provider: copilot
              limits:
                max_iterations: 5
            agents:
              - name: bail
                type: terminate
                status: failed
                reason: "iteration {{ workflow.input.item }} failed"
                output_template:
                  failed_item: "{{ workflow.input.item }}"
            """,
        )
        parent_path = tmp_workflow_dir / "parent.yaml"
        parent_path.write_text("dummy", encoding="utf-8")

        # for_each over a list of inputs, each iteration runs the sub-workflow.
        from conductor.config.schema import ForEachDef

        config = WorkflowConfig(
            workflow=WorkflowDef(
                name="parent",
                entry_point="finder",
                input={"items": InputDef(type="array", default=["x", "y"])},
                runtime=RuntimeConfig(provider="copilot"),
                context=ContextConfig(mode="accumulate"),
                limits=LimitsConfig(max_iterations=20),
            ),
            agents=[
                AgentDef(
                    name="finder",
                    model="gpt-4",
                    prompt="x",
                    output={"items": OutputField(type="array")},
                    routes=[RouteDef(to="loop")],
                ),
            ],
            for_each=[
                ForEachDef.model_validate(
                    {
                        "name": "loop",
                        "type": "for_each",
                        "source": "finder.output.items",
                        "as": "item",
                        "agent": WorkflowStepDef(
                            name="child",
                            workflow="sub.yaml",
                            input_mapping={"item": "{{ item }}"},
                        ),
                        "failure_mode": mode,
                        "routes": [RouteDef(to="$end")],
                    }
                ),
            ],
            output={},
        )

        provider = CopilotProvider(mock_handler=lambda *_a, **_kw: {"items": ["x", "y"]})
        engine = WorkflowEngine(config, provider, workflow_path=parent_path)

        if mode == "collect_errors":
            await engine.run({})
            errors = engine.context.agent_outputs["loop"]["errors"]
            assert set(errors) == {"0", "1"}
            for index, item in enumerate(("x", "y")):
                assert errors[str(index)]["exception_type"] == "SubworkflowTerminatedError"
                assert f"iteration {item} failed" in errors[str(index)]["message"]
            return

        # The first iteration's failed-terminate must downgrade to
        # ExecutionError (NOT propagate as WorkflowTerminated through the
        # for_each gather). The downgraded error must carry the child's
        # rendered output_template.
        with pytest.raises(ExecutionError) as excinfo:
            await engine.run({})

        assert not isinstance(excinfo.value, WorkflowTerminated), (
            "for_each-of-workflow boundary must downgrade child WorkflowTerminated"
        )
        # `terminated_output` may or may not be present depending on whether
        # for_each wraps the ExecutionError further; assert at minimum that
        # the reason text from the failed iteration is in the error chain.
        message = str(excinfo.value)
        assert "iteration x failed" in message or "iteration y failed" in message, (
            f"expected child reason in error chain; got: {message}"
        )


class TestSubWorkflowWorkingDir:
    @pytest.mark.asyncio
    async def test_subworkflow_no_working_dir_inheritance(
        self, tmp_workflow_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Requirement: the child's own runtime cwd is relative to the common run base.
        monkeypatch.chdir(tmp_workflow_dir)
        child_dir = tmp_workflow_dir / "child_subdir"
        child_dir.mkdir()

        target_dir = tmp_workflow_dir / "x"
        target_dir.mkdir()

        _write_yaml(
            child_dir / "child.yaml",
            """\
            workflow:
              name: child-workflow
              entry_point: child_agent
              runtime:
                provider: copilot
                working_dir: "./x"
              limits:
                max_iterations: 5
            agents:
              - name: child_agent
                prompt: "Child prompt"
                routes:
                  - to: "$end"
            output:
              result: "{{ child_agent.output.result }}"
            """,
        )

        parent_path = tmp_workflow_dir / "parent.yaml"
        parent_path.write_text("dummy", encoding="utf-8")

        config = WorkflowConfig(
            workflow=WorkflowDef(
                name="parent-workflow",
                entry_point="sub_wf",
                runtime=RuntimeConfig(
                    provider="copilot",
                    working_dir="/some/parent/dir",
                ),
                context=ContextConfig(mode="accumulate"),
                limits=LimitsConfig(max_iterations=10),
            ),
            agents=[
                WorkflowStepDef(
                    name="sub_wf",
                    workflow="child_subdir/child.yaml",
                    routes=[RouteDef(to="$end")],
                ),
            ],
            output={
                "result": "{{ sub_wf.output.result }}",
            },
        )

        resolved_cwds = []

        def mock_handler(agent, prompt, context):
            resolved_cwds.append(agent.working_dir)
            return {"result": "ok"}

        provider = CopilotProvider(mock_handler=mock_handler)
        engine = WorkflowEngine(config, provider, workflow_path=parent_path)

        result = await engine.run({})

        assert result["result"] == "ok"
        assert len(resolved_cwds) == 1
        assert resolved_cwds[0] == str(target_dir.resolve())

    @pytest.mark.parametrize("child_cwd", [None, "./", "./out"], ids=["unset", "dot", "runtime"])
    @pytest.mark.parametrize("fan_out", [False, True], ids=["direct", "for_each"])
    async def test_local_child_script_and_stdio_read_run_artifacts(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, child_cwd: str | None, fan_out: bool
    ) -> None:
        # Requirement: real child processes read the shared launch tree, not the child YAML tree.
        from conductor.config.loader import load_config
        from tests.test_engine.test_local_workspace_consumers import MCP_READER

        launch = tmp_path / "launch"
        launch.mkdir()
        child_dir = tmp_path / "child"
        child_dir.mkdir()
        (child_dir / "file").write_text("child-yaml-marker", encoding="utf-8")
        runtime = {
            "working_dir": child_cwd,
            "mcp_servers": {
                "reader": {"command": sys.executable, "args": ["-c", MCP_READER]},
            },
        }
        read_script = {
            "type": "script",
            "command": sys.executable,
            "args": ["-c", "from pathlib import Path; print(Path('file').read_text(), end='')"],
        }
        child = WorkflowConfig.model_validate(
            {
                "workflow": {"name": "child", "entry_point": "read_script", "runtime": runtime},
                "agents": [
                    {
                        **read_script,
                        "name": "read_script",
                        "routes": [{"to": "read_base"}],
                    },
                    {
                        **read_script,
                        "name": "read_base",
                        "working_dir": "./",
                        "routes": [{"to": "read_mcp"}],
                    },
                    {
                        "name": "read_mcp",
                        "type": "mcp",
                        "server": "reader",
                        "tool": "read_file",
                        "routes": [{"to": "$end"}],
                    },
                ],
                "output": {
                    "script": "{{ read_script.output.stdout }}",
                    "mcp": "{{ read_mcp.output.content[0].text }}",
                    "base": "{{ read_base.output.stdout }}",
                },
            }
        )
        (child_dir / "child.yaml").write_text(
            child.model_dump_json(by_alias=True), encoding="utf-8"
        )
        child_step = {"name": "child", "type": "workflow", "workflow": "child/child.yaml"}
        parent_dir = launch / "parent-only"
        parent_dir.mkdir()
        parent = WorkflowConfig.model_validate(
            {
                "workflow": {
                    "name": "parent",
                    "entry_point": "write",
                    "runtime": {"working_dir": "./parent-only" if child_cwd is not None else None},
                },
                "agents": [
                    {
                        "name": "write",
                        "type": "script",
                        "command": sys.executable,
                        "args": [
                            "-c",
                            "from pathlib import Path; "
                            "Path('file').write_text('launch-marker'); "
                            "Path('out').mkdir(); "
                            "Path('out/file').write_text('runtime-marker')",
                        ],
                        "working_dir": "./" if child_cwd is not None else None,
                        "routes": [{"to": "batch" if fan_out else "child"}],
                    },
                    *([] if fan_out else [{**child_step, "routes": [{"to": "$end"}]}]),
                ],
                "for_each": (
                    [
                        {
                            "name": "batch",
                            "type": "for_each",
                            "source": "workflow.input.items",
                            "as": "item",
                            "agent": child_step,
                            "routes": [{"to": "$end"}],
                        }
                    ]
                    if fan_out
                    else []
                ),
                "output": {
                    key: (
                        f"{{{{ batch.outputs[0].{key} }}}}"
                        if fan_out
                        else f"{{{{ child.output.{key} }}}}"
                    )
                    for key in ("script", "mcp", "base")
                },
            }
        )
        parent_path = tmp_path / "parent.yaml"
        parent_path.write_text(parent.model_dump_json(by_alias=True), encoding="utf-8")
        monkeypatch.chdir(launch)

        engine = WorkflowEngine(load_config(parent_path), workflow_path=parent_path)
        result = await engine.run({"items": ["one"]})

        marker = "runtime-marker" if child_cwd == "./out" else "launch-marker"
        control = (child_dir / "file").read_text(encoding="utf-8")
        assert result == {"script": marker, "mcp": marker, "base": "launch-marker"}
        assert control == "child-yaml-marker"
        print(f"{result=} {control=}")


class TestStaticSubworkflowTopology:
    """`build_workflow_started_data` eagerly resolves sub-workflow topology (dashboard preview)."""

    @pytest.mark.asyncio
    async def test_subworkflow_agent_includes_static_topology(self, tmp_workflow_dir: Path) -> None:
        """A `type: workflow` agent's entry carries the child's topology before it runs."""
        _write_yaml(
            tmp_workflow_dir / "sub.yaml",
            """\
            workflow:
              name: child-workflow
              entry_point: step_one
              runtime:
                provider: copilot
              limits:
                max_iterations: 5
            agents:
              - name: step_one
                prompt: "hi"
                routes:
                  - to: "$end"
            output:
              result: "{{ step_one.output.result }}"
            """,
        )

        parent_path = tmp_workflow_dir / "parent.yaml"
        config = WorkflowConfig(
            workflow=WorkflowDef(
                name="parent-workflow",
                entry_point="sub_wf",
                runtime=RuntimeConfig(provider="copilot"),
                limits=LimitsConfig(max_iterations=10),
            ),
            agents=[
                WorkflowStepDef(
                    name="sub_wf",
                    workflow="sub.yaml",
                    routes=[RouteDef(to="$end")],
                ),
            ],
            output={"result": "{{ sub_wf.output.result }}"},
        )
        engine = WorkflowEngine(config, provider=None, workflow_path=parent_path)

        data = await engine.build_workflow_started_data()

        by_name = {a["name"]: a for a in data["agents"]}
        sub = by_name["sub_wf"]["subworkflow"]
        assert sub is not None
        assert sub["name"] == "child-workflow"
        assert sub["entry_point"] == "step_one"
        assert [a["name"] for a in sub["agents"]] == ["step_one"]

    @pytest.mark.asyncio
    async def test_nested_subworkflow_topology_recurses(self, tmp_workflow_dir: Path) -> None:
        """A sub-workflow that itself has a `type: workflow` step resolves recursively."""
        _write_yaml(
            tmp_workflow_dir / "grandchild.yaml",
            """\
            workflow:
              name: grandchild-workflow
              entry_point: leaf
              runtime:
                provider: copilot
              limits:
                max_iterations: 5
            agents:
              - name: leaf
                prompt: "hi"
                routes:
                  - to: "$end"
            output:
              result: "{{ leaf.output.result }}"
            """,
        )
        _write_yaml(
            tmp_workflow_dir / "child.yaml",
            """\
            workflow:
              name: child-workflow
              entry_point: mid
              runtime:
                provider: copilot
              limits:
                max_iterations: 5
            agents:
              - name: mid
                type: workflow
                workflow: grandchild.yaml
                routes:
                  - to: "$end"
            output:
              result: "{{ mid.output.result }}"
            """,
        )

        parent_path = tmp_workflow_dir / "parent.yaml"
        config = WorkflowConfig(
            workflow=WorkflowDef(
                name="parent-workflow",
                entry_point="sub_wf",
                runtime=RuntimeConfig(provider="copilot"),
                limits=LimitsConfig(max_iterations=10),
            ),
            agents=[
                WorkflowStepDef(
                    name="sub_wf",
                    workflow="child.yaml",
                    routes=[RouteDef(to="$end")],
                ),
            ],
            output={"result": "{{ sub_wf.output.result }}"},
        )
        engine = WorkflowEngine(config, provider=None, workflow_path=parent_path)

        data = await engine.build_workflow_started_data()

        sub = next(a for a in data["agents"] if a["name"] == "sub_wf")["subworkflow"]
        assert sub["name"] == "child-workflow"
        nested = next(a for a in sub["agents"] if a["name"] == "mid")["subworkflow"]
        assert nested is not None
        assert nested["name"] == "grandchild-workflow"
        assert [a["name"] for a in nested["agents"]] == ["leaf"]

    @pytest.mark.asyncio
    async def test_missing_subworkflow_file_resolves_to_none(self, tmp_workflow_dir: Path) -> None:
        """A bad `workflow:` reference degrades gracefully to `subworkflow: None`."""
        parent_path = tmp_workflow_dir / "parent.yaml"
        config = WorkflowConfig(
            workflow=WorkflowDef(
                name="parent-workflow",
                entry_point="sub_wf",
                runtime=RuntimeConfig(provider="copilot"),
                limits=LimitsConfig(max_iterations=10),
            ),
            agents=[
                WorkflowStepDef(
                    name="sub_wf",
                    workflow="does-not-exist.yaml",
                    routes=[RouteDef(to="$end")],
                ),
            ],
            output={"result": "{{ sub_wf.output.result }}"},
        )
        engine = WorkflowEngine(config, provider=None, workflow_path=parent_path)

        data = await engine.build_workflow_started_data()

        sub_wf_entry = next(a for a in data["agents"] if a["name"] == "sub_wf")
        assert sub_wf_entry["subworkflow"] is None

    @pytest.mark.asyncio
    async def test_self_referencing_subworkflow_resolves_to_none(
        self, tmp_workflow_dir: Path
    ) -> None:
        """A sub-workflow that references itself is caught by `visited` and degrades to `None`.

        Without the cycle guard this would recurse until `MAX_SUBWORKFLOW_DEPTH`
        (still bounded) or raise; either way the eager preview must not crash
        `build_workflow_started_data`.
        """
        _write_yaml(
            tmp_workflow_dir / "self.yaml",
            """\
            workflow:
              name: self-referencing
              entry_point: recurse
              runtime:
                provider: copilot
              limits:
                max_iterations: 5
            agents:
              - name: recurse
                type: workflow
                workflow: self.yaml
                routes:
                  - to: "$end"
            output:
              result: "{{ recurse.output.result }}"
            """,
        )

        parent_path = tmp_workflow_dir / "parent.yaml"
        config = WorkflowConfig(
            workflow=WorkflowDef(
                name="parent-workflow",
                entry_point="sub_wf",
                runtime=RuntimeConfig(provider="copilot"),
                limits=LimitsConfig(max_iterations=10),
            ),
            agents=[
                WorkflowStepDef(
                    name="sub_wf",
                    workflow="self.yaml",
                    routes=[RouteDef(to="$end")],
                ),
            ],
            output={"result": "{{ sub_wf.output.result }}"},
        )
        engine = WorkflowEngine(config, provider=None, workflow_path=parent_path)

        data = await engine.build_workflow_started_data()

        sub = next(a for a in data["agents"] if a["name"] == "sub_wf")["subworkflow"]
        assert sub is not None
        assert sub["name"] == "self-referencing"
        # The nested `recurse` agent's own self-reference is caught by the
        # cycle guard and resolves to None rather than recursing forever.
        nested = next(a for a in sub["agents"] if a["name"] == "recurse")["subworkflow"]
        assert nested is None

    @pytest.mark.asyncio
    async def test_mutually_referencing_subworkflows_resolve_to_none(
        self, tmp_workflow_dir: Path
    ) -> None:
        """A→B→A mutual references are caught by `visited`, not just direct self-reference."""
        _write_yaml(
            tmp_workflow_dir / "a.yaml",
            """\
            workflow:
              name: workflow-a
              entry_point: to_b
              runtime:
                provider: copilot
              limits:
                max_iterations: 5
            agents:
              - name: to_b
                type: workflow
                workflow: b.yaml
                routes:
                  - to: "$end"
            output:
              result: "{{ to_b.output.result }}"
            """,
        )
        _write_yaml(
            tmp_workflow_dir / "b.yaml",
            """\
            workflow:
              name: workflow-b
              entry_point: to_a
              runtime:
                provider: copilot
              limits:
                max_iterations: 5
            agents:
              - name: to_a
                type: workflow
                workflow: a.yaml
                routes:
                  - to: "$end"
            output:
              result: "{{ to_a.output.result }}"
            """,
        )

        parent_path = tmp_workflow_dir / "parent.yaml"
        config = WorkflowConfig(
            workflow=WorkflowDef(
                name="parent-workflow",
                entry_point="sub_wf",
                runtime=RuntimeConfig(provider="copilot"),
                limits=LimitsConfig(max_iterations=10),
            ),
            agents=[
                WorkflowStepDef(
                    name="sub_wf",
                    workflow="a.yaml",
                    routes=[RouteDef(to="$end")],
                ),
            ],
            output={"result": "{{ sub_wf.output.result }}"},
        )
        engine = WorkflowEngine(config, provider=None, workflow_path=parent_path)

        data = await engine.build_workflow_started_data()

        a_topology = next(a for a in data["agents"] if a["name"] == "sub_wf")["subworkflow"]
        assert a_topology is not None
        assert a_topology["name"] == "workflow-a"
        b_topology = next(a for a in a_topology["agents"] if a["name"] == "to_b")["subworkflow"]
        assert b_topology is not None
        assert b_topology["name"] == "workflow-b"
        # b.yaml's `to_a` step would re-enter a.yaml — caught by `visited`.
        a_again = next(a for a in b_topology["agents"] if a["name"] == "to_a")["subworkflow"]
        assert a_again is None

    @pytest.mark.asyncio
    async def test_eager_resolution_stops_at_max_subworkflow_depth(
        self, tmp_workflow_dir: Path
    ) -> None:
        """A chain deeper than `MAX_SUBWORKFLOW_DEPTH` truncates cleanly (returns `None`)
        rather than raising or recursing unboundedly."""
        # Build a chain of MAX_SUBWORKFLOW_DEPTH + 2 workflows, each pointing to the next.
        chain_len = MAX_SUBWORKFLOW_DEPTH + 2
        for i in range(chain_len):
            is_last = i == chain_len - 1
            agents_yaml = (
                """\
                  - name: leaf
                    prompt: "hi"
                    routes:
                      - to: "$end"
                """
                if is_last
                else f"""\
                  - name: next_step
                    type: workflow
                    workflow: level_{i + 1}.yaml
                    routes:
                      - to: "$end"
                """
            )
            entry_name = "leaf" if is_last else "next_step"
            _write_yaml(
                tmp_workflow_dir / f"level_{i}.yaml",
                f"""\
                workflow:
                  name: level-{i}
                  entry_point: {entry_name}
                  runtime:
                    provider: copilot
                  limits:
                    max_iterations: 5
                agents:
                {agents_yaml}
                output:
                  result: "{{{{ {entry_name}.output.result }}}}"
                """,
            )

        parent_path = tmp_workflow_dir / "parent.yaml"
        config = WorkflowConfig(
            workflow=WorkflowDef(
                name="parent-workflow",
                entry_point="sub_wf",
                runtime=RuntimeConfig(provider="copilot"),
                limits=LimitsConfig(max_iterations=10),
            ),
            agents=[
                WorkflowStepDef(
                    name="sub_wf",
                    workflow="level_0.yaml",
                    routes=[RouteDef(to="$end")],
                ),
            ],
            output={"result": "{{ sub_wf.output.result }}"},
        )
        engine = WorkflowEngine(config, provider=None, workflow_path=parent_path)

        # Must complete without raising / hanging.
        data = await engine.build_workflow_started_data()

        # Walk the resolved chain and confirm it truncates to `None` at or
        # before MAX_SUBWORKFLOW_DEPTH levels deep, rather than resolving
        # the full (chain_len)-level chain.
        topology = next(a for a in data["agents"] if a["name"] == "sub_wf")["subworkflow"]
        depth = 0
        while topology is not None:
            depth += 1
            next_agent = next((a for a in topology["agents"] if a["name"] == "next_step"), None)
            topology = next_agent["subworkflow"] if next_agent else None
        assert depth <= MAX_SUBWORKFLOW_DEPTH

    @pytest.mark.asyncio
    async def test_eager_resolution_dedups_registry_fetch_with_real_execution(
        self, tmp_workflow_dir: Path
    ) -> None:
        """The eager preview and the real sub-workflow execution share one cached
        resolution — a registry-backed `workflow:` ref is fetched only once per run,
        not once for the dashboard preview and again when the engine executes it."""
        from unittest.mock import patch

        from conductor.providers.copilot import CopilotProvider
        from conductor.registry.config import RegistryEntry, RegistryType
        from conductor.registry.resolver import ResolvedRef

        cached_sub = tmp_workflow_dir / "cache" / "sub.yaml"
        cached_sub.parent.mkdir(parents=True)
        _write_yaml(
            cached_sub,
            """\
            workflow:
              name: registry-sub
              entry_point: do_work
              runtime:
                provider: copilot
              limits:
                max_iterations: 5
            agents:
              - name: do_work
                prompt: do it
                routes:
                  - to: "$end"
            output:
              result: "{{ do_work.output.result }}"
            """,
        )

        parent_path = tmp_workflow_dir / "parent.yaml"
        parent_path.write_text("dummy", encoding="utf-8")

        config = WorkflowConfig(
            workflow=WorkflowDef(
                name="parent",
                entry_point="sub_wf",
                runtime=RuntimeConfig(provider="copilot"),
                limits=LimitsConfig(max_iterations=10),
            ),
            agents=[
                WorkflowStepDef(
                    name="sub_wf",
                    workflow="analysis@team-a#v1.0.0",
                    routes=[RouteDef(to="$end")],
                ),
            ],
            output={"result": "{{ sub_wf.output.result }}"},
        )

        fetch_calls: list[Path] = []

        def tracked_fetch(*args, **kwargs):
            fetch_calls.append(cached_sub)
            return cached_sub

        fake_entry = RegistryEntry(type=RegistryType.github, source="https://github.com/x/y")
        fake_resolved = ResolvedRef(
            kind="registry",
            workflow="analysis",
            registry_name="team-a",
            ref="v1.0.0",
            registry_entry=fake_entry,
        )

        def mock_handler(agent, prompt, context):
            return {"result": "ok"}

        provider = CopilotProvider(mock_handler=mock_handler)
        engine = WorkflowEngine(config, provider, workflow_path=parent_path)

        with (
            patch("conductor.registry.resolver.resolve_ref", return_value=fake_resolved),
            patch("conductor.registry.cache.fetch_workflow", side_effect=tracked_fetch),
        ):
            data = await engine.build_workflow_started_data()
            # The eager preview alone must already have triggered exactly
            # one registry fetch.
            assert len(fetch_calls) == 1
            sub = next(a for a in data["agents"] if a["name"] == "sub_wf")["subworkflow"]
            assert sub is not None
            assert sub["name"] == "registry-sub"

            result = await engine.run({})

        # The real execution reused the memoized resolution — still just
        # one fetch for the whole run, not two.
        assert len(fetch_calls) == 1
        assert result["result"] == "ok"


class TestSubWorkflowGateEnvironment:
    """A gate inside a sub-workflow must see the parent's interaction environment."""

    @pytest.mark.asyncio
    async def test_nested_gate_inherits_bg_mode_and_skips_cli_prompt(
        self, tmp_workflow_dir: Path
    ) -> None:
        """In ``--web-bg``, a gate nested in a sub-workflow must wait web-only.

        Only the CLI builds a ``RunContext``, so a child engine used to read
        ``bg_mode`` as False. With a dashboard attached and stdin looking like
        a TTY, the gate then raced the CLI arm, ``Prompt.ask`` raised
        ``EOFError`` instantly, won ``FIRST_COMPLETED``, and failed the run --
        the issue #286 crash surviving one level of nesting.
        """
        from unittest.mock import patch

        from conductor.engine.workflow import RunContext

        _write_yaml(
            tmp_workflow_dir / "sub.yaml",
            """\
            workflow:
              name: sub-gate
              entry_point: approval_gate
              runtime:
                provider: copilot
              limits:
                max_iterations: 5
            agents:
              - name: approval_gate
                type: human_gate
                prompt: "Approve?"
                options:
                  - label: Approve
                    value: approve
                    route: "$end"
            output:
              decision: "approve"
            """,
        )

        parent_path = tmp_workflow_dir / "parent.yaml"
        parent_path.write_text("dummy", encoding="utf-8")

        config = WorkflowConfig(
            workflow=WorkflowDef(
                name="parent-gate",
                entry_point="nested",
                runtime=RuntimeConfig(provider="copilot"),
                limits=LimitsConfig(max_iterations=10),
            ),
            agents=[
                WorkflowStepDef(
                    name="nested",
                    workflow="sub.yaml",
                    routes=[RouteDef(to="$end")],
                ),
            ],
            output={"decision": "{{ nested.output.decision }}"},
        )

        mock_dashboard = MagicMock()
        registrations = []

        def _answer(registration):
            registrations.append(registration)
            registration.submit(
                {
                    "agent_name": registration.agent_name,
                    "selected_value": "approve",
                    "additional_input": {},
                    "prompt_id": registration.prompt_id,
                }
            )

        mock_dashboard.register_gate.side_effect = _answer
        mock_dashboard.has_connections = MagicMock(return_value=True)

        provider = CopilotProvider(mock_handler=lambda agent, prompt, context: {})
        engine = WorkflowEngine(
            config,
            provider,
            workflow_path=parent_path,
            skip_gates=False,
            web_dashboard=mock_dashboard,
            run_context=RunContext(bg_mode=True),
        )

        # A TTY-looking stdin is what made the child take the racing path.
        with (
            patch("conductor.gates.human.sys.stdin.isatty", return_value=True),
            patch("conductor.gates.human.Prompt.ask", side_effect=EOFError) as cli_prompt,
        ):
            result = await engine.run({})

        assert result["decision"] == "approve"
        cli_prompt.assert_not_called()
        assert len(registrations) == 1


class TestSubWorkflowBgDiagnostics:
    """Sub-workflows report the root's bg capture logs, not its identity (issue #671).

    The CLI consumes the launcher's ``CONDUCTOR_BG_*_LOG`` variables at
    entry, so a child engine can no longer read them from the environment.
    The root hands them down through a private log-path handoff instead of
    its whole ``RunContext``, so the child's run id and event-log identity
    stay unchanged.
    """

    _SUB_YAML = """\
        workflow:
          name: sub-diag
          entry_point: inner
          runtime:
            provider: copilot
          limits:
            max_iterations: 5
        agents:
          - name: inner
            prompt: "inner"
            routes:
              - to: "$end"
        output:
          result: "done"
        """

    @staticmethod
    def _root_context() -> Any:
        from conductor.engine.workflow import RunContext

        return RunContext(
            run_id="rootrun1",
            log_file="/tmp/root.events.jsonl",
            bg_mode=True,
            bg_stderr_log="/tmp/root.bg.stderr.log",
            bg_stdout_log="/tmp/root.bg.stdout.log",
        )

    @staticmethod
    def _started_systems(events: list[WorkflowEvent]) -> tuple[dict, list[dict]]:
        started = [e.data for e in events if e.type == "workflow_started"]
        root = [d["system"] for d in started if not d.get("subworkflow_path")]
        children = [d["system"] for d in started if d.get("subworkflow_path")]
        assert len(root) == 1
        assert children, "expected a nested workflow_started event"
        return root[0], children

    def _assert_child_systems(self, root: dict, children: list[dict]) -> None:
        assert root["run_id"] == "rootrun1"
        assert root["bg_stderr_log"] == "/tmp/root.bg.stderr.log"
        for system in children:
            assert system["bg_mode"] is True
            assert system["bg_stderr_log"] == "/tmp/root.bg.stderr.log"
            assert system["bg_stdout_log"] == "/tmp/root.bg.stdout.log"
            assert system["run_id"] == ""
            assert system["log_file"] == ""

    @pytest.mark.asyncio
    async def test_sequential_subworkflow_inherits_bg_log_paths_only(
        self, tmp_workflow_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("CONDUCTOR_BG_STDERR_LOG", raising=False)
        monkeypatch.delenv("CONDUCTOR_BG_STDOUT_LOG", raising=False)
        _write_yaml(tmp_workflow_dir / "sub.yaml", self._SUB_YAML)
        parent_path = tmp_workflow_dir / "parent.yaml"
        parent_path.write_text("dummy", encoding="utf-8")

        config = WorkflowConfig(
            workflow=WorkflowDef(
                name="parent",
                entry_point="nested",
                runtime=RuntimeConfig(provider="copilot"),
                limits=LimitsConfig(max_iterations=10),
            ),
            agents=[
                WorkflowStepDef(name="nested", workflow="sub.yaml", routes=[RouteDef(to="$end")]),
            ],
            output={"result": "{{ nested.output.result }}"},
        )

        emitter = WorkflowEventEmitter()
        events: list[WorkflowEvent] = []
        emitter.subscribe(events.append)
        provider = CopilotProvider(mock_handler=lambda agent, prompt, context: {})
        engine = WorkflowEngine(
            config,
            provider,
            workflow_path=parent_path,
            event_emitter=emitter,
            run_context=self._root_context(),
        )

        await engine.run({})

        root, children = self._started_systems(events)
        assert len(children) == 1
        self._assert_child_systems(root, children)

    @pytest.mark.asyncio
    async def test_for_each_subworkflow_inherits_bg_log_paths_only(
        self, tmp_workflow_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("CONDUCTOR_BG_STDERR_LOG", raising=False)
        monkeypatch.delenv("CONDUCTOR_BG_STDOUT_LOG", raising=False)
        _write_yaml(tmp_workflow_dir / "sub.yaml", self._SUB_YAML)
        parent_path = tmp_workflow_dir / "parent.yaml"
        parent_path.write_text("dummy", encoding="utf-8")

        config = WorkflowConfig(
            workflow=WorkflowDef(
                name="parent",
                entry_point="finder",
                runtime=RuntimeConfig(provider="copilot"),
                limits=LimitsConfig(max_iterations=20),
            ),
            agents=[
                AgentDef(
                    name="finder",
                    prompt="find",
                    output={"items": OutputField(type="array")},
                    routes=[RouteDef(to="batch")],
                ),
            ],
            for_each=[
                ForEachDef(
                    name="batch",
                    type="for_each",
                    source="finder.output.items",
                    **{"as": "item"},
                    max_concurrent=1,
                    agent=WorkflowStepDef(
                        name="runner",
                        workflow="sub.yaml",
                        input_mapping={"item": "{{ item }}"},
                    ),
                    routes=[RouteDef(to="$end")],
                ),
            ],
            output={"done": "1"},
        )

        def _handler(agent: Any, prompt: str, context: Any) -> dict[str, Any]:
            if agent.name == "finder":
                return {"items": ["a", "b"]}
            return {}

        emitter = WorkflowEventEmitter()
        events: list[WorkflowEvent] = []
        emitter.subscribe(events.append)
        engine = WorkflowEngine(
            config,
            CopilotProvider(mock_handler=_handler),
            workflow_path=parent_path,
            event_emitter=emitter,
            run_context=self._root_context(),
        )

        await engine.run({})

        root, children = self._started_systems(events)
        assert len(children) == 2
        self._assert_child_systems(root, children)


class TestSubWorkflowGateTimeoutBoundary:
    """A child's timed gate is not restored through the parent's checkpoint (#700).

    Parent-level restart of a ``type: workflow`` step re-runs the child, which
    creates a new activation and deadline; only a checkpoint that captured the
    gate in its own workflow keeps the original deadline.
    """

    @pytest.mark.asyncio
    async def test_parent_checkpoint_excludes_child_activation(
        self, tmp_workflow_dir: Path
    ) -> None:
        import asyncio
        from unittest.mock import MagicMock, patch

        from conductor.engine.checkpoint import CheckpointManager
        from conductor.engine.context import WorkflowContext
        from conductor.engine.limits import LimitEnforcer
        from conductor.engine.workflow import RunContext

        _write_yaml(
            tmp_workflow_dir / "sub.yaml",
            """\
            workflow:
              name: sub-timed-gate
              entry_point: approval_gate
              runtime:
                provider: copilot
              limits:
                max_iterations: 5
            agents:
              - name: approval_gate
                type: human_gate
                prompt: "Approve?"
                options:
                  - label: Approve
                    value: approve
                    route: "$end"
                timeout:
                  after: 5m
                  choose: approve
            output:
              decision: "{{ approval_gate.output.selected }}"
            """,
        )
        parent_path = tmp_workflow_dir / "parent.yaml"
        parent_path.write_text("dummy", encoding="utf-8")
        config = WorkflowConfig(
            workflow=WorkflowDef(
                name="parent-timed",
                entry_point="nested",
                runtime=RuntimeConfig(provider="copilot"),
                limits=LimitsConfig(max_iterations=10),
            ),
            agents=[
                WorkflowStepDef(name="nested", workflow="sub.yaml", routes=[RouteDef(to="$end")])
            ],
            output={"decision": "{{ nested.output.decision }}"},
        )
        now = [1_700_000_000.0]
        deadlines: list[float | None] = []

        def _dashboard(answer: bool) -> MagicMock:
            dash = MagicMock()

            def _register(registration):
                deadlines.append(registration.deadline)
                if answer:
                    registration.submit(
                        {
                            "agent_name": registration.agent_name,
                            "selected_value": "approve",
                            "prompt_id": registration.prompt_id,
                        }
                    )

            dash.register_gate.side_effect = _register
            return dash

        def _engine(answer: bool) -> WorkflowEngine:
            engine = WorkflowEngine(
                config,
                CopilotProvider(mock_handler=lambda *a: {}),
                workflow_path=parent_path,
                web_dashboard=_dashboard(answer),
                run_context=RunContext(bg_mode=True),
            )
            engine._gate_clock = lambda: now[0]
            engine._gate_poll_interval = 0.01
            return engine

        first = _engine(answer=False)
        with patch.object(CheckpointManager, "get_checkpoints_dir", return_value=tmp_workflow_dir):
            task = asyncio.create_task(first.run({}))
            await asyncio.sleep(0.2)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            path = first._write_checkpoint(None, "failure")
        assert path is not None
        cp = CheckpointManager.load_checkpoint(path)
        assert cp.current_agent == "nested"
        assert cp.active_gate is None

        now[0] += 120
        second = _engine(answer=True)
        second.set_context(WorkflowContext.from_dict(cp.context))
        second.set_limits(
            LimitEnforcer.from_dict(
                cp.limits, timeout_seconds=None, budget_usd=None, budget_mode="audit"
            )
        )
        with patch.object(CheckpointManager, "get_checkpoints_dir", return_value=tmp_workflow_dir):
            result = await second.resume(cp.current_agent, checkpoint=cp)

        assert result["decision"] == "approve"
        # The rerun child opened a new activation with its own deadline.
        assert deadlines == [1_700_000_300.0, 1_700_000_420.0]
