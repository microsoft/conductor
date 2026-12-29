"""Wire contracts formerly supplied by the MCP v1 tool decorator."""

import json
from pathlib import Path
from unittest.mock import Mock

import pytest
from mcp import Client, MCPError
from mcp.types import ResourceLink, TextContent

from conductor.mcp.serve.catalogue import build_catalogue
from conductor.mcp.serve.options import ServeOptions
from conductor.mcp.serve.server import build_server
from conductor.registry.config import RegistriesConfig
from tests.test_mcp.conftest import write_path_registry


@pytest.mark.parametrize("arguments", [{}, {"count": "3"}, {"count": 3, "_wait_seconds": False}])
async def test_invalid_direct_call_never_reaches_launch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, arguments: dict[str, int | str]
) -> None:
    # Validate the published schema even when the caller skips tools/list.
    entry = write_path_registry(
        tmp_path,
        workflows={
            "count": """\
            workflow:
              name: count
              entry_point: worker
              input:
                count: {type: number, required: true}
            agents:
              - name: worker
                prompt: "Count {{ count }}"
                output:
                  result: {type: string}
            output:
              result: "{{ worker.output.result }}"
            """
        },
    )
    options = ServeOptions()
    config = RegistriesConfig(registries={"local": entry})
    catalogue = build_catalogue(options, registries_config=config, allow_network=False)
    resolve = Mock(return_value=config)
    launch = Mock()
    monkeypatch.setattr("conductor.mcp.serve.invoke.load_registries_config", resolve)
    monkeypatch.setattr("conductor.mcp.serve.invoke.launch_background", launch)

    async with Client(build_server(catalogue, options), mode="legacy") as client:
        result = await client.call_tool("count", arguments)

    assert result.is_error
    [error] = result.content
    assert isinstance(error, TextContent)
    assert error.text.startswith("Input validation error:")
    resolve.assert_not_called()
    launch.assert_not_called()


async def test_invalid_force_cannot_stop_a_run(monkeypatch: pytest.MonkeyPatch) -> None:
    # Lifecycle tools must validate before invoking the stop ladder.
    cancel = Mock()
    monkeypatch.setattr("conductor.mcp.serve.server._cancel_run", cancel)
    options = ServeOptions()
    catalogue = build_catalogue(options, registries_config=RegistriesConfig(), allow_network=False)
    async with Client(build_server(catalogue, options), mode="legacy") as client:
        result = await client.call_tool("conductor_cancel_run", {"run_id": "live", "force": 1})

    assert result.is_error
    cancel.assert_not_called()


async def test_rpc_failure_retains_its_error_code(monkeypatch: pytest.MonkeyPatch) -> None:
    # A protocol failure must not be repackaged as a failed tool result.
    status = Mock(side_effect=MCPError(code=-32603, message="Session failed"))
    monkeypatch.setattr("conductor.mcp.serve.server._run_status", status)
    options = ServeOptions()
    catalogue = build_catalogue(options, registries_config=RegistriesConfig(), allow_network=False)
    async with Client(build_server(catalogue, options), mode="legacy") as client:
        with pytest.raises(MCPError, match="Session failed") as error:
            await client.call_tool("conductor_run_status", {"run_id": "live"})

    assert error.value.code == -32603


@pytest.mark.parametrize("mode", ["legacy", "auto"])
async def test_run_status_includes_json_text_for_text_only_clients(mode: str) -> None:
    # A missing run is a normal status, readable with or without structured content.
    options = ServeOptions()
    catalogue = build_catalogue(options, registries_config=RegistriesConfig(), allow_network=False)
    async with Client(build_server(catalogue, options), mode=mode) as client:
        result = await client.call_tool("conductor_run_status", {"run_id": "missing"})

    assert not result.is_error
    [text] = result.content
    assert isinstance(text, TextContent)
    assert json.loads(text.text) == result.structured_content
    assert result.structured_content["source"] == "not_found"


async def test_log_links_survive_transport_without_embedding_log_contents(tmp_path: Path) -> None:
    # A capture from a failed launch must stay a link, not synthesized JSON text.
    log = tmp_path / "conductor" / "conductor-example-early.bg.stderr.log"
    log.parent.mkdir(exist_ok=True)
    log.write_text("private log data", encoding="utf-8")
    options = ServeOptions(toolsets=("diagnose",))
    catalogue = build_catalogue(options, registries_config=RegistriesConfig(), allow_network=False)
    async with Client(build_server(catalogue, options), mode="legacy") as client:
        result = await client.call_tool("conductor_run_logs", {"run_id": "early"})

    assert not result.is_error
    [link] = result.content
    assert isinstance(link, ResourceLink)
    assert link.uri == log.resolve().as_uri()
    assert link.mime_type == "text/plain"
    assert result.structured_content["files"]["bg_stderr_log"]["size"] == log.stat().st_size
    assert "private log data" not in result.model_dump_json()
