"""Requirement readiness for an already-present registry child workflow."""

from pathlib import Path
from unittest.mock import patch

import pytest

from conductor.bundle.collector import collect_bundle
from conductor.bundle.errors import BundleUnfetchedError
from conductor.registry.cache import resolve_and_fetch
from conductor.registry.errors import RegistryError
from conductor.registry.resolver import resolve_ref
from tests.test_registry.test_integration import _make_github_http_get


@pytest.mark.parametrize("allow_network", [False, True])
@pytest.mark.parametrize("shared_reference", ["assets", "file"])
def test_existing_child_requires_readiness_before_loading(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    allow_network: bool,
    shared_reference: str,
) -> None:
    sha = "b" * 40
    monkeypatch.setenv("CONDUCTOR_HOME", str(tmp_path / "home"))
    monkeypatch.setattr("conductor.registry.github._get_auth_token", lambda: None)
    bundle = "  bundle: {assets: ['../../lib/shared/data.txt']}\n"
    prompt = "inline"
    if shared_reference == "file":
        bundle = ""
        prompt = "!file ../../lib/shared/data.txt"
    files = {
        "index.yaml": (
            b"workflows:\n"
            b"  parent:\n    path: flows/main/workflow.yaml\n"
            b"  child:\n    path: flows/main/child.yaml\n    requires: [shared]\n"
            b"  shared:\n    path: lib/shared/workflow.yaml\n"
        ),
        "flows/main/workflow.yaml": (
            b"workflow: {name: parent, entry_point: child}\n"
            b"agents:\n  - name: child\n    type: workflow\n"
            b"    workflow: ./child.yaml\n    routes: [{to: '$end'}]\n"
        ),
        "flows/main/child.yaml": (
            f"workflow:\n  name: child\n  entry_point: agent\n{bundle}"
            f"agents:\n  - name: agent\n    prompt: {prompt}\n    routes: [{{to: '$end'}}]\n"
        ).encode(),
        "lib/shared/workflow.yaml": b"workflow: {name: shared}\n",
        "lib/shared/data.txt": b"shared bytes",
    }
    get, downloaded = _make_github_http_get(
        owner="acme", repo="flows", sha=sha, default_branch="main", files=files
    )
    with patch("conductor.registry.github.httpx.get", side_effect=get):
        root = resolve_and_fetch(resolve_ref("parent@acme/flows"))
    assert (root.parent / "child.yaml").is_file()
    assert "lib/shared/data.txt" not in downloaded
    before = {path: path.read_bytes() for path in (tmp_path / "home").rglob("*") if path.is_file()}

    def offline(*args: object, **kwargs: object) -> object:
        pytest.fail("Offline collection attempted network access")

    with patch(
        "conductor.registry.github.httpx.get", side_effect=get if allow_network else offline
    ):
        if not allow_network:
            with pytest.raises(BundleUnfetchedError, match="child.yaml.*not available") as error:
                collect_bundle(
                    root, environment=None, allow_network=False, on_warning=lambda _: None
                )
            assert "network access is not permitted" in str(error.value)
            assert isinstance(error.value.__cause__, RegistryError)
            assert before == {
                path: path.read_bytes() for path in (tmp_path / "home").rglob("*") if path.is_file()
            }
            return
        collected = collect_bundle(
            root, environment=None, allow_network=True, on_warning=lambda _: None
        )

    logical = f"tree/registry/_adhoc/acme/flows/{sha[:12]}/lib/shared/data.txt"
    assert collected.files[logical] == b"shared bytes"
    assert "lib/shared/data.txt" in downloaded
