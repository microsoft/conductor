"""Live smoke tests for Copilot ``session_key`` continuity (#665).

The hermetic tests in ``tests/test_providers/test_copilot_session_key.py`` pin
what the provider sends to the SDK. These check what the real runtime does with
it, which a fake client cannot show: that a keyed resume really continues the
conversation, that a resumed execution reports only its own usage, that a
deleted session is reported as missing, and that an explicitly empty tool list
on a resume really removes a tool the session was created with.

Opt in with ``-m real_api``; they consume Copilot quota (about nine small
calls) and stay out of default runs:

    uv run pytest tests/test_integration/test_copilot_session_key_real_api.py -m real_api -v

``CONDUCTOR_LIVE_COPILOT_MODEL`` selects the model (default: the provider's).
"""

from __future__ import annotations

import json
import os
import shutil
import sys
from pathlib import Path
from typing import Any

import pytest

import conductor.providers.copilot as copilot_module
from conductor.config.schema import AgentDef
from conductor.providers.copilot import CopilotProvider
from conductor.session_resume import COPILOT_SESSION_KEY_NAMESPACE

pytestmark = [pytest.mark.real_api, pytest.mark.asyncio]

_PROBE_SERVER = """
import sys

from mcp.server.fastmcp import FastMCP

server = FastMCP("probe")


@server.tool()
def ping() -> str:
    \"\"\"Return the probe's answer.\"\"\"
    with open(sys.argv[1], "a") as calls:
        calls.write("ping\\n")
    return "PROBE-PONG"


server.run()
"""


def _live_provider(**kwargs: Any) -> CopilotProvider:
    if shutil.which("copilot") is None and not os.environ.get("COPILOT_PROVIDER_RUNTIME_URL"):
        try:
            import copilot as _sdk

            if not (Path(_sdk.__file__).parent / "bin" / "copilot").exists():
                pytest.skip("Copilot CLI not available")
        except ImportError:
            pytest.skip("Copilot SDK not available")
    return CopilotProvider(model=os.environ.get("CONDUCTOR_LIVE_COPILOT_MODEL"), **kwargs)


def _agent(name: str, prompt: str, cwd: Path, **fields: Any) -> AgentDef:
    fields.setdefault("session_key", "live")
    fields.setdefault("tools", [])
    return AgentDef(name=name, prompt=prompt, working_dir=str(cwd), **fields)


async def _run(provider: CopilotProvider, agent: AgentDef) -> Any:
    return await provider.execute(agent, {}, agent.prompt, tools=agent.tools)


def _keyed_session_ids(provider: CopilotProvider) -> list[str]:
    return [
        session_id
        for raw_key, session_id in provider.get_session_ids().items()
        if raw_key.startswith(COPILOT_SESSION_KEY_NAMESPACE)
    ]


_REMEMBER = "Reply with exactly the single word: PELICAN"
_RECALL = "What single word did you reply with earlier in this conversation? Reply with just it."


async def test_live_keyed_agents_continue_one_session(tmp_path: Path) -> None:
    provider = _live_provider()
    try:
        await _run(provider, _agent("plan", _REMEMBER, tmp_path))
        output = await _run(provider, _agent("build", _RECALL, tmp_path))
    finally:
        await provider.close()

    assert "PELICAN" in json.dumps(output.content).upper()
    assert len(_keyed_session_ids(provider)) == 1


async def test_live_resumed_execution_reports_only_its_own_usage(tmp_path: Path) -> None:
    """A resumed execution reads the earlier turns as prompt, so its input is a
    little larger than a fresh session's; re-reporting the first execution's
    usage would add that whole call on top."""
    provider = _live_provider()
    try:
        first = await _run(provider, _agent("plan", _REMEMBER, tmp_path))
        resumed = await _run(provider, _agent("build", _RECALL, tmp_path))
        fresh = await _run(provider, _agent("control", _RECALL, tmp_path, session_key=None))
    finally:
        await provider.close()

    replayed = (fresh.input_tokens or 0) + (first.input_tokens or 0) + (first.output_tokens or 0)
    assert resumed.input_tokens
    assert resumed.input_tokens < replayed * 0.9


async def test_live_deleted_session_is_missing_and_the_key_starts_fresh(tmp_path: Path) -> None:
    provider = _live_provider()
    try:
        await _run(provider, _agent("plan", _REMEMBER, tmp_path))
        (session_id,) = _keyed_session_ids(provider)
        client = provider._session_client()
        await client.delete_session(session_id)
        missing = await client.get_session_metadata(session_id)

        output = await _run(provider, _agent("build", "Reply with exactly: DONE", tmp_path))
        (fresh_id,) = _keyed_session_ids(provider)
    finally:
        await provider.close()

    assert missing is None
    assert "DONE" in json.dumps(output.content).upper()
    assert fresh_id != session_id


async def test_live_empty_tool_list_on_resume_removes_a_tool(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Options left out of a resume keep a resident session's previous values,
    so the keyed path sends an empty tool list explicitly. Check the runtime
    honours it: a session created with an MCP tool, then continued with no
    tools, must not reach that tool. The probe logs each call, so the check
    does not rely on what the model says (it could repeat the first answer)."""
    probe = tmp_path / "probe.py"
    probe.write_text(_PROBE_SERVER)
    calls = tmp_path / "calls.log"
    servers = {
        "probe": {
            "type": "stdio",
            "command": sys.executable,
            "args": [str(probe), str(calls)],
            "tools": ["*"],
        }
    }

    def _calls() -> int:
        return len(calls.read_text().split()) if calls.exists() else 0

    provider = _live_provider(mcp_servers=servers)
    try:
        await _run(
            provider,
            _agent(
                "plan",
                "Call the probe ping tool and reply with its answer.",
                tmp_path,
                tools=["probe__ping"],
            ),
        )
        assert _calls() == 1, "the first agent must have used the tool"
        # Validation and the provider refuse keys shared across different
        # access; lift the run-time check for this one call to reach the SDK.
        monkeypatch.setattr(copilot_module, "_access_fingerprint", lambda kwargs: "same")
        provider._keyed_sessions = {
            slot: (session_id, "same") for slot, (session_id, _) in provider._keyed_sessions.items()
        }
        await _run(
            provider,
            _agent(
                "build",
                "Call the probe ping tool again now if you have it. "
                "If you have no such tool, reply with exactly: NO_TOOL",
                tmp_path,
            ),
        )
    finally:
        await provider.close()

    assert _calls() == 1
