"""CLI acquisition of static sub-workflows before offline bundle preparation."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from typer.testing import CliRunner

from conductor.bundle.collector import MAX_SUBWORKFLOW_DEPTH
from conductor.cli.app import app
from conductor.engine.execution_resolution import BACKEND_FACTORIES
from conductor.execution import CommandResult, WorkspaceLease
from conductor.registry.cache import resolve_and_fetch
from conductor.registry.resolver import resolve_ref
from tests.test_cli.test_resume_command import _write_checkpoint
from tests.test_execution.test_engine_integration import RecordingBackend
from tests.test_registry.test_integration import _make_github_http_get


@pytest.mark.parametrize("command", ["run", "resume"])
@pytest.mark.parametrize("shared_reference", ["assets", "file"])
@pytest.mark.parametrize("for_each", [False, True])
def test_cold_registry_child_is_prepared_before_bundle_publication(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    command: str,
    shared_reference: str,
    for_each: bool,
) -> None:
    sha = "a" * 40
    home = tmp_path / "home"
    monkeypatch.setenv("CONDUCTOR_HOME", str(home))
    monkeypatch.setattr("conductor.registry.github._get_auth_token", lambda: None)
    backend = RecordingBackend()
    backend.lease = WorkspaceLease("test", "docker", "test")
    backend.command_result = CommandResult(outcome="completed", stdout="{}", exit_code=0)
    monkeypatch.setitem(BACKEND_FACTORIES, "docker", lambda: backend)
    environment = tmp_path / "environment.yaml"
    environment.write_text(
        "default: local\nprofiles:\n"
        "  local: {backend: local}\n"
        "  docker: {backend: docker, docker: {image: 'test:latest'}}\n",
        encoding="utf-8",
    )
    child_command = (
        "!file ../../lib/shared/command.txt"
        if shared_reference == "file"
        else json.dumps(sys.executable)
    )
    bundle = (
        "  bundle: {assets: ['../../lib/shared/data.txt']}\n"
        if shared_reference == "assets"
        else ""
    )
    shared_path = f"lib/shared/{'command.txt' if shared_reference == 'file' else 'data.txt'}"
    shared_contents = sys.executable.encode() if shared_reference == "file" else b"shared asset"
    files = {
        "index.yaml": (
            b"workflows:\n"
            b"  parent:\n    path: flows/main/workflow.yaml\n"
            b"  child:\n    path: flows/main/child.yaml\n    requires: [shared]\n"
            b"  shared:\n    path: lib/shared/workflow.yaml\n"
        ),
        "flows/main/child.yaml": (
            "workflow:\n  name: child\n  entry_point: script\n"
            f"{bundle}"
            "agents:\n  - name: script\n    type: script\n"
            f"    command: {child_command}\n"
            "    execution: {profile: docker}\n"
            "    args: ['-c', 'print(\"{}\")']\n"
            "    routes: [{to: '$end'}]\n"
        ).encode(),
        "lib/shared/workflow.yaml": b"workflow: {name: shared}\n",
        shared_path: shared_contents,
    }
    files["flows/main/bridge.yaml"] = (
        b"workflow: {name: bridge, entry_point: child}\n"
        b"agents:\n"
        b"  - name: child\n    type: workflow\n"
        b"    workflow: ./child.yaml\n    routes: [{to: '$end'}]\n"
    )
    body = (
        "agents:\n"
        "  - name: seed\n    type: set\n    value: \"{{ {'items': [1]} }}\"\n"
        "    routes: [{to: call}]\n"
        "for_each:\n  - name: call\n    type: for_each\n"
        "    source: seed.output.items\n    as: item\n"
        "    agent: {name: nested, type: workflow, workflow: ./bridge.yaml}\n"
        "    routes: [{to: '$end'}]\n"
        if for_each
        else "agents:\n"
        "  - name: call\n    type: workflow\n"
        "    workflow: ./bridge.yaml\n    routes: [{to: '$end'}]\n"
    )
    entry_point = "seed" if for_each else "call"
    files["flows/main/workflow.yaml"] = (
        f"workflow: {{name: root, entry_point: {entry_point}}}\n" + body
    ).encode()
    get, downloaded = _make_github_http_get(
        owner="acme", repo="flows", sha=sha, default_branch="main", files=files
    )
    assert not (home / "cache" / "registries").exists()

    with patch("conductor.registry.github.httpx.get", side_effect=get) as transport:
        args = ["run", "parent@acme/flows", "--no-interactive"]
        if command == "resume":
            root = resolve_and_fetch(resolve_ref("parent@acme/flows"))
            assert (root.parent / "child.yaml").is_file()
            assert shared_path not in downloaded
            checkpoint = _write_checkpoint(tmp_path, root, current_agent=entry_point)
            args = ["resume", "--from", str(checkpoint), "--no-interactive"]
        args.extend(["--environment", str(environment)])
        result = CliRunner().invoke(app, args)

    assert result.exit_code == 0, result.output
    assert sum(call.args[0].endswith("/commits/main") for call in transport.call_args_list) == 1
    assert shared_path in downloaded
    assert backend.run_calls
    published = list((home / "cache" / "bundles").glob("**/bundle.json"))
    assert published
    logical = f"tree/registry/_adhoc/acme/flows/{sha[:12]}/{shared_path}"
    assert any(
        (manifest.parent / logical).read_bytes() == shared_contents for manifest in published
    )


@pytest.mark.parametrize("command", ["run", "resume"])
@pytest.mark.parametrize("failure", ["cycle", "depth"])
def test_child_source_preparation_refuses_invalid_graph_before_providers(
    tmp_path: Path, command: str, failure: str
) -> None:
    count = 2 if failure == "cycle" else MAX_SUBWORKFLOW_DEPTH + 2
    for index in range(count):
        child = (index + 1) % count
        if failure == "depth" and index == count - 1:
            (tmp_path / f"{index}.yaml").write_text(
                "workflow: {name: leaf, entry_point: done}\n"
                "agents: [{name: done, type: set, value: ok, routes: [{to: '$end'}]}]\n",
                encoding="utf-8",
            )
            continue
        (tmp_path / f"{index}.yaml").write_text(
            "workflow: {name: nested, entry_point: call}\n"
            "agents:\n  - name: call\n    type: workflow\n"
            f"    workflow: ./{child}.yaml\n    routes: [{{to: '$end'}}]\n",
            encoding="utf-8",
        )
    root = tmp_path / "0.yaml"
    args = ["run", str(root), "--no-interactive"]
    if command == "resume":
        checkpoint = _write_checkpoint(tmp_path, root, current_agent="call")
        args = ["resume", "--from", str(checkpoint), "--no-interactive"]
    providers = MagicMock(side_effect=AssertionError("providers must not start"))

    with patch("conductor.cli.run.ProviderRegistry", providers):
        result = CliRunner().invoke(app, args)

    assert result.exit_code == 1
    assert ("Circular sub-workflow" if failure == "cycle" else "depth cap") in result.output
    providers.assert_not_called()


def test_child_source_preparation_accepts_depth_limit(tmp_path: Path) -> None:
    from conductor.cli.run import _prepare_subworkflow_sources
    from conductor.config.loader import load_config

    leaf = tmp_path / f"{MAX_SUBWORKFLOW_DEPTH}.yaml"
    leaf.write_text(
        "workflow: {name: leaf, entry_point: done}\n"
        "agents: [{name: done, type: set, value: ok, routes: [{to: '$end'}]}]\n",
        encoding="utf-8",
    )
    for index in range(MAX_SUBWORKFLOW_DEPTH):
        (tmp_path / f"{index}.yaml").write_text(
            "workflow: {name: nested, entry_point: call}\n"
            "agents:\n  - name: call\n    type: workflow\n"
            f"    workflow: ./{index + 1}.yaml\n    routes: [{{to: '$end'}}]\n",
            encoding="utf-8",
        )
    root = tmp_path / "0.yaml"

    _prepare_subworkflow_sources(load_config(root), root)
