"""`examples/copilot-session-key.yaml`: cross-agent reuse and a loop-back on Copilot (#665)."""

from __future__ import annotations

from pathlib import Path

from conductor.config.loader import load_config
from conductor.config.schema import AgentDef
from conductor.config.validator import validate_workflow_config

_EXAMPLE = Path(__file__).parent.parent.parent / "examples" / "copilot-session-key.yaml"


def test_passes_full_validation() -> None:
    """`conductor validate` semantics: the capability, concurrency and shared
    access checks for ``session_key`` all live in the validator."""
    config = load_config(_EXAMPLE)
    validate_workflow_config(config, workflow_path=_EXAMPLE)

    assert config.workflow.runtime.provider.name == "copilot"


def test_the_loop_back_and_the_hand_off_share_one_key() -> None:
    config = load_config(_EXAMPLE)
    keys = {a.name: a.session_key if isinstance(a, AgentDef) else None for a in config.agents}

    assert keys["investigate"] == keys["summarize"] == "investigation"
    assert keys["verify"] is None


def test_the_loop_back_route_exists() -> None:
    config = load_config(_EXAMPLE)
    verify = next(a for a in config.agents if a.name == "verify")

    assert "investigate" in {route.to for route in verify.routes}


def test_agents_sharing_the_key_declare_the_same_tools() -> None:
    """Copilot refuses a shared key across different access."""
    config = load_config(_EXAMPLE)
    agents = {a.name: a for a in config.agents if isinstance(a, AgentDef)}

    assert agents["investigate"].tools == agents["summarize"].tools
