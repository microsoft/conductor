"""Schema and static-validation tests for ``$continue`` routes (issue #669)."""

from __future__ import annotations

import textwrap
from pathlib import Path

import pytest
from pydantic import ValidationError as PydanticValidationError

from conductor.config import load_config_string
from conductor.config.schema import LimitsConfig, RouteDef, WorkflowConfig
from conductor.config.validator import validate_workflow_config
from conductor.exceptions import ConfigurationError


def _load(body: str):
    return load_config_string(textwrap.dedent(body))


BASE = """
workflow:
  name: c
  entry_point: s
  input:
    cursor: {{type: string, required: false, default: ""}}
agents:
  - name: s
    type: set
    value: "1"
    routes:
{routes}
"""


class TestRouteDef:
    def test_with_alias_accepted_on_continue(self) -> None:
        route = RouteDef.model_validate({"to": "$continue", "with": {"cursor": "{{ x }}"}})
        assert route.with_ == {"cursor": "{{ x }}"}
        assert route.is_continuation
        assert route.model_dump(by_alias=True)["with"] == {"cursor": "{{ x }}"}

    def test_with_rejected_on_other_targets(self) -> None:
        with pytest.raises(PydanticValidationError, match="only allowed on routes to"):
            RouteDef.model_validate({"to": "$end", "with": {"a": "1"}})

    def test_output_rejected_on_continue(self) -> None:
        with pytest.raises(PydanticValidationError, match="cannot declare 'output'"):
            RouteDef.model_validate({"to": "$continue", "output": {"a": "1"}})

    def test_carry_names_must_be_identifiers(self) -> None:
        with pytest.raises(PydanticValidationError, match="invalid input name"):
            RouteDef.model_validate({"to": "$continue", "with": {"not valid": "1"}})

    def test_revalidation_keeps_restriction(self) -> None:
        route = RouteDef.model_validate({"to": "$continue", "with": {"a": "1"}})
        with pytest.raises(PydanticValidationError):
            RouteDef.model_validate({**route.model_dump(by_alias=True), "to": "next"})


class TestLimits:
    def test_max_generations_optional_positive(self) -> None:
        assert LimitsConfig().max_generations is None
        assert LimitsConfig(max_generations=1).max_generations == 1
        with pytest.raises(PydanticValidationError):
            LimitsConfig(max_generations=0)

    def test_max_iterations_unchanged(self) -> None:
        with pytest.raises(PydanticValidationError):
            LimitsConfig(max_iterations=501)


class TestReferences:
    def test_continue_accepted_on_routable_step(self) -> None:
        config = _load(BASE.format(routes="      - to: $continue"))
        assert config.uses_continuation
        assert [src for src, _ in config.continuation_routes] == ["s"]

    def test_group_routes_accept_continue(self) -> None:
        config = _load(
            """
            workflow: {name: g, entry_point: grp}
            agents:
              - {name: a, type: set, value: "1"}
              - {name: b, type: set, value: "2"}
            parallel:
              - name: grp
                agents: [a, b]
                routes: [{to: $continue}]
            """
        )
        assert [src for src, _ in config.continuation_routes] == ["grp"]

    def test_parallel_member_route_rejected(self) -> None:
        with pytest.raises(ConfigurationError, match="parallel group cannot route"):
            _load(
                """
                workflow: {name: g, entry_point: grp}
                agents:
                  - {name: a, type: set, value: "1", routes: [{to: $continue}]}
                  - {name: b, type: set, value: "2"}
                parallel:
                  - {name: grp, agents: [a, b]}
                """
            )

    def test_for_each_inline_route_rejected(self) -> None:
        with pytest.raises(ConfigurationError, match="inline agent"):
            _load(
                """
                workflow: {name: f, entry_point: seed}
                agents:
                  - {name: seed, type: set, values: {items: "[1]"}, routes: [{to: fe}]}
                for_each:
                  - name: fe
                    type: for_each
                    source: seed.output.items
                    as: item
                    agent: {name: inner, type: set, value: "1", routes: [{to: $continue}]}
                """
            )

    def test_gate_option_rejected(self) -> None:
        with pytest.raises(ConfigurationError, match="cannot route to '\\$continue'"):
            _load(
                """
                workflow: {name: g, entry_point: gate}
                agents:
                  - name: gate
                    type: human_gate
                    prompt: "?"
                    options: [{label: go, value: go, route: $continue}]
                """
            )

    def test_abort_route_rejected(self) -> None:
        with pytest.raises(ConfigurationError, match="abort_route cannot be"):
            _load(
                """
                workflow: {name: q, entry_point: ask}
                agents:
                  - name: ask
                    type: questions
                    questions: [{text: "?"}]
                    allow_abort: true
                    abort_route: $continue
                """
            )

    def test_reserved_name_rejected(self) -> None:
        with pytest.raises(ConfigurationError, match="reserved route target"):
            _load(
                """
                workflow: {name: r, entry_point: $continue}
                agents:
                  - {name: $continue, type: set, value: "1"}
                """
            )


