"""Regression tests for the MCP SDK range and the wire contract it protects."""

from __future__ import annotations

import tomllib
from pathlib import Path

from packaging.requirements import Requirement
from packaging.version import Version

_PYPROJECT_PATH = Path(__file__).resolve().parents[2] / "pyproject.toml"


def _mcp_requirement() -> Requirement:
    """Return the parsed `mcp` requirement declared in `pyproject.toml`."""
    data = tomllib.loads(_PYPROJECT_PATH.read_text())
    dependencies = data["project"]["dependencies"]
    for dep in dependencies:
        req = Requirement(dep)
        if req.name == "mcp":
            return req
    raise AssertionError("mcp is not declared in [project].dependencies")


def test_tool_schema_keeps_its_wire_name() -> None:
    # Clients read snake_case in Python, but existing peers send and expect inputSchema.
    from mcp.types import Tool

    tool = Tool.model_validate({"name": "example", "inputSchema": {"type": "object"}})
    assert tool.input_schema == {"type": "object"}
    assert tool.model_dump(by_alias=True)["inputSchema"] == {"type": "object"}


def test_tool_error_keeps_its_wire_name() -> None:
    # A peer's non-default error flag must survive deserialization and forwarding.
    from mcp.types import CallToolResult

    result = CallToolResult.model_validate({"content": [], "isError": True})
    assert result.is_error is True
    assert result.model_dump(by_alias=True)["isError"] is True


def test_mcp_server_tool_registration() -> None:
    # The stdio test peers rely on the high-level server's tool decorator.
    from mcp.server import MCPServer

    assert callable(MCPServer("peer").tool)


def test_mcp_server_lowlevel_server_imports() -> None:
    # The CLI uses the low-level server to expose a fixed catalogue.
    from mcp.server.lowlevel import Server

    assert callable(Server("conductor").run)


def test_pyproject_declares_mcp_lower_bound() -> None:
    # Keep the tested floor for the v2 client and server APIs.
    req = _mcp_requirement()
    assert Version("2.4.0") in req.specifier
    assert Version("2.3.0") not in req.specifier
    assert Version("1.30.0") not in req.specifier


def test_pyproject_mcp_bound_excludes_next_major() -> None:
    # A lock refresh must not silently switch either side to a new major SDK.
    req = _mcp_requirement()
    assert Version("3.0.0") not in req.specifier
    assert Version("3.5.0") not in req.specifier
