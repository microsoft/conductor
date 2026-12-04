"""Tests for cache-only dispatch through ``resolve_and_fetch``."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from conductor.registry.cache import (
    CACHE_LAYOUT_VERSION,
    _readiness_marker_payload,
    _sentinel_path,
    _write_ref_pointer,
    resolve_and_fetch,
)
from conductor.registry.config import RegistryEntry, RegistryType
from conductor.registry.errors import RegistryError
from conductor.registry.resolver import ResolvedRef

_SHA = "a" * 40


def _warm_cache(home: Path) -> Path:
    workflow = home / "cache" / "registries" / "official" / _SHA[:12] / "flows" / "qa.yaml"
    workflow.parent.mkdir(parents=True)
    workflow.write_text("workflow:\n  name: qa\n", encoding="utf-8")
    metadata = home / "cache" / "registries" / "official" / "_meta" / _SHA[:12]
    metadata.mkdir(parents=True)
    (metadata / "source.json").write_text(
        json.dumps(
            {
                "cache_layout_version": CACHE_LAYOUT_VERSION,
                "registry_type": "github",
                "source": "acme/workflows",
                "full_sha": _SHA,
            }
        ),
        encoding="utf-8",
    )
    (metadata / "index.yaml").write_text(
        "workflows:\n  qa:\n    description: ''\n    path: flows/qa.yaml\n",
        encoding="utf-8",
    )
    sentinel = _sentinel_path("official", _SHA, "qa")
    sentinel.parent.mkdir(parents=True, exist_ok=True)
    sentinel.write_text(_readiness_marker_payload({}), encoding="utf-8")
    _write_ref_pointer("official", "main", _SHA)
    return workflow


def _resolved() -> ResolvedRef:
    return ResolvedRef(
        kind="registry",
        workflow="qa",
        registry_name="official",
        ref="main",
        registry_entry=RegistryEntry(type=RegistryType.github, source="acme/workflows"),
    )


def test_resolve_and_fetch_offline_uses_warm_pointer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Requirement: cache-only dispatch resolves a floating ref through its warm pointer.
    home = tmp_path / "home"
    monkeypatch.setenv("CONDUCTOR_HOME", str(home))
    expected = _warm_cache(home)

    assert resolve_and_fetch(_resolved(), allow_network=False) == expected


def test_resolve_and_fetch_offline_rejects_cold_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Requirement: a cold cache raises RegistryError instead of attempting network access.
    monkeypatch.setenv("CONDUCTOR_HOME", str(tmp_path / "home"))

    with pytest.raises(RegistryError, match="network access is not permitted"):
        resolve_and_fetch(_resolved(), allow_network=False)


# ---------------------------------------------------------------------------
# Declared requirements (issue #690)
# ---------------------------------------------------------------------------


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _warm_closure(home: Path, *, legacy_marker: bool = False) -> Path:
    """Warm a cache where ``qa`` requires ``shared``."""
    root = home / "cache" / "registries" / "official"
    workflow = root / _SHA[:12] / "flows" / "qa.yaml"
    _write(workflow, "workflow:\n  name: qa\n")
    _write(root / _SHA[:12] / "shared" / "lib.yaml", "workflow:\n  name: shared\n")
    _write(root / _SHA[:12] / "shared" / "pkg" / "__init__.py", "VALUE = 1\n")
    meta = root / "_meta" / _SHA[:12]
    _write(
        meta / "source.json",
        json.dumps(
            {
                "cache_layout_version": CACHE_LAYOUT_VERSION,
                "registry_type": "github",
                "source": "acme/workflows",
                "full_sha": _SHA,
            }
        ),
    )
    _write(
        meta / "index.yaml",
        "workflows:\n"
        "  qa:\n    description: ''\n    path: flows/qa.yaml\n    requires: [shared]\n"
        "  shared:\n    description: ''\n    path: shared/lib.yaml\n",
    )
    qa_marker = (
        json.dumps({"cache_layout_version": CACHE_LAYOUT_VERSION})
        if legacy_marker
        else _readiness_marker_payload({"shared": "shared/lib.yaml"})
    )
    _write(_sentinel_path("official", _SHA, "qa"), qa_marker)
    _write(_sentinel_path("official", _SHA, "shared"), _readiness_marker_payload({}))
    _write_ref_pointer("official", "main", _SHA)
    return workflow


def _snapshot(root: Path) -> dict[str, tuple[bytes, int]]:
    return {
        str(path.relative_to(root)): (path.read_bytes(), path.stat().st_mtime_ns)
        for path in sorted(root.rglob("*"))
        if path.is_file()
    }


def _disable_network(monkeypatch: pytest.MonkeyPatch) -> None:
    import conductor.registry.cache as cache_module
    import conductor.registry.github as github_module
    import conductor.registry.version_resolver as version_resolver_module

    def _boom(*args: object, **kwargs: object) -> None:
        raise AssertionError("network function called during offline resolution")

    for module in (github_module, cache_module, version_resolver_module):
        for name in (
            "fetch_file",
            "fetch_file_text",
            "get_default_branch",
            "resolve_ref_to_sha",
            "list_files_recursive",
            "parse_github_source",
            "load_index",
        ):
            if hasattr(module, name):
                monkeypatch.setattr(module, name, _boom)


def test_complete_closure_resolves_offline(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Requirement: a complete dependency closure needs no network access.
    home = tmp_path / "home"
    monkeypatch.setenv("CONDUCTOR_HOME", str(home))
    expected = _warm_closure(home)
    _disable_network(monkeypatch)

    assert resolve_and_fetch(_resolved(), allow_network=False) == expected
    file_ref = ResolvedRef(kind="file", path=expected)
    assert resolve_and_fetch(file_ref, allow_network=False) == expected


@pytest.mark.parametrize("damage", ["legacy-marker", "missing-dependency", "dependency-marker"])
@pytest.mark.parametrize("kind", ["registry", "file"])
def test_incomplete_closure_fails_offline_without_mutation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, damage: str, kind: str
) -> None:
    # Requirement: offline callers never refill or mutate an incomplete snapshot.
    home = tmp_path / "home"
    monkeypatch.setenv("CONDUCTOR_HOME", str(home))
    workflow = _warm_closure(home, legacy_marker=damage == "legacy-marker")
    root = home / "cache" / "registries" / "official"
    if damage == "missing-dependency":
        (root / _SHA[:12] / "shared" / "lib.yaml").unlink()
    elif damage == "dependency-marker":
        _sentinel_path("official", _SHA, "shared").unlink()
    _disable_network(monkeypatch)
    before = _snapshot(home)

    resolved = _resolved() if kind == "registry" else ResolvedRef(kind="file", path=workflow)
    with pytest.raises(RegistryError, match="network access is not permitted"):
        resolve_and_fetch(resolved, allow_network=False)
    assert _snapshot(home) == before