class TestStaticValidation:
    def test_valid_continuation_has_no_errors(self) -> None:
        config = _load(
            BASE.format(routes="      - to: $continue\n        with: {cursor: '{{ s.output }}'}")
        )
        validate_workflow_config(config)

    def test_undeclared_carry_rejected(self) -> None:
        config = _load(BASE.format(routes="      - to: $continue\n        with: {other: '1'}"))
        with pytest.raises(ConfigurationError, match="not a declared workflow input"):
            validate_workflow_config(config)

    def test_carry_template_unknown_reference(self) -> None:
        config = _load(
            BASE.format(routes="      - to: $continue\n        with: {cursor: '{{ nope.output }}'}")
        )
        with pytest.raises(ConfigurationError, match="unknown agent 'nope'"):
            validate_workflow_config(config)

    def test_continuation_is_not_a_final_output_path(self) -> None:
        config = _load(
            """
            workflow: {name: o, entry_point: s}
            agents:
              - name: s
                type: set
                value: "1"
                routes:
                  - {to: $continue, when: "{{ output == '2' }}"}
                  - {to: t}
              - {name: t, type: set, value: "2", routes: [{to: $end}]}
            output: {v: "{{ t.output }}"}
            """
        )
        assert not any("may not run on all paths" in w for w in validate_workflow_config(config))

    def test_retained_workspace_rejected(self) -> None:
        config = _load(
            """
            workflow:
              name: w
              entry_point: s
              workspace: {persistence: durable}
            agents:
              - {name: s, type: set, value: "1", routes: [{to: $continue}]}
            """
        )
        with pytest.raises(ConfigurationError, match="retained workspaces"):
            validate_workflow_config(config)

    def test_remote_provider_rejected(self) -> None:
        config = _load(
            """
            workflow: {name: w, entry_point: a}
            agents:
              - {name: a, provider: aca, prompt: hi, routes: [{to: $continue}]}
            """
        )
        with pytest.raises(ConfigurationError, match="remote 'aca' provider"):
            validate_workflow_config(config)

    @pytest.mark.parametrize(
        ("provider", "agent_provider", "inline", "external_env"),
        [
            ({"name": "copilot", "runtime_url": "localhost:3000"}, None, False, False),
            ("copilot", None, False, True),
            ("claude", "copilot", False, True),
            ({"name": "copilot", "runtime_url": "localhost:3000"}, None, True, False),
            ("copilot", "aca", True, False),
            ({"name": "aca", "pool_endpoint": "https://pool.invalid"}, None, True, False),
        ],
        ids=[
            "external-copilot-settings",
            "external-copilot-environment",
            "external-copilot-agent-override",
            "inline-external-copilot",
            "inline-aca-override",
            "inline-aca-default",
        ],
    )
    async def test_provider_reset_refusal_matches_runtime(
        self,
        monkeypatch: pytest.MonkeyPatch,
        provider: str | dict[str, str],
        agent_provider: str | None,
        inline: bool,
        external_env: bool,
    ) -> None:
        from unittest.mock import AsyncMock

        from conductor.engine.workflow import WorkflowEngine
        from conductor.providers.registry import ProviderRegistry

        monkeypatch.delenv("COPILOT_PROVIDER_RUNTIME_URL", raising=False)
        if external_env:
            monkeypatch.setenv("COPILOT_PROVIDER_RUNTIME_URL", "localhost:3000")
        worker = {"name": "worker", "prompt": "hi"}
        if agent_provider is not None:
            worker["provider"] = agent_provider
        config = WorkflowConfig.model_validate(
            {
                "workflow": {
                    "name": "provider-reset",
                    "entry_point": "seed" if inline else "worker",
                    "runtime": {"provider": provider},
                },
                "agents": (
                    [
                        {
                            "name": "seed",
                            "type": "set",
                            "values": {"items": "[1]"},
                            "routes": [{"to": "batch"}],
                        }
                    ]
                    if inline
                    else [{**worker, "routes": [{"to": "$continue"}]}]
                ),
                "for_each": (
                    [
                        {
                            "name": "batch",
                            "type": "for_each",
                            "source": "seed.output.items",
                            "as": "item",
                            "agent": worker,
                            "routes": [{"to": "$continue"}],
                        }
                    ]
                    if inline
                    else []
                ),
            }
        )
        with pytest.raises(ConfigurationError, match="cannot reset its sessions"):
            validate_workflow_config(config)

        registry = ProviderRegistry(config)
        get_provider = AsyncMock(side_effect=AssertionError("Provider must not be instantiated"))
        monkeypatch.setattr(registry, "get_provider", get_provider)
        engine = WorkflowEngine(config, registry=registry)
        with pytest.raises(ConfigurationError, match="cannot reset its sessions"):
            await engine.run({})
        get_provider.assert_not_awaited()

    def test_nested_continuation_rejected(self, tmp_path: Path) -> None:
        (tmp_path / "child.yaml").write_text(
            "workflow: {name: child, entry_point: c}\n"
            "agents:\n  - {name: c, type: set, value: '1', routes: [{to: $continue}]}\n"
        )
        parent = tmp_path / "parent.yaml"
        parent.write_text(
            "workflow: {name: parent, entry_point: sub}\n"
            "agents:\n  - {name: sub, type: workflow, workflow: ./child.yaml}\n"
        )
        from conductor.config import load_config

        with pytest.raises(ConfigurationError, match="supported only in the root"):
            validate_workflow_config(load_config(parent), workflow_path=parent)
