"""Smoke tests for the dependency surface required by Pydantic AI providers.

These tests guard the module-level import contract that the rest of the
provider stack relies on. The OpenAI model/provider classes below are backed
by Conductor's direct ``openai`` dependency, not by the ``openai`` extra of
``pydantic-ai-slim``, which is deliberately not requested: it only adds the
``tiktoken`` tokenizer, which Conductor does not use and which has no Windows
ARM64 wheels (issue #716). ``openai`` must be pinned to a 2.x API compatible
with ``AsyncOpenAI(..., max_retries=0)`` construction. A regression here would
surface as an ImportError or TypeError long before any provider unit test
runs, so this module acts as an early warning.
"""

from __future__ import annotations

import os
import subprocess
import sys
import tomllib
from pathlib import Path

from openai import AsyncOpenAI
from packaging.requirements import Requirement
from pydantic_ai.models.openai import OpenAIChatModel, OpenAIChatModelSettings
from pydantic_ai.providers.openai import OpenAIProvider

from conductor.providers.claude import ClaudeProvider


def test_import_openai_chat_model_settings() -> None:
    """OpenAIChatModelSettings must exist in the installed pydantic-ai-slim."""
    assert OpenAIChatModelSettings is not None


def test_import_openai_chat_model() -> None:
    """OpenAIChatModel must be importable with the direct openai dependency."""
    assert OpenAIChatModel is not None


def test_import_openai_provider() -> None:
    """The OpenAIProvider pydantic-ai shim must be importable."""
    assert OpenAIProvider is not None


def test_import_claude_provider() -> None:
    """ClaudeProvider must still import cleanly after the dependency swap."""
    assert ClaudeProvider is not None


def test_openai_async_client_construction() -> None:
    """AsyncOpenAI accepts explicit max_retries=0 on the pinned 2.x API."""
    client = AsyncOpenAI(api_key="dummy", max_retries=0)
    assert client.max_retries == 0


def test_openai_chat_model_settings_has_reasoning_field() -> None:
    """OpenAIChatModelSettings exposes the reasoning-effort field we use."""
    settings = OpenAIChatModelSettings(openai_reasoning_effort="low")
    assert settings.get("openai_reasoning_effort") == "low"


REPO_ROOT = Path(__file__).resolve().parents[2]

# Runs in a fresh interpreter, so a module imported by an earlier test (or a
# stale tiktoken left in a development environment) cannot hide a dependency.
_WITHOUT_TIKTOKEN = r"""
import importlib.abc
import sys


class _BlockTiktoken(importlib.abc.MetaPathFinder):
    def find_spec(self, name, path=None, target=None):
        if name == "tiktoken" or name.startswith("tiktoken."):
            raise ModuleNotFoundError(f"No module named {name!r} (blocked)", name=name)
        return None


sys.meta_path.insert(0, _BlockTiktoken())
sys.modules.pop("tiktoken", None)
try:
    import tiktoken  # noqa: F401
except ModuleNotFoundError as exc:
    assert "(blocked)" in str(exc), exc
else:
    raise SystemExit("the tiktoken blocker was not effective")

from openai import AsyncOpenAI
from pydantic_ai.models.anthropic import AnthropicModel
from pydantic_ai.models.openai import OpenAIChatModel, OpenAIChatModelSettings
from pydantic_ai.providers.openai import OpenAIProvider

import conductor.providers.claude
import conductor.providers.openai
from conductor.config.schema import AgentDef
from conductor.providers._pydantic_ai.agent_builder import build_agent

assert conductor.providers.claude.ClaudeProvider is not None
assert conductor.providers.openai.OpenAIProvider is not None
assert OpenAIProvider is not None
assert OpenAIChatModelSettings(openai_reasoning_effort="low")["openai_reasoning_effort"] == "low"
assert AsyncOpenAI(api_key="dummy", max_retries=0).max_retries == 0

openai_agent = build_agent(
    AgentDef(name="probe", model="gpt-4o-mini"),
    system_prompt="",
    rendered_prompt="hi",
    backend="openai",
    api_key="sk-dummy",
    resolve_environment=False,
)
assert isinstance(openai_agent.model, OpenAIChatModel), type(openai_agent.model)
assert openai_agent.model.model_name == "gpt-4o-mini"

claude_agent = build_agent(
    AgentDef(name="probe", model="claude-sonnet-4-5"),
    system_prompt="",
    rendered_prompt="hi",
    api_key="sk-ant-dummy",
    resolve_environment=False,
)
assert isinstance(claude_agent.model, AnthropicModel), type(claude_agent.model)

assert "tiktoken" not in sys.modules
print("ok")
"""


def test_openai_and_claude_work_without_tiktoken(tmp_path: Path) -> None:
    """The agent builder and both providers import and build without tiktoken."""
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(("OPENAI_", "ANTHROPIC_", "CONDUCTOR_"))
    }
    env.update(
        HOME=str(tmp_path),
        USERPROFILE=str(tmp_path),
        CONDUCTOR_HOME=str(tmp_path / ".conductor"),
        TMPDIR=str(tmp_path),
        TMP=str(tmp_path),
        TEMP=str(tmp_path),
        CONDUCTOR_NO_UPDATE_CHECK="1",
    )
    proc = subprocess.run(
        [sys.executable, "-c", _WITHOUT_TIKTOKEN],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert proc.stdout.strip() == "ok"


def test_the_openai_extra_is_not_requested() -> None:
    """``openai`` is a direct dependency; ``pydantic-ai-slim[openai]`` is not."""
    project = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    requirements = [Requirement(item) for item in project["project"]["dependencies"]]
    by_name = {req.name: req for req in requirements}

    assert "openai" in by_name
    assert "anthropic" in by_name["pydantic-ai-slim"].extras
    assert "openai" not in by_name["pydantic-ai-slim"].extras


def test_tiktoken_is_not_locked() -> None:
    """Nothing in the lock (and so the release constraints) resolves tiktoken."""
    lock = tomllib.loads((REPO_ROOT / "uv.lock").read_text(encoding="utf-8"))
    names = {package["name"] for package in lock["package"]}

    assert "tiktoken" not in names
    assert "openai" in names
