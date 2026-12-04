"""Tests for the registry cache layer."""

from __future__ import annotations

import errno
import json
import os
import subprocess
import sys
import textwrap
import time
from collections.abc import Iterator
from pathlib import Path
from unittest.mock import Mock, patch

import pytest

from conductor.registry.cache import (
    CACHE_LAYOUT_VERSION,
    ParsedToolInfo,
    _cache_write_lock,
    _is_workflow_ready,
    _read_readiness_marker,
    _readiness_marker_payload,
    _ref_slug,
    _safe_repo_path,
    _sentinel_path,
    _write_readiness_marker,
    _write_ref_pointer,
    auto_fetch_relative_workflow,
    ensure_cached_workflow,
    fetch_workflow,
    find_registry_cache_location,
    get_cache_base,
    get_cached_workflow_path,
    load_parsed_tools,
    prune_temp_dirs,
    save_parsed_tools,
)
from conductor.registry.config import RegistryEntry, RegistryType
from conductor.registry.errors import RegistryError
from conductor.registry.index import RegistryIndex, WorkflowInfo

# A canned 40-char hex SHA used throughout these tests.
_FAKE_SHA = "a" * 40
_FAKE_SHA2 = "b" * 40
_SHA_DIR = _FAKE_SHA[:12]
_SHA_DIR2 = _FAKE_SHA2[:12]


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _setup_conductor_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Point CONDUCTOR_HOME at a temp directory and return its path."""
    home = tmp_path / "conductor_home"
    home.mkdir()
    monkeypatch.setenv("CONDUCTOR_HOME", str(home))
    return home


def _create_path_registry(tmp_path: Path) -> Path:
    """Create a minimal local path registry with one workflow and a sibling.

    Layout::

        tmp_path/my-registry/
            index.yaml
            workflows/
                qa-bot.yaml
                prompt.txt
    """
    registry_dir = tmp_path / "my-registry"
    wf_dir = registry_dir / "workflows"
    wf_dir.mkdir(parents=True)

    (registry_dir / "index.yaml").write_text(
        textwrap.dedent("""\
            workflows:
              qa-bot:
                description: "Simple Q&A"
                path: workflows/qa-bot.yaml
        """),
        encoding="utf-8",
    )
    (wf_dir / "qa-bot.yaml").write_text("name: qa-bot\nagents: []\n", encoding="utf-8")
    (wf_dir / "prompt.txt").write_text("You are a helpful assistant.\n", encoding="utf-8")
    return registry_dir


def _make_index() -> RegistryIndex:
    """Default index used in most GitHub-fetch tests."""
    return RegistryIndex(
        workflows={
            "qa-bot": WorkflowInfo(
                description="Simple Q&A",
                path="workflows/qa-bot.yaml",
            ),
        }
    )


def _write_workflow_into_staging(dest_dir: Path, repo_path: str = "workflows/qa-bot.yaml") -> None:
    """Mimic _fetch_github writing a workflow file into a staging dir.

    Preserves the workflow's repo parent directory inside ``dest_dir``.
    """
    target = dest_dir / repo_path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(b"name: qa-bot\nagents: []\n")


def _pre_populate_cache(
    home: Path,
    *,
    registry_name: str,
    workflow_name: str,
    sha: str,
    workflow_repo_path: str,
    registry_source: str,
    registry_type: str = "github",
    workflow_content: bytes = b"name: qa-bot\n",
) -> Path:
    """Populate the cache for a workflow as if it had been fully fetched.

    Writes the workflow file at the mirrored repo path, the source.json
    metadata, the cached index, and the per-workflow readiness sentinel.

    Returns the absolute path to the cached workflow file.
    """
    base = home / "cache" / "registries"

    # Mirrored workflow file
    sha_root = base / registry_name / sha[:12]
    workflow_path = sha_root / workflow_repo_path
    workflow_path.parent.mkdir(parents=True, exist_ok=True)
    workflow_path.write_bytes(workflow_content)

    # Metadata directory
    meta_dir = base / registry_name / "_meta" / sha[:12]
    meta_dir.mkdir(parents=True, exist_ok=True)

    (meta_dir / "source.json").write_text(
        json.dumps(
            {
                "cache_layout_version": CACHE_LAYOUT_VERSION,
                "registry_type": registry_type,
                "source": registry_source,
                "full_sha": sha,
            },
            sort_keys=True,
            indent=2,
        ),
        encoding="utf-8",
    )

    (meta_dir / "index.yaml").write_text(
        textwrap.dedent(f"""\
            workflows:
              {workflow_name}:
                description: ""
                path: {workflow_repo_path}
            """),
        encoding="utf-8",
    )

    sentinel = _sentinel_path(registry_name, sha, workflow_name)
    sentinel.parent.mkdir(parents=True, exist_ok=True)
    sentinel.write_text(_readiness_marker_payload({}), encoding="utf-8")

    return workflow_path


# ---------------------------------------------------------------------------
# get_cache_base
# ---------------------------------------------------------------------------


class TestGetCacheBase:
    def test_default_path(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("CONDUCTOR_HOME", raising=False)
        result = get_cache_base()
        assert result == Path.home() / ".conductor" / "cache" / "registries"

    def test_conductor_home_override(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        home = tmp_path / "custom"
        monkeypatch.setenv("CONDUCTOR_HOME", str(home))
        result = get_cache_base()
        assert result == home / "cache" / "registries"


# ---------------------------------------------------------------------------
# _safe_repo_path
# ---------------------------------------------------------------------------


class TestSafeRepoPath:
    @pytest.mark.parametrize(
        "path",
        ["workflows/foo.yaml", "foo.yaml", "a/b/c/d.yaml", "deep/nested/file.yml"],
    )
    def test_accepts_safe_paths(self, path: str) -> None:
        result = _safe_repo_path(path)
        assert str(result) == path

    @pytest.mark.parametrize(
        "path",
        [
            "../escape.yaml",
            "../../etc/passwd",
            "ok/../escape.yaml",
            "ok/../../escape.yaml",
        ],
    )
    def test_rejects_dotdot(self, path: str) -> None:
        with pytest.raises(RegistryError, match="must not contain '..'"):
            _safe_repo_path(path)

    @pytest.mark.parametrize(
        "path",
        ["/abs/path.yaml", "\\abs\\path.yaml", "C:/Win/path.yaml", "Z:\\Win\\path.yaml"],
    )
    def test_rejects_absolute(self, path: str) -> None:
        with pytest.raises(RegistryError, match="absolute"):
            _safe_repo_path(path)

    @pytest.mark.parametrize("path", ["", ".", "./"])
    def test_rejects_empty(self, path: str) -> None:
        with pytest.raises(RegistryError, match="empty"):
            _safe_repo_path(path)

    def test_rejects_nul_byte(self) -> None:
        with pytest.raises(RegistryError, match="NUL byte"):
            _safe_repo_path("ok\x00/file.yaml")


# ---------------------------------------------------------------------------
# get_cached_workflow_path
# ---------------------------------------------------------------------------


class TestGetCachedWorkflowPath:
    def test_returns_none_when_not_cached(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _setup_conductor_home(tmp_path, monkeypatch)
        result = get_cached_workflow_path("myregistry", "qa-bot", _FAKE_SHA)
        assert result is None

    def test_returns_path_when_fully_cached(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        home = _setup_conductor_home(tmp_path, monkeypatch)
        wf_path = _pre_populate_cache(
            home,
            registry_name="myregistry",
            workflow_name="qa-bot",
            sha=_FAKE_SHA,
            workflow_repo_path="workflows/qa-bot.yaml",
            registry_source="myorg/workflows",
        )

        result = get_cached_workflow_path("myregistry", "qa-bot", _FAKE_SHA)
        assert result == wf_path

    def test_returns_none_without_sentinel(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Even with the workflow file present, no sentinel == cache miss."""
        home = _setup_conductor_home(tmp_path, monkeypatch)
        # Write the workflow file but skip the sentinel.
        sha_root = home / "cache" / "registries" / "myregistry" / _SHA_DIR
        wf_dir = sha_root / "workflows"
        wf_dir.mkdir(parents=True)
        (wf_dir / "qa-bot.yaml").write_bytes(b"name: qa-bot\n")
        # Index is also present, but no sentinel.
        meta_dir = home / "cache" / "registries" / "myregistry" / "_meta" / _SHA_DIR
        meta_dir.mkdir(parents=True)
        (meta_dir / "index.yaml").write_text(
            "workflows:\n  qa-bot:\n    description: ''\n    path: workflows/qa-bot.yaml\n"
        )

        result = get_cached_workflow_path("myregistry", "qa-bot", _FAKE_SHA)
        assert result is None

    def test_returns_none_when_sentinel_present_but_file_missing(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """If the sentinel exists but the workflow YAML doesn't, treat as miss."""
        home = _setup_conductor_home(tmp_path, monkeypatch)
        meta_dir = home / "cache" / "registries" / "myregistry" / "_meta" / _SHA_DIR
        meta_dir.mkdir(parents=True)
        sentinel = _sentinel_path("myregistry", _FAKE_SHA, "qa-bot")
        sentinel.parent.mkdir(parents=True, exist_ok=True)
        sentinel.write_text(_readiness_marker_payload({}))
        (meta_dir / "index.yaml").write_text(
            "workflows:\n  qa-bot:\n    description: ''\n    path: workflows/qa-bot.yaml\n"
        )
        # No workflow file under sha_root.

        result = get_cached_workflow_path("myregistry", "qa-bot", _FAKE_SHA)
        assert result is None

    def test_returns_none_for_empty_legacy_marker(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A pre-v4 empty marker (mere presence meant "ready") is now a miss."""
        home = _setup_conductor_home(tmp_path, monkeypatch)
        sha_root = home / "cache" / "registries" / "myregistry" / _SHA_DIR
        wf_dir = sha_root / "workflows"
        wf_dir.mkdir(parents=True)
        (wf_dir / "qa-bot.yaml").write_bytes(b"name: qa-bot\n")
        meta_dir = home / "cache" / "registries" / "myregistry" / "_meta" / _SHA_DIR
        meta_dir.mkdir(parents=True)
        sentinel = _sentinel_path("myregistry", _FAKE_SHA, "qa-bot")
        sentinel.parent.mkdir(parents=True, exist_ok=True)
        sentinel.write_text("")  # legacy empty marker
        (meta_dir / "index.yaml").write_text(
            "workflows:\n  qa-bot:\n    description: ''\n    path: workflows/qa-bot.yaml\n"
        )

        result = get_cached_workflow_path("myregistry", "qa-bot", _FAKE_SHA)
        assert result is None

    def test_returns_none_for_mismatched_version_marker(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A marker naming an older/newer cache_layout_version is a miss."""
        home = _setup_conductor_home(tmp_path, monkeypatch)
        sha_root = home / "cache" / "registries" / "myregistry" / _SHA_DIR
        wf_dir = sha_root / "workflows"
        wf_dir.mkdir(parents=True)
        (wf_dir / "qa-bot.yaml").write_bytes(b"name: qa-bot\n")
        meta_dir = home / "cache" / "registries" / "myregistry" / "_meta" / _SHA_DIR
        meta_dir.mkdir(parents=True)
        sentinel = _sentinel_path("myregistry", _FAKE_SHA, "qa-bot")
        sentinel.parent.mkdir(parents=True, exist_ok=True)
        sentinel.write_text(json.dumps({"cache_layout_version": CACHE_LAYOUT_VERSION - 1}))
        (meta_dir / "index.yaml").write_text(
            "workflows:\n  qa-bot:\n    description: ''\n    path: workflows/qa-bot.yaml\n"
        )

        result = get_cached_workflow_path("myregistry", "qa-bot", _FAKE_SHA)
        assert result is None

    def test_uses_first_12_chars_of_sha(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Cache directory name is sha[:12]; full SHA is accepted for lookup."""
        home = _setup_conductor_home(tmp_path, monkeypatch)
        sha = "0123456789abcdef" * 2 + "01234567"  # 40 chars
        wf_path = _pre_populate_cache(
            home,
            registry_name="myregistry",
            workflow_name="qa-bot",
            sha=sha,
            workflow_repo_path="qa-bot.yaml",
            registry_source="myorg/workflows",
        )

        result = get_cached_workflow_path("myregistry", "qa-bot", sha)
        assert result == wf_path
        assert sha[:12] in str(result)

    def test_explicit_repo_path_skips_index_lookup(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Passing workflow_repo_path explicitly avoids loading the cached index."""
        home = _setup_conductor_home(tmp_path, monkeypatch)
        meta_dir = home / "cache" / "registries" / "myregistry" / "_meta" / _SHA_DIR
        meta_dir.mkdir(parents=True)
        sentinel = _sentinel_path("myregistry", _FAKE_SHA, "qa-bot")
        sentinel.parent.mkdir(parents=True, exist_ok=True)
        sentinel.write_text(_readiness_marker_payload({}))
        # No index.yaml on disk — should still work because we pass the path.

        sha_root = home / "cache" / "registries" / "myregistry" / _SHA_DIR
        wf = sha_root / "custom" / "qa-bot.yaml"
        wf.parent.mkdir(parents=True)
        wf.write_bytes(b"x")

        result = get_cached_workflow_path(
            "myregistry", "qa-bot", _FAKE_SHA, workflow_repo_path="custom/qa-bot.yaml"
        )
        assert result == wf


# ---------------------------------------------------------------------------
# fetch_workflow — path registry
# ---------------------------------------------------------------------------


class TestFetchWorkflowPath:
    @patch("conductor.registry.cache.load_index")
    def test_returns_source_path_directly(
        self, mock_load_index: object, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Path registries return the source file directly (no caching)."""
        _setup_conductor_home(tmp_path, monkeypatch)
        registry_dir = _create_path_registry(tmp_path)
        mock_load_index.return_value = _make_index()  # type: ignore[union-attr]

        entry = RegistryEntry(type=RegistryType.path, source=str(registry_dir))
        result = fetch_workflow("local", entry, "qa-bot")

        assert result.exists()
        assert result.name == "qa-bot.yaml"
        # Should point to the source directory, not the cache
        assert str(result).startswith(str(registry_dir))

    @patch("conductor.registry.cache.load_index")
    def test_no_ref_returns_source(
        self, mock_load_index: object, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Path registries with ref=None succeed and return the source file."""
        _setup_conductor_home(tmp_path, monkeypatch)
        registry_dir = _create_path_registry(tmp_path)
        mock_load_index.return_value = _make_index()  # type: ignore[union-attr]

        entry = RegistryEntry(type=RegistryType.path, source=str(registry_dir))
        result = fetch_workflow("local", entry, "qa-bot", ref=None)
        assert result.exists()

    @patch("conductor.registry.cache.load_index")
    def test_path_registry_with_ref_raises(
        self, mock_load_index: object, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Path registries reject any non-empty ref."""
        _setup_conductor_home(tmp_path, monkeypatch)
        registry_dir = _create_path_registry(tmp_path)
        mock_load_index.return_value = _make_index()  # type: ignore[union-attr]

        entry = RegistryEntry(type=RegistryType.path, source=str(registry_dir))
        with pytest.raises(RegistryError, match="Path registries do not support refs"):
            fetch_workflow("local", entry, "qa-bot", ref="v1.0.0")

    @patch("conductor.registry.cache.load_index")
    def test_edits_reflected_immediately(
        self, mock_load_index: object, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Changes to the source file are visible without cache refresh."""
        _setup_conductor_home(tmp_path, monkeypatch)
        registry_dir = _create_path_registry(tmp_path)
        mock_load_index.return_value = _make_index()  # type: ignore[union-attr]

        entry = RegistryEntry(type=RegistryType.path, source=str(registry_dir))
        result = fetch_workflow("local", entry, "qa-bot")

        original = result.read_text()
        result.write_text(original + "\n# edited")

        result2 = fetch_workflow("local", entry, "qa-bot")
        assert "# edited" in result2.read_text()

    @patch("conductor.registry.cache.load_index")
    def test_missing_workflow_raises(
        self, mock_load_index: object, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _setup_conductor_home(tmp_path, monkeypatch)
        mock_load_index.return_value = RegistryIndex(workflows={})  # type: ignore[union-attr]

        entry = RegistryEntry(type=RegistryType.path, source=str(tmp_path))
        with pytest.raises(RegistryError, match="not found"):
            fetch_workflow("local", entry, "nonexistent")

    @patch("conductor.registry.cache.load_index")
    def test_missing_source_file_raises(
        self, mock_load_index: object, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _setup_conductor_home(tmp_path, monkeypatch)
        mock_load_index.return_value = _make_index()  # type: ignore[union-attr]

        empty_registry = tmp_path / "empty-registry"
        empty_registry.mkdir()
        entry = RegistryEntry(type=RegistryType.path, source=str(empty_registry))

        with pytest.raises(RegistryError, match="not found"):
            fetch_workflow("local", entry, "qa-bot")

    @patch("conductor.registry.cache.load_index")
    def test_path_registry_rejects_unsafe_workflow_path(
        self, mock_load_index: object, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """An index with an unsafe path (e.g. ../escape.yaml) is rejected."""
        _setup_conductor_home(tmp_path, monkeypatch)
        bad_index = RegistryIndex(
            workflows={
                "evil": WorkflowInfo(description="", path="../escape.yaml"),
            }
        )
        mock_load_index.return_value = bad_index  # type: ignore[union-attr]

        entry = RegistryEntry(type=RegistryType.path, source=str(tmp_path))
        with pytest.raises(RegistryError, match=r"\.\.|absolute"):
            fetch_workflow("local", entry, "evil")


# ---------------------------------------------------------------------------
# fetch_workflow — GitHub registry
# ---------------------------------------------------------------------------


class TestFetchWorkflowGitHub:
    @patch("conductor.registry.cache._fetch_github")
    @patch("conductor.registry.cache.load_index")
    @patch("conductor.registry.cache.materialize_to_sha")
    @patch("conductor.registry.cache.resolve_ref")
    def test_fetches_from_github(
        self,
        mock_resolve_ref: object,
        mock_materialize: object,
        mock_load_index: object,
        mock_fetch_github: object,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Happy path: ref → SHA → cache miss → fetch → file present at mirrored path."""
        home = _setup_conductor_home(tmp_path, monkeypatch)
        mock_resolve_ref.return_value = "v1.0.0"  # type: ignore[union-attr]
        mock_materialize.return_value = _FAKE_SHA  # type: ignore[union-attr]
        mock_load_index.return_value = _make_index()  # type: ignore[union-attr]
        mock_fetch_github.side_effect = (  # type: ignore[union-attr]
            lambda entry, path, sha, dest_dir: _write_workflow_into_staging(dest_dir, path)
        )

        entry = RegistryEntry(type=RegistryType.github, source="myorg/workflows")
        result = fetch_workflow("official", entry, "qa-bot", ref="v1.0.0")

        assert result.exists()
        assert result.name == "qa-bot.yaml"
        # Mirrored repo path inside per-SHA root
        expected = (
            home / "cache" / "registries" / "official" / _SHA_DIR / "workflows" / "qa-bot.yaml"
        )
        assert result == expected

        # Sentinel was written
        sentinel = _sentinel_path("official", _FAKE_SHA, "qa-bot")
        assert sentinel.is_file()

        # Source metadata was written and matches
        meta_path = home / "cache" / "registries" / "official" / "_meta" / _SHA_DIR / "source.json"
        assert meta_path.is_file()
        meta = json.loads(meta_path.read_text())
        assert meta["full_sha"] == _FAKE_SHA
        assert meta["source"] == "myorg/workflows"
        assert meta["registry_type"] == "github"
        assert meta["cache_layout_version"] == CACHE_LAYOUT_VERSION

        # Cached index was persisted
        cached_index = (
            home / "cache" / "registries" / "official" / "_meta" / _SHA_DIR / "index.yaml"
        )
        assert cached_index.is_file()

        # load_index pinned to the SHA
        mock_load_index.assert_called_once()  # type: ignore[union-attr]
        call_kwargs = mock_load_index.call_args.kwargs  # type: ignore[union-attr]
        assert call_kwargs.get("ref") == _FAKE_SHA

        # _fetch_github called with the SHA (not the ref name)
        mock_fetch_github.assert_called_once()  # type: ignore[union-attr]
        args = mock_fetch_github.call_args.args  # type: ignore[union-attr]
        assert args[2] == _FAKE_SHA  # sha positional arg

    @patch("conductor.registry.cache._fetch_github")
    @patch("conductor.registry.cache.load_index")
    @patch("conductor.registry.cache.materialize_to_sha")
    @patch("conductor.registry.cache.resolve_ref")
    def test_cache_hit_skips_fetch(
        self,
        mock_resolve_ref: object,
        mock_materialize: object,
        mock_load_index: object,
        mock_fetch_github: object,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """When sentinel + file are present, skip the fetch and the index load."""
        home = _setup_conductor_home(tmp_path, monkeypatch)
        mock_resolve_ref.return_value = "v1.0.0"  # type: ignore[union-attr]
        mock_materialize.return_value = _FAKE_SHA  # type: ignore[union-attr]

        wf_path = _pre_populate_cache(
            home,
            registry_name="official",
            workflow_name="qa-bot",
            sha=_FAKE_SHA,
            workflow_repo_path="workflows/qa-bot.yaml",
            registry_source="myorg/workflows",
        )

        entry = RegistryEntry(type=RegistryType.github, source="myorg/workflows")
        result = fetch_workflow("official", entry, "qa-bot", ref="v1.0.0")

        assert result == wf_path
        mock_fetch_github.assert_not_called()  # type: ignore[union-attr]
        mock_load_index.assert_not_called()  # type: ignore[union-attr]

    @patch("conductor.registry.cache._fetch_github")
    @patch("conductor.registry.cache.load_index")
    @patch("conductor.registry.cache.materialize_to_sha")
    @patch("conductor.registry.cache.resolve_ref")
    def test_stale_metadata_triggers_refetch(
        self,
        mock_resolve_ref: object,
        mock_materialize: object,
        mock_load_index: object,
        mock_fetch_github: object,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """If source.json doesn't match (e.g. wrong source), re-fetch and rewrite."""
        home = _setup_conductor_home(tmp_path, monkeypatch)
        mock_resolve_ref.return_value = "v1.0.0"  # type: ignore[union-attr]
        mock_materialize.return_value = _FAKE_SHA  # type: ignore[union-attr]
        mock_load_index.return_value = _make_index()  # type: ignore[union-attr]
        mock_fetch_github.side_effect = (  # type: ignore[union-attr]
            lambda entry, path, sha, dest_dir: _write_workflow_into_staging(dest_dir, path)
        )

        # Pre-populate with a DIFFERENT registry source so metadata mismatch triggers re-fetch.
        _pre_populate_cache(
            home,
            registry_name="official",
            workflow_name="qa-bot",
            sha=_FAKE_SHA,
            workflow_repo_path="workflows/qa-bot.yaml",
            registry_source="someone-else/workflows",  # Different source
        )

        entry = RegistryEntry(type=RegistryType.github, source="myorg/workflows")
        result = fetch_workflow("official", entry, "qa-bot", ref="v1.0.0")

        assert result.exists()
        # Metadata was rewritten with the new source
        meta_path = home / "cache" / "registries" / "official" / "_meta" / _SHA_DIR / "source.json"
        meta = json.loads(meta_path.read_text())
        assert meta["source"] == "myorg/workflows"
        # Fetch and index load were both invoked
        mock_fetch_github.assert_called_once()  # type: ignore[union-attr]
        mock_load_index.assert_called_once()  # type: ignore[union-attr]

    @patch("conductor.registry.cache._fetch_github")
    @patch("conductor.registry.cache.load_index")
    @patch("conductor.registry.cache.materialize_to_sha")
    @patch("conductor.registry.cache.resolve_ref")
    def test_atomic_write_on_failure(
        self,
        mock_resolve_ref: object,
        mock_materialize: object,
        mock_load_index: object,
        mock_fetch_github: object,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """If fetch fails mid-write, the sentinel is not written and tmp dir is cleaned up."""
        home = _setup_conductor_home(tmp_path, monkeypatch)
        mock_resolve_ref.return_value = "v1.0.0"  # type: ignore[union-attr]
        mock_materialize.return_value = _FAKE_SHA  # type: ignore[union-attr]
        mock_load_index.return_value = _make_index()  # type: ignore[union-attr]

        def boom(entry: object, path: str, sha: str, dest_dir: Path) -> None:
            # Simulate partial write before failure
            (dest_dir / "partial.yaml").write_bytes(b"oops")
            raise RuntimeError("network blew up")

        mock_fetch_github.side_effect = boom  # type: ignore[union-attr]

        entry = RegistryEntry(type=RegistryType.github, source="myorg/workflows")
        with pytest.raises(RuntimeError, match="network blew up"):
            fetch_workflow("official", entry, "qa-bot", ref="v1.0.0")

        # Sentinel was NEVER written — cache hit must fail on retry.
        sentinel = _sentinel_path("official", _FAKE_SHA, "qa-bot")
        assert not sentinel.exists()

        # No leftover .tmp-* directories under the meta dir.
        meta_root = home / "cache" / "registries" / "official" / "_meta"
        if meta_root.exists():
            leftovers = [p for p in meta_root.rglob(".tmp-*") if p.is_dir()]
            assert leftovers == []

    @patch("conductor.registry.cache._fetch_github")
    @patch("conductor.registry.cache.load_index")
    @patch("conductor.registry.cache.materialize_to_sha")
    @patch("conductor.registry.cache.resolve_ref")
    def test_branch_ref_re_resolution(
        self,
        mock_resolve_ref: object,
        mock_materialize: object,
        mock_load_index: object,
        mock_fetch_github: object,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Two fetches with the same branch ref re-resolve the SHA each time.

        When the underlying branch advances between calls (materialize_to_sha
        returns different SHAs), the second fetch must populate a *new* SHA
        directory rather than reuse the old one.
        """
        home = _setup_conductor_home(tmp_path, monkeypatch)
        mock_resolve_ref.return_value = "main"  # type: ignore[union-attr]
        mock_load_index.return_value = _make_index()  # type: ignore[union-attr]
        mock_fetch_github.side_effect = (  # type: ignore[union-attr]
            lambda entry, path, sha, dest_dir: _write_workflow_into_staging(dest_dir, path)
        )

        # Branch advances between calls.
        mock_materialize.side_effect = [_FAKE_SHA, _FAKE_SHA2]  # type: ignore[union-attr]

        entry = RegistryEntry(type=RegistryType.github, source="myorg/workflows")

        first = fetch_workflow("official", entry, "qa-bot", ref="main")
        second = fetch_workflow("official", entry, "qa-bot", ref="main")

        # Each call resolved to a different SHA → different SHA dirs.
        assert first != second
        assert _SHA_DIR in str(first)
        assert _SHA_DIR2 in str(second)

        first_dir = home / "cache" / "registries" / "official" / _SHA_DIR
        second_dir = home / "cache" / "registries" / "official" / _SHA_DIR2
        assert first_dir.exists()
        assert second_dir.exists()

        # Both fetches actually executed (no spurious cache reuse).
        assert mock_fetch_github.call_count == 2  # type: ignore[union-attr]
        assert mock_materialize.call_count == 2  # type: ignore[union-attr]

    @patch("conductor.registry.cache._fetch_github")
    @patch("conductor.registry.cache.load_index")
    @patch("conductor.registry.cache.materialize_to_sha")
    @patch("conductor.registry.cache.resolve_ref")
    def test_missing_workflow_after_fetch_raises(
        self,
        mock_resolve_ref: object,
        mock_materialize: object,
        mock_load_index: object,
        mock_fetch_github: object,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """If the index points to a file that wasn't written, raise RegistryError."""
        _setup_conductor_home(tmp_path, monkeypatch)
        mock_resolve_ref.return_value = "v1.0.0"  # type: ignore[union-attr]
        mock_materialize.return_value = _FAKE_SHA  # type: ignore[union-attr]
        mock_load_index.return_value = _make_index()  # type: ignore[union-attr]
        # Fetch that does not write the expected workflow file.
        mock_fetch_github.side_effect = (  # type: ignore[union-attr]
            lambda entry, path, sha, dest_dir: None
        )

        entry = RegistryEntry(type=RegistryType.github, source="myorg/workflows")
        with pytest.raises(RegistryError, match="not found in cache after fetch"):
            fetch_workflow("official", entry, "qa-bot", ref="v1.0.0")

    @patch("conductor.registry.cache.load_index")
    @patch("conductor.registry.cache.materialize_to_sha")
    @patch("conductor.registry.cache.resolve_ref")
    def test_unknown_workflow_raises(
        self,
        mock_resolve_ref: object,
        mock_materialize: object,
        mock_load_index: object,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        _setup_conductor_home(tmp_path, monkeypatch)
        mock_resolve_ref.return_value = "v1.0.0"  # type: ignore[union-attr]
        mock_materialize.return_value = _FAKE_SHA  # type: ignore[union-attr]
        mock_load_index.return_value = RegistryIndex(workflows={})  # type: ignore[union-attr]

        entry = RegistryEntry(type=RegistryType.github, source="myorg/workflows")
        with pytest.raises(RegistryError, match="not found"):
            fetch_workflow("official", entry, "nope", ref="v1.0.0")


# ---------------------------------------------------------------------------
# _fetch_github — the real recursive-acquisition pipeline (issue #530)
# ---------------------------------------------------------------------------


class TestFetchGithubRealPipeline:
    """Exercises the real ``_fetch_github`` (not mocked) against a mocked
    ``list_files_recursive`` / ``fetch_file`` GitHub layer. This is the
    orchestration ``fetch_workflow`` delegates to for every GitHub-registry
    fetch, so these tests cover the strict, all-or-nothing recursive
    acquisition contract directly rather than through ``fetch_workflow``'s
    higher-level mock of ``_fetch_github`` itself.
    """

    def _entry(self) -> RegistryEntry:
        return RegistryEntry(type=RegistryType.github, source="myorg/workflows")

    def test_nested_prompts_scripts_and_data_preserved(self, tmp_path: Path) -> None:
        from conductor.registry.cache import _fetch_github

        listed = [
            "workflows/qa-bot.yaml",
            "workflows/prompts/system.md",
            "workflows/scripts/run.sh",
            "workflows/data/seed.json",
        ]
        contents = {
            "workflows/qa-bot.yaml": b"name: qa-bot\n",
            "workflows/prompts/system.md": b"You are helpful.\n",
            "workflows/scripts/run.sh": b"#!/bin/sh\necho hi\n",
            "workflows/data/seed.json": b'{"seed": 1}',
        }

        with (
            patch("conductor.registry.cache.list_files_recursive", return_value=listed),
            patch(
                "conductor.registry.cache.fetch_file",
                side_effect=lambda owner, repo, path, ref: contents[path],
            ),
        ):
            _fetch_github(self._entry(), "workflows/qa-bot.yaml", _FAKE_SHA, tmp_path)

        for repo_path, content in contents.items():
            assert (tmp_path / repo_path).read_bytes() == content

    def test_binary_and_empty_files_preserved_byte_for_byte(self, tmp_path: Path) -> None:
        from conductor.registry.cache import _fetch_github

        listed = ["workflows/wf.yaml", "workflows/data/image.bin", "workflows/data/empty.txt"]
        binary_content = bytes(range(256))
        contents = {
            "workflows/wf.yaml": b"name: wf\n",
            "workflows/data/image.bin": binary_content,
            "workflows/data/empty.txt": b"",
        }

        with (
            patch("conductor.registry.cache.list_files_recursive", return_value=listed),
            patch(
                "conductor.registry.cache.fetch_file",
                side_effect=lambda owner, repo, path, ref: contents[path],
            ),
        ):
            _fetch_github(self._entry(), "workflows/wf.yaml", _FAKE_SHA, tmp_path)

        assert (tmp_path / "workflows" / "data" / "image.bin").read_bytes() == binary_content
        assert (tmp_path / "workflows" / "data" / "empty.txt").read_bytes() == b""

    def test_duplicate_basenames_in_different_directories(self, tmp_path: Path) -> None:
        from conductor.registry.cache import _fetch_github

        listed = [
            "workflows/wf.yaml",
            "workflows/alpha/note.md",
            "workflows/beta/note.md",
        ]
        contents = {
            "workflows/wf.yaml": b"name: wf\n",
            "workflows/alpha/note.md": b"alpha note",
            "workflows/beta/note.md": b"beta note",
        }

        with (
            patch("conductor.registry.cache.list_files_recursive", return_value=listed),
            patch(
                "conductor.registry.cache.fetch_file",
                side_effect=lambda owner, repo, path, ref: contents[path],
            ),
        ):
            _fetch_github(self._entry(), "workflows/wf.yaml", _FAKE_SHA, tmp_path)

        assert (tmp_path / "workflows" / "alpha" / "note.md").read_bytes() == b"alpha note"
        assert (tmp_path / "workflows" / "beta" / "note.md").read_bytes() == b"beta note"

    def test_root_level_workflow(self, tmp_path: Path) -> None:
        """A repo-root workflow lists directory '.' and every file lands
        directly under the staging root (no extra parent directory)."""
        from conductor.registry.cache import _fetch_github

        listed = ["wf.yaml", "prompts/system.md"]
        contents = {"wf.yaml": b"name: wf\n", "prompts/system.md": b"prompt text"}

        with (
            patch(
                "conductor.registry.cache.list_files_recursive", return_value=listed
            ) as mock_list,
            patch(
                "conductor.registry.cache.fetch_file",
                side_effect=lambda owner, repo, path, ref: contents[path],
            ),
        ):
            _fetch_github(self._entry(), "wf.yaml", _FAKE_SHA, tmp_path)

        assert mock_list.call_args.args[2] == "."
        assert (tmp_path / "wf.yaml").read_bytes() == b"name: wf\n"
        assert (tmp_path / "prompts" / "system.md").read_bytes() == b"prompt text"

    def test_exclusion_of_unrelated_subtree(self, tmp_path: Path) -> None:
        """``list_files_recursive`` is only ever asked to enumerate the
        workflow's own containing directory — a real GitHub listing scoped
        that way could never surface an unrelated sibling top-level
        directory in the first place."""
        from conductor.registry.cache import _fetch_github

        listed = ["workflows/wf.yaml"]  # "other/unrelated.yaml" never listed
        contents = {"workflows/wf.yaml": b"name: wf\n"}

        with (
            patch(
                "conductor.registry.cache.list_files_recursive", return_value=listed
            ) as mock_list,
            patch(
                "conductor.registry.cache.fetch_file",
                side_effect=lambda owner, repo, path, ref: contents[path],
            ),
        ):
            _fetch_github(self._entry(), "workflows/wf.yaml", _FAKE_SHA, tmp_path)

        assert mock_list.call_args.args[2] == "workflows"
        assert not (tmp_path / "other").exists()

    def test_workflow_not_in_listed_subtree_raises(self, tmp_path: Path) -> None:
        """The requested workflow must itself appear as a regular file in
        the enumerated subtree — e.g. it was actually a symlink."""
        from conductor.registry.cache import _fetch_github

        with (
            patch(
                "conductor.registry.cache.list_files_recursive",
                return_value=["workflows/other.yaml"],
            ),
            patch("conductor.registry.cache.fetch_file"),
            pytest.raises(RegistryError, match="not.*regular file"),
        ):
            _fetch_github(self._entry(), "workflows/wf.yaml", _FAKE_SHA, tmp_path)

    def test_top_level_listing_failure_raises_contextual_error(self, tmp_path: Path) -> None:
        from conductor.registry.cache import _fetch_github

        with (
            patch(
                "conductor.registry.cache.list_files_recursive",
                side_effect=RegistryError("boom: directory not found"),
            ),
            pytest.raises(RegistryError, match="Failed to list files under 'workflows'"),
        ):
            _fetch_github(self._entry(), "workflows/wf.yaml", _FAKE_SHA, tmp_path)

    def test_download_failure_for_unreferenced_file_raises(self, tmp_path: Path) -> None:
        """A failure downloading a file the workflow never itself uses
        still aborts the whole fetch (strict completeness)."""
        from conductor.registry.cache import _fetch_github

        listed = ["workflows/wf.yaml", "workflows/unused/extra.txt"]

        def _fetch(owner: str, repo: str, path: str, ref: str) -> bytes:
            if path == "workflows/unused/extra.txt":
                raise RegistryError(f"download failed: {path}")
            return b"name: wf\n"

        with (
            patch("conductor.registry.cache.list_files_recursive", return_value=listed),
            patch("conductor.registry.cache.fetch_file", side_effect=_fetch),
            pytest.raises(RegistryError, match="workflows/unused/extra.txt"),
        ):
            _fetch_github(self._entry(), "workflows/wf.yaml", _FAKE_SHA, tmp_path)

    def test_download_failure_for_referenced_workflow_file_raises(self, tmp_path: Path) -> None:
        from conductor.registry.cache import _fetch_github

        listed = ["workflows/wf.yaml"]

        with (
            patch("conductor.registry.cache.list_files_recursive", return_value=listed),
            patch(
                "conductor.registry.cache.fetch_file",
                side_effect=RegistryError("network blip"),
            ),
            pytest.raises(RegistryError, match="Failed to download 'workflows/wf.yaml'"),
        ):
            _fetch_github(self._entry(), "workflows/wf.yaml", _FAKE_SHA, tmp_path)


class TestFetchGithubUnsafePaths:
    """Unsafe or escaping paths are rejected rather than silently skipped."""

    def test_unsafe_listed_path_rejected(self, tmp_path: Path) -> None:
        from conductor.registry.cache import _fetch_github

        entry = RegistryEntry(type=RegistryType.github, source="myorg/workflows")
        listed = ["workflows/wf.yaml", "../escape.yaml"]

        with (
            patch("conductor.registry.cache.list_files_recursive", return_value=listed),
            patch("conductor.registry.cache.fetch_file", return_value=b"x"),
            pytest.raises(RegistryError, match=r"\.\."),
        ):
            _fetch_github(entry, "workflows/wf.yaml", _FAKE_SHA, tmp_path)

    def test_listed_path_outside_workflow_directory_rejected(self, tmp_path: Path) -> None:
        """Defense-in-depth: even a syntactically safe path is rejected if
        it falls outside the workflow's own containing directory — this
        should never happen given ``list_files_recursive``'s own scoping,
        but the guard exists in case that invariant is ever broken."""
        from conductor.registry.cache import _fetch_github

        entry = RegistryEntry(type=RegistryType.github, source="myorg/workflows")
        listed = ["workflows/wf.yaml", "other/sneaky.yaml"]

        with (
            patch("conductor.registry.cache.list_files_recursive", return_value=listed),
            patch("conductor.registry.cache.fetch_file", return_value=b"x"),
            pytest.raises(RegistryError, match="outside the workflow's containing directory"),
        ):
            _fetch_github(entry, "workflows/wf.yaml", _FAKE_SHA, tmp_path)

    def test_promote_rejects_unsafe_staged_path_rather_than_skipping_it(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A staged file that fails the safety re-check aborts promotion
        entirely (issue #530) instead of being silently omitted, which was
        the pre-#530 best-effort behavior."""
        from conductor.registry.cache import _promote_staged_files

        tmp_dir = tmp_path / "staging"
        sha_root = tmp_path / "sha_root"
        tmp_dir.mkdir()
        sha_root.mkdir()
        (tmp_dir / "bad.yaml").write_bytes(b"x")

        def _boom(repo_path: str) -> None:
            raise RegistryError(f"unsafe staged path: {repo_path!r}")

        monkeypatch.setattr("conductor.registry.cache._safe_repo_path", _boom)

        with pytest.raises(RegistryError, match="unsafe staged path"):
            _promote_staged_files(tmp_dir, sha_root)

        # Nothing was promoted — the file must not silently vanish from
        # tmp_dir into sha_root, nor be dropped without a trace.
        assert not (sha_root / "bad.yaml").exists()


class TestFetchWorkflowFailureContract:
    """``fetch_workflow``-level assertions for the strict completeness
    contract: a failure anywhere in acquisition leaves no valid readiness
    marker, cleans up its temp directory, and a subsequent retry can
    still succeed once the underlying failure is resolved."""

    @patch("conductor.registry.cache.list_files_recursive")
    @patch("conductor.registry.cache.fetch_file")
    @patch("conductor.registry.cache.load_index")
    @patch("conductor.registry.cache.materialize_to_sha")
    @patch("conductor.registry.cache.resolve_ref")
    def test_nested_download_failure_leaves_no_readiness_marker(
        self,
        mock_resolve_ref: object,
        mock_materialize: object,
        mock_load_index: object,
        mock_fetch_file: object,
        mock_list_files: object,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        home = _setup_conductor_home(tmp_path, monkeypatch)
        mock_resolve_ref.return_value = "v1.0.0"  # type: ignore[union-attr]
        mock_materialize.return_value = _FAKE_SHA  # type: ignore[union-attr]
        mock_load_index.return_value = _make_index()  # type: ignore[union-attr]
        mock_list_files.return_value = [  # type: ignore[union-attr]
            "workflows/qa-bot.yaml",
            "workflows/prompts/system.md",
        ]

        def _fetch(owner: str, repo: str, path: str, ref: str) -> bytes:
            if path == "workflows/prompts/system.md":
                raise RegistryError("simulated network failure")
            return b"name: qa-bot\n"

        mock_fetch_file.side_effect = _fetch  # type: ignore[union-attr]

        entry = RegistryEntry(type=RegistryType.github, source="myorg/workflows")
        with pytest.raises(RegistryError, match="workflows/prompts/system.md"):
            fetch_workflow("official", entry, "qa-bot", ref="v1.0.0")

        sentinel = _sentinel_path("official", _FAKE_SHA, "qa-bot")
        assert not sentinel.exists()
        meta_root = home / "cache" / "registries" / "official" / "_meta"
        if meta_root.exists():
            leftovers = [p for p in meta_root.rglob(".tmp-*") if p.is_dir()]
            assert leftovers == []

        # A subsequent retry, once the transient failure clears, succeeds.
        mock_fetch_file.side_effect = lambda owner, repo, path, ref: (  # type: ignore[union-attr]
            b"name: qa-bot\n" if path == "workflows/qa-bot.yaml" else b"You are helpful.\n"
        )
        result = fetch_workflow("official", entry, "qa-bot", ref="v1.0.0")
        assert result.is_file()
        assert _is_workflow_ready(sentinel)

    @patch("conductor.registry.cache.list_files_recursive")
    @patch("conductor.registry.cache.load_index")
    @patch("conductor.registry.cache.materialize_to_sha")
    @patch("conductor.registry.cache.resolve_ref")
    def test_nested_listing_failure_leaves_no_readiness_marker(
        self,
        mock_resolve_ref: object,
        mock_materialize: object,
        mock_load_index: object,
        mock_list_files: object,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        _setup_conductor_home(tmp_path, monkeypatch)
        mock_resolve_ref.return_value = "v1.0.0"  # type: ignore[union-attr]
        mock_materialize.return_value = _FAKE_SHA  # type: ignore[union-attr]
        mock_load_index.return_value = _make_index()  # type: ignore[union-attr]
        mock_list_files.side_effect = RegistryError(  # type: ignore[union-attr]
            "Listing directory 'workflows/nested' failed: not found (404)"
        )

        entry = RegistryEntry(type=RegistryType.github, source="myorg/workflows")
        with pytest.raises(RegistryError, match="workflows/nested"):
            fetch_workflow("official", entry, "qa-bot", ref="v1.0.0")

        sentinel = _sentinel_path("official", _FAKE_SHA, "qa-bot")
        assert not sentinel.exists()

    @patch("conductor.registry.cache._promote_staged_files")
    @patch("conductor.registry.cache._fetch_github")
    @patch("conductor.registry.cache.load_index")
    @patch("conductor.registry.cache.materialize_to_sha")
    @patch("conductor.registry.cache.resolve_ref")
    def test_promotion_failure_leaves_no_readiness_marker(
        self,
        mock_resolve_ref: object,
        mock_materialize: object,
        mock_load_index: object,
        mock_fetch_github: object,
        mock_promote: object,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        home = _setup_conductor_home(tmp_path, monkeypatch)
        mock_resolve_ref.return_value = "v1.0.0"  # type: ignore[union-attr]
        mock_materialize.return_value = _FAKE_SHA  # type: ignore[union-attr]
        mock_load_index.return_value = _make_index()  # type: ignore[union-attr]
        mock_fetch_github.side_effect = (  # type: ignore[union-attr]
            lambda entry, path, sha, dest_dir: _write_workflow_into_staging(dest_dir, path)
        )
        mock_promote.side_effect = RegistryError("promotion exploded")  # type: ignore[union-attr]

        entry = RegistryEntry(type=RegistryType.github, source="myorg/workflows")
        with pytest.raises(RegistryError, match="promotion exploded"):
            fetch_workflow("official", entry, "qa-bot", ref="v1.0.0")

        sentinel = _sentinel_path("official", _FAKE_SHA, "qa-bot")
        assert not sentinel.exists()
        meta_root = home / "cache" / "registries" / "official" / "_meta"
        if meta_root.exists():
            leftovers = [p for p in meta_root.rglob(".tmp-*") if p.is_dir()]
            assert leftovers == []


class TestConcurrentFetchDoesNotInvalidatePublishedCache:
    """Regression for issue #530 review finding: a cross-process lock must
    guard cache mutations for one registry+SHA from metadata invalidation
    through readiness-marker publication, and a caller that reacquires the
    lock after a sibling already published must reuse that sibling's entry
    rather than invalidate it and race its own (possibly failing) fetch.
    """

    def test_failing_follower_cannot_invalidate_successful_fetch(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import threading

        _setup_conductor_home(tmp_path, monkeypatch)
        entry = RegistryEntry(type=RegistryType.github, source="myorg/workflows")

        a_in_lock_fetching = threading.Event()
        release_a = threading.Event()
        results: dict[str, object] = {}
        call_count = {"n": 0}
        call_count_lock = threading.Lock()

        # All patching happens once, from the main thread, before either
        # worker thread starts. Using unittest.mock.patch() as a context
        # manager from *multiple threads* on the same target is itself
        # unsafe (each __exit__ restores whatever value was in place when
        # its own __enter__ ran, not necessarily the true original), so
        # every mocked dependency here is a single, thread-safe callable
        # shared by both callers.
        monkeypatch.setattr("conductor.registry.cache.resolve_ref", lambda *_a, **_k: "v1.0.0")
        monkeypatch.setattr(
            "conductor.registry.cache.materialize_to_sha", lambda *_a, **_k: _FAKE_SHA
        )
        monkeypatch.setattr("conductor.registry.cache.load_index", lambda *_a, **_k: _make_index())
        monkeypatch.setattr(
            "conductor.registry.cache.list_files_recursive",
            lambda *_a, **_k: ["workflows/qa-bot.yaml"],
        )

        def _fetch_file(owner: str, repo: str, path: str, ref: str) -> bytes:
            with call_count_lock:
                call_count["n"] += 1
                this_call = call_count["n"]
            if this_call == 1:
                # The first (winning) caller: signal that it now holds the
                # cache lock and is mid-fetch, then block there until the
                # test releases it — simulating "one caller waits [inside
                # the fetch]" from the review finding.
                a_in_lock_fetching.set()
                release_a.wait(timeout=5)
                return b"name: qa-bot\n"
            # A second real fetch attempt would only happen if the lock
            # failed to make the follower reuse the winner's published
            # entry — assert that never happens.
            raise RegistryError("simulated follower failure — must never be reached")

        monkeypatch.setattr("conductor.registry.cache.fetch_file", _fetch_file)

        def run_a() -> None:
            try:
                results["a"] = fetch_workflow("official", entry, "qa-bot", ref="v1.0.0")
            except Exception as exc:  # pragma: no cover - surfaced via assertion below
                results["a_error"] = exc

        def run_b() -> None:
            # Only start once A is confirmed to hold the cache lock, so B's
            # own pre-lock check is guaranteed to still see a miss and it
            # must then block acquiring the lock behind A.
            assert a_in_lock_fetching.wait(timeout=5)
            try:
                results["b"] = fetch_workflow("official", entry, "qa-bot", ref="v1.0.0")
            except Exception as exc:  # pragma: no cover - surfaced via assertion below
                results["b_error"] = exc

        thread_a = threading.Thread(target=run_a)
        thread_b = threading.Thread(target=run_b)
        thread_a.start()
        thread_b.start()

        # Give B a moment to actually reach (and block on) the lock behind A
        # before letting A finish and publish.
        assert a_in_lock_fetching.wait(timeout=5)
        time.sleep(0.2)
        release_a.set()

        thread_a.join(timeout=5)
        thread_b.join(timeout=5)
        assert not thread_a.is_alive()
        assert not thread_b.is_alive()

        assert "a_error" not in results
        assert "b_error" not in results
        assert results["a"] == results["b"]
        assert results["a"].is_file()
        assert call_count["n"] == 1

        # The published cache entry survived and remains valid offline —
        # the failing follower never got the chance to invalidate it.
        cached = get_cached_workflow_path("official", "qa-bot", _FAKE_SHA)
        assert cached == results["a"]

    def test_stale_metadata_invalidation_preserves_lock_file(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Clearing stale metadata keeps the held ``.lock`` inode in place, so a
        competing fetcher still contends for the same lock and reuses the
        winner's entry instead of interleaving with it."""
        import threading

        home = _setup_conductor_home(tmp_path, monkeypatch)
        entry = RegistryEntry(type=RegistryType.github, source="myorg/workflows")
        # Stale entry: metadata names a different source for the same SHA.
        _pre_populate_cache(
            home,
            registry_name="official",
            workflow_name="qa-bot",
            sha=_FAKE_SHA,
            workflow_repo_path="workflows/qa-bot.yaml",
            registry_source="someone-else/workflows",
        )
        meta = home / "cache" / "registries" / "official" / "_meta" / _SHA_DIR
        lock_file = meta / ".lock"
        lock_file.touch()
        lock_identity = (os.stat(lock_file).st_dev, os.stat(lock_file).st_ino)
        stale_tools = meta / "tools.json"
        stale_tools.write_text("{}", encoding="utf-8")

        a_in_lock_fetching = threading.Event()
        release_a = threading.Event()
        results: dict[str, object] = {}
        observed: dict[str, object] = {}
        call_count = {"n": 0}
        call_count_lock = threading.Lock()

        monkeypatch.setattr("conductor.registry.cache.resolve_ref", lambda *_a, **_k: "v1.0.0")
        monkeypatch.setattr(
            "conductor.registry.cache.materialize_to_sha", lambda *_a, **_k: _FAKE_SHA
        )
        monkeypatch.setattr("conductor.registry.cache.load_index", lambda *_a, **_k: _make_index())
        monkeypatch.setattr(
            "conductor.registry.cache.list_files_recursive",
            lambda *_a, **_k: ["workflows/qa-bot.yaml"],
        )

        def _fetch_file(owner: str, repo: str, path: str, ref: str) -> bytes:
            with call_count_lock:
                call_count["n"] += 1
                this_call = call_count["n"]
            if this_call == 1:
                a_in_lock_fetching.set()
                release_a.wait(timeout=5)
                return b"name: qa-bot\n"
            raise RegistryError("simulated follower failure — must never be reached")

        monkeypatch.setattr("conductor.registry.cache.fetch_file", _fetch_file)

        def run(key: str) -> None:
            if key == "b":
                assert a_in_lock_fetching.wait(timeout=5)
            try:
                results[key] = fetch_workflow("official", entry, "qa-bot", ref="v1.0.0")
            except Exception as exc:  # pragma: no cover - surfaced via assertion below
                results[f"{key}_error"] = exc

        thread_a = threading.Thread(target=run, args=("a",))
        thread_b = threading.Thread(target=run, args=("b",))
        thread_a.start()
        thread_b.start()
        try:
            assert a_in_lock_fetching.wait(timeout=5)
            # A has invalidated the stale metadata and still holds the lock.
            observed["source_json"] = (meta / "source.json").exists()
            observed["tools_json"] = stale_tools.exists()
            observed["lock_identity"] = (
                (os.stat(lock_file).st_dev, os.stat(lock_file).st_ino)
                if lock_file.exists()
                else None
            )
            with _cache_write_lock("official", _FAKE_SHA, blocking=False) as acquired:
                observed["third_party_acquired"] = acquired
            time.sleep(0.2)
        finally:
            release_a.set()
            thread_a.join(timeout=5)
            thread_b.join(timeout=5)

        assert not thread_a.is_alive()
        assert not thread_b.is_alive()
        assert observed == {
            "source_json": False,
            "tools_json": False,
            "lock_identity": lock_identity,
            "third_party_acquired": False,
        }
        assert "a_error" not in results
        assert "b_error" not in results
        assert results["a"] == results["b"]
        assert call_count["n"] == 1
        assert lock_file.is_file()
        assert get_cached_workflow_path("official", "qa-bot", _FAKE_SHA) == results["a"]


class TestCacheLayoutUpgrade:
    """Upgrade tests (issue #530): a legacy pre-v4 marker requires an
    online refill; an offline caller hitting a legacy marker never mutates
    cache state; and a freshly completed recursive fetch is fully
    resolvable offline afterwards."""

    @patch("conductor.registry.cache.list_files_recursive")
    @patch("conductor.registry.cache.fetch_file")
    @patch("conductor.registry.cache.load_index")
    @patch("conductor.registry.cache.materialize_to_sha")
    @patch("conductor.registry.cache.resolve_ref")
    def test_legacy_empty_marker_triggers_online_refetch(
        self,
        mock_resolve_ref: object,
        mock_materialize: object,
        mock_load_index: object,
        mock_fetch_file: object,
        mock_list_files: object,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A workflow left over from a pre-#530 Conductor has its mirrored
        file and matching source.json, but only an empty marker (the old
        "presence means ready" contract). Even with metadata otherwise
        matching, `fetch_workflow` must re-fetch rather than trust it."""
        home = _setup_conductor_home(tmp_path, monkeypatch)
        # Legacy-complete: file present, source.json at the *current*
        # layout version (as if only the metadata had been refreshed —
        # mirroring mcp/serve/catalogue.py's index-only refresh), but the
        # marker itself is the old empty-file format.
        _pre_populate_cache(
            home,
            registry_name="official",
            workflow_name="qa-bot",
            sha=_FAKE_SHA,
            workflow_repo_path="workflows/qa-bot.yaml",
            registry_source="myorg/workflows",
        )
        sentinel = _sentinel_path("official", _FAKE_SHA, "qa-bot")
        sentinel.write_text("")  # downgrade to the legacy empty marker

        mock_resolve_ref.return_value = "v1.0.0"  # type: ignore[union-attr]
        mock_materialize.return_value = _FAKE_SHA  # type: ignore[union-attr]
        mock_load_index.return_value = _make_index()  # type: ignore[union-attr]
        mock_list_files.return_value = ["workflows/qa-bot.yaml"]  # type: ignore[union-attr]
        mock_fetch_file.return_value = b"name: qa-bot\nagents: []\n"  # type: ignore[union-attr]

        entry = RegistryEntry(type=RegistryType.github, source="myorg/workflows")
        result = fetch_workflow("official", entry, "qa-bot", ref="v1.0.0")

        assert result.is_file()
        mock_list_files.assert_called_once()  # type: ignore[union-attr]
        assert _is_workflow_ready(sentinel)

    def test_offline_miss_on_legacy_marker_does_not_mutate_cache_state(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """An offline caller hitting a legacy marker gets the existing
        actionable cache-miss error — it must not delete or otherwise
        touch what is already on disk, since there is nothing else for it
        to try."""
        home = _setup_conductor_home(tmp_path, monkeypatch)
        _pre_populate_cache(
            home,
            registry_name="official",
            workflow_name="qa-bot",
            sha=_FAKE_SHA,
            workflow_repo_path="workflows/qa-bot.yaml",
            registry_source="myorg/workflows",
        )
        sentinel = _sentinel_path("official", _FAKE_SHA, "qa-bot")
        sentinel.write_text("")  # legacy empty marker
        before = sentinel.read_text()
        workflow_file = (
            home / "cache" / "registries" / "official" / _SHA_DIR / "workflows" / "qa-bot.yaml"
        )
        before_content = workflow_file.read_bytes()
        _patch_all_github_functions_to_raise(monkeypatch)

        entry = RegistryEntry(type=RegistryType.github, source="myorg/workflows")
        with pytest.raises(RegistryError, match="not available in the local cache"):
            fetch_workflow("official", entry, "qa-bot", ref=_FAKE_SHA, allow_network=False)

        # Nothing on disk was touched by the failed offline attempt.
        assert sentinel.read_text() == before
        assert workflow_file.read_bytes() == before_content

    @patch("conductor.registry.cache.list_files_recursive")
    @patch("conductor.registry.cache.fetch_file")
    @patch("conductor.registry.cache.load_index")
    @patch("conductor.registry.cache.materialize_to_sha")
    @patch("conductor.registry.cache.resolve_ref")
    def test_freshly_completed_recursive_cache_resolves_fully_offline(
        self,
        mock_resolve_ref: object,
        mock_materialize: object,
        mock_load_index: object,
        mock_fetch_file: object,
        mock_list_files: object,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A workflow fetched online under the new recursive contract is
        fully resolvable offline afterwards, including its nested assets —
        proven by making both GitHub-level calls raise if touched again."""
        _setup_conductor_home(tmp_path, monkeypatch)
        mock_resolve_ref.return_value = "v1.0.0"  # type: ignore[union-attr]
        mock_materialize.return_value = _FAKE_SHA  # type: ignore[union-attr]
        mock_load_index.return_value = _make_index()  # type: ignore[union-attr]
        listed = ["workflows/qa-bot.yaml", "workflows/prompts/system.md"]
        contents = {
            "workflows/qa-bot.yaml": b"name: qa-bot\nagents: []\n",
            "workflows/prompts/system.md": b"You are helpful.\n",
        }
        mock_list_files.return_value = listed  # type: ignore[union-attr]
        mock_fetch_file.side_effect = (  # type: ignore[union-attr]
            lambda owner, repo, path, ref: contents[path]
        )

        entry = RegistryEntry(type=RegistryType.github, source="myorg/workflows")
        online_result = fetch_workflow("official", entry, "qa-bot", ref="v1.0.0")
        assert online_result.is_file()
        assert (online_result.parent / "prompts" / "system.md").read_bytes() == (
            contents["workflows/prompts/system.md"]
        )

        # Reconfigure the same two mocks (rather than layering monkeypatch
        # on top of an active @patch, which would restore the wrong value
        # at teardown) so any further call to either is a test failure.
        def _boom(*args: object, **kwargs: object) -> None:
            raise AssertionError("GitHub function called during offline resolution")

        mock_list_files.side_effect = _boom  # type: ignore[union-attr]
        mock_list_files.return_value = None  # type: ignore[union-attr]
        mock_fetch_file.side_effect = _boom  # type: ignore[union-attr]

        offline_result = fetch_workflow(
            "official", entry, "qa-bot", ref="v1.0.0", allow_network=False
        )
        assert offline_result == online_result


# ---------------------------------------------------------------------------
# prune_temp_dirs
# ---------------------------------------------------------------------------


_CROSS_PROCESS_LOCK_HOLDER = """
import sys
from pathlib import Path

from conductor.registry.cache import _cache_write_lock

with _cache_write_lock(sys.argv[1], sys.argv[2]):
    Path(sys.argv[3]).write_text("locked", encoding="utf-8")
    sys.stdin.readline()
"""


def _run_cache_contender(home: Path, script: str, *args: str) -> str:
    return subprocess.run(
        [sys.executable, "-c", textwrap.dedent(script), *args],
        capture_output=True,
        text=True,
        check=True,
        timeout=15,
        env={**os.environ, "CONDUCTOR_HOME": str(home)},
    ).stdout.strip()


def _probe_cache_lock(home: Path, registry_name: str, sha: str) -> bool:
    result = _run_cache_contender(
        home,
        """
        import sys
        from conductor.registry.cache import _cache_write_lock

        with _cache_write_lock(sys.argv[1], sys.argv[2], blocking=False) as acquired:
            print(acquired)
        """,
        registry_name,
        sha,
    )
    assert result in {"True", "False"}
    return result == "True"


class TestPruneTempDirs:
    """``prune_temp_dirs`` removes only orphaned fetch staging directories."""

    def test_prune_temp_dirs_removes_orphans(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        home = _setup_conductor_home(tmp_path, monkeypatch)
        cache_base = home / "cache" / "registries"

        # Real SHA dir alongside an orphan .tmp-* dir under _meta/<sha>/.
        real = cache_base / "reg-a" / _SHA_DIR
        orphan = cache_base / "reg-a" / "_meta" / _SHA_DIR / ".tmp-abc"
        real.mkdir(parents=True)
        orphan.mkdir(parents=True)
        (orphan / "junk.yaml").write_text("x", encoding="utf-8")

        removed = prune_temp_dirs()

        assert removed == 1
        assert not orphan.exists()
        assert real.exists()

    def test_prune_temp_dirs_scoped_to_registry(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        home = _setup_conductor_home(tmp_path, monkeypatch)
        cache_base = home / "cache" / "registries"

        orphan_a = cache_base / "reg-a" / "_meta" / _SHA_DIR / ".tmp-aaa"
        orphan_b = cache_base / "reg-b" / "_meta" / _SHA_DIR2 / ".tmp-bbb"
        orphan_adhoc = cache_base / "_adhoc" / "acme" / "repo" / "_meta" / _SHA_DIR / ".tmp-ccc"
        for orphan in (orphan_a, orphan_b, orphan_adhoc):
            orphan.mkdir(parents=True)

        removed = prune_temp_dirs("reg-a")

        assert removed == 1
        assert not orphan_a.exists()
        assert orphan_b.exists()
        assert orphan_adhoc.exists()

    def test_prune_temp_dirs_returns_count(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        home = _setup_conductor_home(tmp_path, monkeypatch)
        cache_base = home / "cache" / "registries"

        for n in range(3):
            (cache_base / "reg-a" / "_meta" / _SHA_DIR / f".tmp-{n}").mkdir(parents=True)
        (cache_base / "reg-b" / "_meta" / _SHA_DIR2 / ".tmp-xyz").mkdir(parents=True)
        # Real dirs - should not be counted.
        (cache_base / "reg-a" / _SHA_DIR / "wf").mkdir(parents=True)

        removed = prune_temp_dirs()

        assert removed == 4

    def test_prune_temp_dirs_global_includes_adhoc_namespaces(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        home = _setup_conductor_home(tmp_path, monkeypatch)
        cache_base = home / "cache" / "registries"
        adhoc_root = cache_base / "_adhoc" / "acme" / "repo"
        snapshot = adhoc_root / _SHA_DIR / "workflows" / "qa-bot.yaml"
        snapshot.parent.mkdir(parents=True)
        snapshot.write_text("name: qa-bot\n", encoding="utf-8")
        source = adhoc_root / "_meta" / _SHA_DIR / "source.json"
        source.parent.mkdir(parents=True)
        source.write_text("{}", encoding="utf-8")
        orphan = adhoc_root / "_meta" / _SHA_DIR / ".tmp-qa-bot-123"
        orphan.mkdir()

        assert prune_temp_dirs() == 1

        assert not orphan.exists()
        assert snapshot.is_file()
        assert source.is_file()
        # The cleanup lock was taken under the ad-hoc namespace's own meta dir.
        assert (adhoc_root / "_meta" / _SHA_DIR / ".lock").is_file()

    def test_prune_temp_dirs_missing_base_returns_zero(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _setup_conductor_home(tmp_path, monkeypatch)
        # No cache dir at all
        assert prune_temp_dirs() == 0
        assert prune_temp_dirs("reg-a") == 0

    def test_prune_temp_dirs_missing_registry_or_meta_returns_zero(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        home = _setup_conductor_home(tmp_path, monkeypatch)
        cache_base = home / "cache" / "registries"
        (cache_base / "reg-a" / _SHA_DIR).mkdir(parents=True)
        (cache_base / "_adhoc" / "acme").mkdir(parents=True)

        assert prune_temp_dirs("missing") == 0
        assert prune_temp_dirs("reg-a") == 0
        assert prune_temp_dirs() == 0

    def test_prune_temp_dirs_never_searches_snapshot_payloads(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A workflow may ship its own ``.tmp-*`` directories; they are payload."""
        home = _setup_conductor_home(tmp_path, monkeypatch)
        cache_base = home / "cache" / "registries"
        payload_dirs = [
            cache_base / "reg-a" / _SHA_DIR / "workflows" / ".tmp-fixtures",
            cache_base / "reg-a" / _SHA_DIR / ".tmp-root-asset",
            cache_base / "reg-a" / "wf" / ".tmp-orphan",
            cache_base / "_adhoc" / "acme" / "repo" / _SHA_DIR / ".tmp-data",
            # Nested below a staging directory's level, not a direct child.
            cache_base / "reg-a" / "_meta" / _SHA_DIR / "workflows" / ".tmp-nested",
            # Not a SHA metadata directory.
            cache_base / "reg-a" / "_meta" / "_refs" / ".tmp-refs",
            cache_base / "reg-a" / "_meta" / "not-a-sha" / ".tmp-other",
        ]
        for path in payload_dirs:
            path.mkdir(parents=True)
            (path / "keep.txt").write_text("keep", encoding="utf-8")

        assert prune_temp_dirs() == 0
        assert prune_temp_dirs("reg-a") == 0

        for path in payload_dirs:
            assert (path / "keep.txt").is_file(), path

    def test_prune_temp_dirs_skips_regular_temp_files(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Atomic metadata writes use ``.tmp-*`` *files* outside the fetch lock."""
        home = _setup_conductor_home(tmp_path, monkeypatch)
        meta = home / "cache" / "registries" / "reg-a" / "_meta" / _SHA_DIR
        meta.mkdir(parents=True)
        temp_file = meta / ".tmp-tools.json-abc"
        temp_file.write_text("{}", encoding="utf-8")

        assert prune_temp_dirs() == 0
        assert temp_file.is_file()

    def test_prune_temp_dirs_skips_symlinks(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        home = _setup_conductor_home(tmp_path, monkeypatch)
        cache_base = home / "cache" / "registries"
        meta = cache_base / "reg-a" / "_meta" / _SHA_DIR
        meta.mkdir(parents=True)
        outside = tmp_path / "outside"
        (outside / _SHA_DIR / ".tmp-target").mkdir(parents=True)
        (outside / _SHA_DIR / ".tmp-target" / "keep.txt").write_text("keep", encoding="utf-8")
        try:
            (meta / ".tmp-link").symlink_to(outside / _SHA_DIR / ".tmp-target", True)
            (cache_base / "reg-b").mkdir()
            (cache_base / "reg-b" / "_meta").symlink_to(outside, True)
        except OSError as exc:
            pytest.skip(f"symlinks unavailable: {exc}")

        assert prune_temp_dirs() == 0

        assert (meta / ".tmp-link").is_symlink()
        assert (outside / _SHA_DIR / ".tmp-target" / "keep.txt").is_file()

    def test_prune_temp_dirs_skips_staging_while_fetch_lock_is_held(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        home = _setup_conductor_home(tmp_path, monkeypatch)
        staging = home / "cache" / "registries" / "reg-a" / "_meta" / _SHA_DIR / ".tmp-wf-1"
        staging.mkdir(parents=True)

        assert (
            _run_cache_contender(
                home,
                """
                import sys
                from conductor.registry.cache import _cache_write_lock, prune_temp_dirs

                with _cache_write_lock("reg-a", sys.argv[1]):
                    print(prune_temp_dirs())
                """,
                _FAKE_SHA,
            )
            == "0"
        )
        assert staging.is_dir()

        assert prune_temp_dirs() == 1
        assert not staging.exists()

    def test_prune_temp_dirs_holds_lock_during_deletion(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import shutil

        home = _setup_conductor_home(tmp_path, monkeypatch)
        staging = home / "cache" / "registries" / "reg-a" / "_meta" / _SHA_DIR / ".tmp-wf-1"
        staging.mkdir(parents=True)
        real_rmtree = shutil.rmtree
        deleted: list[Path] = []

        def _rmtree(path: Path, *args: object, **kwargs: object) -> None:
            assert Path(path) == staging
            assert not _probe_cache_lock(home, "reg-a", _FAKE_SHA)
            real_rmtree(path)
            deleted.append(Path(path))

        monkeypatch.setattr("conductor.registry.cache.shutil.rmtree", _rmtree)

        assert prune_temp_dirs() == 1
        assert deleted == [staging]
        assert not staging.exists()
        assert _probe_cache_lock(home, "reg-a", _FAKE_SHA)

    @pytest.mark.skipif(sys.platform != "win32", reason="Windows junctions only")
    def test_prune_temp_dirs_skips_meta_junction(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        home = _setup_conductor_home(tmp_path, monkeypatch)
        registry = home / "cache" / "registries" / "reg-a"
        registry.mkdir(parents=True)
        target = tmp_path / "junction-target"
        staging = target / _SHA_DIR / ".tmp-wf-1"
        staging.mkdir(parents=True)
        payload = staging / "keep.txt"
        payload.write_text("keep", encoding="utf-8")
        junction = registry / "_meta"
        try:
            result = subprocess.run(
                ["cmd", "/c", "mklink", "/J", str(junction), str(target)],
                capture_output=True,
                text=True,
                timeout=15,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            pytest.skip(f"junctions unavailable: {exc}")
        if result.returncode:
            pytest.skip(f"junctions unavailable: {result.stdout} {result.stderr}")

        try:
            assert junction.is_junction()
            assert prune_temp_dirs() == 0
            assert prune_temp_dirs("reg-a") == 0
            assert staging.is_dir()
            assert payload.read_text(encoding="utf-8") == "keep"
        finally:
            junction.rmdir()

    def test_prune_temp_dirs_respects_lock_held_by_another_process(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        home = _setup_conductor_home(tmp_path, monkeypatch)
        cache_base = home / "cache" / "registries"
        staging = cache_base / "_adhoc" / "acme" / "repo" / "_meta" / _SHA_DIR / ".tmp-wf-1"
        staging.mkdir(parents=True)
        (staging / "partial.yaml").write_text("x", encoding="utf-8")

        ready = home / "lock-holder.ready"
        holder = subprocess.Popen(
            [
                sys.executable,
                "-c",
                _CROSS_PROCESS_LOCK_HOLDER,
                "_adhoc/acme/repo",
                _FAKE_SHA,
                str(ready),
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
            env={**os.environ, "CONDUCTOR_HOME": str(home)},
        )
        try:
            assert holder.stdin is not None
            deadline = time.monotonic() + 15
            while not ready.exists():
                assert holder.poll() is None, "lock holder exited before becoming ready"
                assert time.monotonic() < deadline, "lock holder readiness timed out"
                time.sleep(0.01)

            assert (
                _run_cache_contender(
                    home,
                    """
                    from conductor.registry.cache import prune_temp_dirs
                    print(prune_temp_dirs())
                    """,
                )
                == "0"
            )
            assert (staging / "partial.yaml").is_file()

            holder.stdin.write("release\n")
            holder.stdin.flush()
            assert holder.wait(timeout=15) == 0
        finally:
            if holder.poll() is None:
                holder.kill()
            holder.communicate(timeout=15)

        assert prune_temp_dirs() == 1
        assert not staging.exists()
        assert (staging.parent / ".lock").is_file()

    def test_prune_temp_dirs_counts_only_successful_removals(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        import shutil

        home = _setup_conductor_home(tmp_path, monkeypatch)
        meta = home / "cache" / "registries" / "reg-a" / "_meta" / _SHA_DIR
        failing = meta / ".tmp-fails"
        vanished = meta / ".tmp-vanished"
        removable = meta / ".tmp-ok"
        for path in (failing, vanished, removable):
            path.mkdir(parents=True)

        real_rmtree = shutil.rmtree

        def _rmtree(path: Path, *args: object, **kwargs: object) -> None:
            if Path(path) == failing:
                raise PermissionError(13, "denied", str(path))
            if Path(path) == vanished:
                real_rmtree(path)
                raise FileNotFoundError(2, "gone", str(path))
            real_rmtree(path)

        monkeypatch.setattr("conductor.registry.cache.shutil.rmtree", _rmtree)

        with caplog.at_level("WARNING", logger="conductor.registry.cache"):
            assert prune_temp_dirs() == 1

        assert failing.is_dir()
        assert not removable.exists()
        warnings = [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]
        assert len(warnings) == 1
        assert ".tmp-fails" in warnings[0]

    def test_prune_temp_dirs_warns_on_inspection_errors(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        from conductor.filesystem import is_dir_strict

        home = _setup_conductor_home(tmp_path, monkeypatch)
        cache_base = home / "cache" / "registries"
        unreadable = cache_base / "reg-a" / "_meta" / _SHA_DIR / ".tmp-unreadable"
        removable = cache_base / "reg-b" / "_meta" / _SHA_DIR / ".tmp-ok"
        unreadable.mkdir(parents=True)
        removable.mkdir(parents=True)

        def _probe(path: Path) -> bool:
            if path == unreadable.parent:
                raise PermissionError(13, "denied", str(path))
            return is_dir_strict(path)

        monkeypatch.setattr("conductor.registry.cache.is_dir_strict", _probe)

        with caplog.at_level("WARNING", logger="conductor.registry.cache"):
            assert prune_temp_dirs() == 1

        assert unreadable.is_dir()
        assert not removable.exists()
        assert any("Could not inspect" in r.getMessage() for r in caplog.records)

    def test_prune_temp_dirs_warns_when_lock_cannot_be_opened(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        import contextlib

        home = _setup_conductor_home(tmp_path, monkeypatch)
        staging = home / "cache" / "registries" / "reg-a" / "_meta" / _SHA_DIR / ".tmp-wf"
        staging.mkdir(parents=True)

        @contextlib.contextmanager
        def _broken_lock(*_args: object, **_kwargs: object) -> Iterator[bool]:
            raise PermissionError(13, "denied")
            yield True  # pragma: no cover

        monkeypatch.setattr("conductor.registry.cache._cache_write_lock", _broken_lock)

        with caplog.at_level("WARNING", logger="conductor.registry.cache"):
            assert prune_temp_dirs() == 0

        assert staging.is_dir()
        assert any("Could not lock" in r.getMessage() for r in caplog.records)


class TestCacheWriteLockNonblocking:
    @pytest.mark.parametrize("error", [errno.EACCES, errno.EDEADLK])
    def test_windows_lock_contention(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, error: int
    ) -> None:
        _setup_conductor_home(tmp_path, monkeypatch)
        windows = Mock()
        windows.locking.side_effect = OSError(error, "lock contention")
        monkeypatch.setattr("conductor.registry.cache.msvcrt", windows)

        with _cache_write_lock("reg-a", _FAKE_SHA, blocking=False) as acquired:
            assert acquired is False
        windows.locking.assert_called_once_with(
            windows.locking.call_args.args[0], windows.LK_NBLCK, 1
        )

    @pytest.mark.parametrize(
        ("operation", "error"),
        [("locking", errno.EIO), ("locking", errno.EBADF), ("lseek", errno.EACCES)],
    )
    def test_windows_lock_errors_warn_during_pruning(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
        operation: str,
        error: int,
    ) -> None:
        home = _setup_conductor_home(tmp_path, monkeypatch)
        staging = home / "cache" / "registries" / "reg-a" / "_meta" / _SHA_DIR / ".tmp-wf"
        staging.mkdir(parents=True)
        windows = Mock()
        monkeypatch.setattr("conductor.registry.cache.msvcrt", windows)
        failure = OSError(error, "unexpected lock failure")
        if operation == "locking":
            windows.locking.side_effect = failure
        else:
            monkeypatch.setattr("conductor.registry.cache.os.lseek", Mock(side_effect=failure))

        with caplog.at_level("WARNING", logger="conductor.registry.cache"):
            assert prune_temp_dirs() == 0

        assert staging.is_dir()
        assert any(
            "Could not lock" in record.getMessage()
            and "unexpected lock failure" in record.getMessage()
            for record in caplog.records
        )

    def test_nonblocking_acquire_reports_free_and_busy(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        home = _setup_conductor_home(tmp_path, monkeypatch)

        _run_cache_contender(
            home,
            """
            import sys
            from conductor.registry.cache import _cache_write_lock

            with _cache_write_lock("reg-a", sys.argv[1], blocking=False) as acquired:
                assert acquired is True
                with _cache_write_lock("reg-a", sys.argv[1], blocking=False) as nested:
                    assert nested is False

            with _cache_write_lock("reg-a", sys.argv[1], blocking=False) as again:
                assert again is True
            """,
            _FAKE_SHA,
        )


# ---------------------------------------------------------------------------
# Ad-hoc fetch + resolve_and_fetch unifier
# ---------------------------------------------------------------------------


class TestFetchWorkflowAdhoc:
    """Tests for fetch_workflow_adhoc and the _adhoc cache namespace."""

    @patch("conductor.registry.cache._fetch_github")
    @patch("conductor.registry.cache.load_index")
    @patch("conductor.registry.cache.materialize_to_sha")
    @patch("conductor.registry.cache.resolve_ref")
    def test_adhoc_fetches_under_adhoc_namespace(
        self,
        mock_resolve_ref: object,
        mock_materialize: object,
        mock_load_index: object,
        mock_fetch_github: object,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Ad-hoc fetch caches under <base>/_adhoc/<owner>/<repo>/<sha>/<repo_path>."""
        from conductor.registry.cache import fetch_workflow_adhoc

        home = _setup_conductor_home(tmp_path, monkeypatch)
        mock_resolve_ref.return_value = "v1.0.0"  # type: ignore[union-attr]
        mock_materialize.return_value = _FAKE_SHA  # type: ignore[union-attr]
        mock_load_index.return_value = _make_index()  # type: ignore[union-attr]
        mock_fetch_github.side_effect = (  # type: ignore[union-attr]
            lambda entry, path, sha, dest_dir: _write_workflow_into_staging(dest_dir, path)
        )

        result = fetch_workflow_adhoc(
            owner="myorg",
            repo="workflows",
            workflow_name="qa-bot",
            ref="v1.0.0",
        )

        assert result.exists()
        assert result.name == "qa-bot.yaml"
        # Cache directory is namespaced under _adhoc/<owner>/<repo>/<sha>/<repo_path>
        expected = (
            home
            / "cache"
            / "registries"
            / "_adhoc"
            / "myorg"
            / "workflows"
            / _SHA_DIR
            / "workflows"
            / "qa-bot.yaml"
        )
        assert result == expected

    @patch("conductor.registry.cache._fetch_github")
    @patch("conductor.registry.cache.load_index")
    @patch("conductor.registry.cache.materialize_to_sha")
    @patch("conductor.registry.cache.resolve_ref")
    def test_adhoc_isolated_from_named_registry_cache(
        self,
        mock_resolve_ref: object,
        mock_materialize: object,
        mock_load_index: object,
        mock_fetch_github: object,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Same SHA fetched ad-hoc and as named-registry produces distinct caches."""
        from conductor.registry.cache import fetch_workflow_adhoc

        home = _setup_conductor_home(tmp_path, monkeypatch)
        mock_resolve_ref.return_value = "v1.0.0"  # type: ignore[union-attr]
        mock_materialize.return_value = _FAKE_SHA  # type: ignore[union-attr]
        mock_load_index.return_value = _make_index()  # type: ignore[union-attr]
        mock_fetch_github.side_effect = (  # type: ignore[union-attr]
            lambda entry, path, sha, dest_dir: _write_workflow_into_staging(dest_dir, path)
        )

        # Fetch via named registry first
        named_entry = RegistryEntry(type=RegistryType.github, source="myorg/workflows")
        named_result = fetch_workflow("official", named_entry, "qa-bot", ref="v1.0.0")

        # Fetch the same workflow via ad-hoc
        adhoc_result = fetch_workflow_adhoc(
            owner="myorg",
            repo="workflows",
            workflow_name="qa-bot",
            ref="v1.0.0",
        )

        # Both succeed but live in different cache trees
        assert named_result.parent != adhoc_result.parent
        # Sanity: named_result lives under official/, adhoc under _adhoc/myorg/workflows/
        assert (home / "cache" / "registries" / "official").exists()
        assert (home / "cache" / "registries" / "_adhoc" / "myorg" / "workflows").exists()
        # Adhoc cache path includes the _adhoc/ namespace segment; named does not.
        assert "_adhoc" in adhoc_result.relative_to(home).parts
        assert "_adhoc" not in named_result.relative_to(home).parts

    @patch("conductor.registry.cache._fetch_github")
    @patch("conductor.registry.cache.load_index")
    @patch("conductor.registry.cache.materialize_to_sha")
    @patch("conductor.registry.cache.resolve_ref")
    def test_adhoc_cache_hit_skips_fetch(
        self,
        mock_resolve_ref: object,
        mock_materialize: object,
        mock_load_index: object,
        mock_fetch_github: object,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Pre-populated ad-hoc cache returns immediately without fetching."""
        from conductor.registry.cache import fetch_workflow_adhoc

        home = _setup_conductor_home(tmp_path, monkeypatch)
        mock_resolve_ref.return_value = "v1.0.0"  # type: ignore[union-attr]
        mock_materialize.return_value = _FAKE_SHA  # type: ignore[union-attr]

        wf_path = _pre_populate_cache(
            home,
            registry_name="_adhoc/myorg/workflows",
            workflow_name="qa-bot",
            sha=_FAKE_SHA,
            workflow_repo_path="workflows/qa-bot.yaml",
            registry_source="myorg/workflows",
        )

        result = fetch_workflow_adhoc(
            owner="myorg",
            repo="workflows",
            workflow_name="qa-bot",
            ref="v1.0.0",
        )

        assert result == wf_path
        mock_fetch_github.assert_not_called()  # type: ignore[union-attr]
        mock_load_index.assert_not_called()  # type: ignore[union-attr]


class TestResolveAndFetch:
    """Tests for the resolve_and_fetch unifier dispatcher."""

    def test_file_kind_returns_path_unchanged(self, tmp_path: Path) -> None:
        from conductor.registry.cache import resolve_and_fetch
        from conductor.registry.resolver import ResolvedRef

        local = tmp_path / "wf.yaml"
        local.write_text("name: wf\n")
        ref = ResolvedRef(kind="file", path=local)
        assert resolve_and_fetch(ref) == local

    def test_file_kind_missing_path_raises(self) -> None:
        from conductor.registry.cache import resolve_and_fetch
        from conductor.registry.resolver import ResolvedRef

        ref = ResolvedRef(kind="file", path=None)
        with pytest.raises(ValueError, match="non-None path"):
            resolve_and_fetch(ref)

    @patch("conductor.registry.cache.fetch_workflow")
    def test_registry_kind_dispatches_to_fetch_workflow(
        self, mock_fetch: object, tmp_path: Path
    ) -> None:
        from conductor.registry.cache import resolve_and_fetch
        from conductor.registry.resolver import ResolvedRef

        entry = RegistryEntry(type=RegistryType.github, source="o/r")
        ref = ResolvedRef(
            kind="registry",
            workflow="qa-bot",
            registry_name="team",
            ref="v1.0.0",
            registry_entry=entry,
        )
        expected_path = tmp_path / "result.yaml"
        mock_fetch.return_value = expected_path  # type: ignore[union-attr]

        result = resolve_and_fetch(ref)

        assert result == expected_path
        mock_fetch.assert_called_once_with(  # type: ignore[union-attr]
            registry_name="team",
            registry_entry=entry,
            workflow_name="qa-bot",
            ref="v1.0.0",
            allow_network=True,
        )

    @patch("conductor.registry.cache.fetch_workflow_adhoc")
    def test_adhoc_kind_dispatches_to_fetch_workflow_adhoc(
        self, mock_fetch: object, tmp_path: Path
    ) -> None:
        from conductor.registry.cache import resolve_and_fetch
        from conductor.registry.resolver import ResolvedRef

        ref = ResolvedRef(
            kind="adhoc",
            workflow="qa-bot",
            registry_name="myorg/workflows",
            ref="v1.0.0",
            adhoc_owner="myorg",
            adhoc_repo="workflows",
        )
        expected_path = tmp_path / "result.yaml"
        mock_fetch.return_value = expected_path  # type: ignore[union-attr]

        result = resolve_and_fetch(ref)

        assert result == expected_path
        mock_fetch.assert_called_once_with(  # type: ignore[union-attr]
            owner="myorg",
            repo="workflows",
            workflow_name="qa-bot",
            ref="v1.0.0",
            allow_network=True,
        )

    def test_adhoc_kind_missing_fields_raises(self) -> None:
        from conductor.registry.cache import resolve_and_fetch
        from conductor.registry.resolver import ResolvedRef

        ref = ResolvedRef(
            kind="adhoc",
            workflow="qa-bot",
            adhoc_owner=None,  # missing!
            adhoc_repo="workflows",
        )
        with pytest.raises(ValueError, match="adhoc_owner"):
            resolve_and_fetch(ref)


# ---------------------------------------------------------------------------
# find_registry_cache_location
# ---------------------------------------------------------------------------


class TestFindRegistryCacheLocation:
    def test_named_registry(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        home = _setup_conductor_home(tmp_path, monkeypatch)
        sha_root = home / "cache" / "registries" / "official" / _SHA_DIR
        wf = sha_root / "sdd-plan" / "plan.yaml"
        wf.parent.mkdir(parents=True)
        wf.write_text("x")

        location = find_registry_cache_location(wf)
        assert location is not None
        assert location.registry_name == "official"
        assert location.sha == _SHA_DIR
        assert location.sha_root == sha_root.resolve()

    def test_adhoc_registry(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        home = _setup_conductor_home(tmp_path, monkeypatch)
        sha_root = home / "cache" / "registries" / "_adhoc" / "myorg" / "workflows" / _SHA_DIR
        wf = sha_root / "deep" / "nested" / "workflow.yaml"
        wf.parent.mkdir(parents=True)
        wf.write_text("x")

        location = find_registry_cache_location(wf)
        assert location is not None
        assert location.registry_name == "_adhoc/myorg/workflows"
        assert location.sha == _SHA_DIR
        assert location.sha_root == sha_root.resolve()

    def test_meta_dir_returns_none(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        home = _setup_conductor_home(tmp_path, monkeypatch)
        # Files inside _meta/<sha>/ are NOT a SHA-rooted mirror.
        meta_path = home / "cache" / "registries" / "official" / "_meta" / _SHA_DIR / "source.json"
        meta_path.parent.mkdir(parents=True)
        meta_path.write_text("{}")

        assert find_registry_cache_location(meta_path) is None

    def test_outside_cache_returns_none(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _setup_conductor_home(tmp_path, monkeypatch)
        outside = tmp_path / "elsewhere" / "workflow.yaml"
        outside.parent.mkdir(parents=True)
        outside.write_text("x")
        assert find_registry_cache_location(outside) is None

    def test_non_hex_sha_returns_none(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        home = _setup_conductor_home(tmp_path, monkeypatch)
        # 12 chars but not hex
        path = home / "cache" / "registries" / "official" / "ZZZZZZZZZZZZ" / "wf.yaml"
        path.parent.mkdir(parents=True)
        path.write_text("x")
        assert find_registry_cache_location(path) is None


# ---------------------------------------------------------------------------
# auto_fetch_relative_workflow (Part 2)
# ---------------------------------------------------------------------------


class TestAutoFetchRelativeWorkflow:
    """Cross-workflow relative refs like ../other/workflow.yaml."""

    @patch("conductor.registry.cache._fetch_github")
    @patch("conductor.registry.cache.load_index")
    @patch("conductor.registry.cache.materialize_to_sha")
    @patch("conductor.registry.cache.resolve_ref")
    def test_auto_fetches_sibling_workflow_in_same_registry(
        self,
        mock_resolve_ref: object,
        mock_materialize: object,
        mock_load_index: object,
        mock_fetch_github: object,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """The classic bug: parent workflow refs ../sibling/workflow.yaml."""
        home = _setup_conductor_home(tmp_path, monkeypatch)
        mock_resolve_ref.return_value = "v1.0.0"  # type: ignore[union-attr]
        mock_materialize.return_value = _FAKE_SHA  # type: ignore[union-attr]

        # Pre-populate the parent workflow (sdd-plan/plan.yaml) only.
        index = RegistryIndex(
            workflows={
                "sdd-plan": WorkflowInfo(description="", path="sdd-plan/plan.yaml"),
                "document-review": WorkflowInfo(
                    description="", path="document-review/workflow.yaml"
                ),
            }
        )
        # Pre-write the cache as if sdd-plan were already fetched.
        sha_root = home / "cache" / "registries" / "official" / _SHA_DIR
        (sha_root / "sdd-plan").mkdir(parents=True)
        (sha_root / "sdd-plan" / "plan.yaml").write_bytes(b"name: sdd-plan\n")
        meta_dir = home / "cache" / "registries" / "official" / "_meta" / _SHA_DIR
        meta_dir.mkdir(parents=True)
        (meta_dir / "source.json").write_text(
            json.dumps(
                {
                    "cache_layout_version": CACHE_LAYOUT_VERSION,
                    "registry_type": "github",
                    "source": "myorg/workflows",
                    "full_sha": _FAKE_SHA,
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
        (meta_dir / "sdd-plan.complete").write_text("")

        # Mock fetch — should be invoked for the auto-fetch of document-review.
        mock_load_index.return_value = index  # type: ignore[union-attr]
        mock_fetch_github.side_effect = (  # type: ignore[union-attr]
            lambda entry, path, sha, dest_dir: _write_workflow_into_staging(dest_dir, path)
        )

        # Simulate the engine's relative-path resolution from sdd-plan/plan.yaml.
        candidate = (sha_root / "sdd-plan" / "../document-review/workflow.yaml").resolve()
        assert not candidate.exists()  # confirms the bug pre-conditions

        fetched = auto_fetch_relative_workflow(candidate)
        assert fetched is not None
        assert fetched.exists()
        assert fetched == sha_root / "document-review" / "workflow.yaml"
        mock_fetch_github.assert_called_once()  # type: ignore[union-attr]

    def test_returns_none_when_not_in_cache(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _setup_conductor_home(tmp_path, monkeypatch)
        outside = tmp_path / "anywhere" / "wf.yaml"
        outside.parent.mkdir(parents=True)
        # Don't even create the file
        assert auto_fetch_relative_workflow(outside) is None

    def test_returns_none_when_no_metadata(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Cache root exists but no metadata → can't auto-fetch."""
        home = _setup_conductor_home(tmp_path, monkeypatch)
        sha_root = home / "cache" / "registries" / "official" / _SHA_DIR
        sha_root.mkdir(parents=True)
        candidate = sha_root / "missing" / "wf.yaml"
        assert auto_fetch_relative_workflow(candidate) is None

    def test_returns_none_when_path_not_in_index(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Cache + metadata + index exist but path doesn't match any workflow."""
        home = _setup_conductor_home(tmp_path, monkeypatch)
        _pre_populate_cache(
            home,
            registry_name="official",
            workflow_name="parent",
            sha=_FAKE_SHA,
            workflow_repo_path="parent/wf.yaml",
            registry_source="myorg/workflows",
        )
        sha_root = home / "cache" / "registries" / "official" / _SHA_DIR
        candidate = sha_root / "not-in-index" / "wf.yaml"
        assert auto_fetch_relative_workflow(candidate) is None

    def test_returns_none_when_cache_layout_version_stale(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Stale cache_layout_version in source.json should not be used."""
        home = _setup_conductor_home(tmp_path, monkeypatch)
        _pre_populate_cache(
            home,
            registry_name="official",
            workflow_name="parent",
            sha=_FAKE_SHA,
            workflow_repo_path="parent/wf.yaml",
            registry_source="myorg/workflows",
        )
        # Overwrite source.json with an older layout version.
        meta = home / "cache" / "registries" / "official" / "_meta" / _SHA_DIR
        (meta / "source.json").write_text(
            json.dumps(
                {
                    "cache_layout_version": CACHE_LAYOUT_VERSION - 1,
                    "registry_type": "github",
                    "source": "myorg/workflows",
                    "full_sha": _FAKE_SHA,
                },
                sort_keys=True,
                indent=2,
            )
        )

        sha_root = home / "cache" / "registries" / "official" / _SHA_DIR
        candidate = sha_root / "parent" / "wf.yaml"  # exists but stale meta
        # Even valid candidate path returns None — metadata is rejected.
        assert auto_fetch_relative_workflow(candidate) is None

    def test_returns_none_when_metadata_sha_does_not_match(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """source.json full_sha must agree with the on-disk SHA dir prefix."""
        home = _setup_conductor_home(tmp_path, monkeypatch)
        _pre_populate_cache(
            home,
            registry_name="official",
            workflow_name="parent",
            sha=_FAKE_SHA,
            workflow_repo_path="parent/wf.yaml",
            registry_source="myorg/workflows",
        )
        # Tamper with source.json to claim a different SHA.
        meta = home / "cache" / "registries" / "official" / "_meta" / _SHA_DIR
        (meta / "source.json").write_text(
            json.dumps(
                {
                    "cache_layout_version": CACHE_LAYOUT_VERSION,
                    "registry_type": "github",
                    "source": "myorg/workflows",
                    "full_sha": _FAKE_SHA2,  # mismatched!
                },
                sort_keys=True,
                indent=2,
            )
        )
        sha_root = home / "cache" / "registries" / "official" / _SHA_DIR
        candidate = sha_root / "parent" / "wf.yaml"
        assert auto_fetch_relative_workflow(candidate) is None


# ---------------------------------------------------------------------------
# E5-T2: SHA-keyed parse cache
# ---------------------------------------------------------------------------


class TestParsedToolsCache:
    """Tests for save_parsed_tools / load_parsed_tools (E5-T2)."""

    def _make_tools(self) -> dict[str, ParsedToolInfo]:
        from conductor.config.schema import InputDef, McpConfig

        return {
            "qa-bot": ParsedToolInfo(
                description="Simple Q&A",
                input={"question": InputDef(type="string", required=True)},
                mcp=McpConfig(mode="sync", read_only=True),
            ),
        }

    def test_round_trips(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        _setup_conductor_home(tmp_path, monkeypatch)
        tools = self._make_tools()

        save_parsed_tools("official", _FAKE_SHA, tools)
        loaded = load_parsed_tools("official", _FAKE_SHA)

        assert loaded is not None
        assert loaded["qa-bot"].description == "Simple Q&A"
        assert loaded["qa-bot"].input["question"].type == "string"
        assert loaded["qa-bot"].mcp.mode == "sync"
        assert loaded["qa-bot"].mcp.read_only is True

    def test_sentinel_written_last(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """The tools.json file exists before the tools.complete sentinel does."""
        home = _setup_conductor_home(tmp_path, monkeypatch)
        write_order: list[str] = []

        original_atomic_write = __import__(
            "conductor.registry.cache", fromlist=["_atomic_write_text"]
        )._atomic_write_text

        def _tracking_write(target: Path, text: str) -> None:
            write_order.append(target.name)
            original_atomic_write(target, text)

        monkeypatch.setattr("conductor.registry.cache._atomic_write_text", _tracking_write)

        save_parsed_tools("official", _FAKE_SHA, self._make_tools())

        assert write_order == ["tools.json", "tools.complete"]
        meta = home / "cache" / "registries" / "official" / "_meta" / _SHA_DIR
        assert (meta / "tools.json").is_file()
        assert (meta / "tools.complete").is_file()

    def test_missing_sentinel_is_a_miss(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """tools.json present without the sentinel is treated as no cache."""
        home = _setup_conductor_home(tmp_path, monkeypatch)
        meta = home / "cache" / "registries" / "official" / "_meta" / _SHA_DIR
        meta.mkdir(parents=True)
        (meta / "tools.json").write_text(
            json.dumps({"cache_layout_version": CACHE_LAYOUT_VERSION, "tools": {}}),
            encoding="utf-8",
        )
        assert load_parsed_tools("official", _FAKE_SHA) is None

    def test_missing_entirely_returns_none(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _setup_conductor_home(tmp_path, monkeypatch)
        assert load_parsed_tools("official", _FAKE_SHA) is None

    def test_cache_layout_version_bump_invalidates(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A stored cache written under an older layout version is rejected."""
        _setup_conductor_home(tmp_path, monkeypatch)
        save_parsed_tools("official", _FAKE_SHA, self._make_tools())

        with patch("conductor.registry.cache.CACHE_LAYOUT_VERSION", CACHE_LAYOUT_VERSION + 1):
            assert load_parsed_tools("official", _FAKE_SHA) is None

    def test_malformed_single_entry_is_skipped_not_fatal(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A single corrupt tool entry doesn't discard the rest of the cache."""
        home = _setup_conductor_home(tmp_path, monkeypatch)
        meta = home / "cache" / "registries" / "official" / "_meta" / _SHA_DIR
        meta.mkdir(parents=True)
        (meta / "tools.json").write_text(
            json.dumps(
                {
                    "cache_layout_version": CACHE_LAYOUT_VERSION,
                    "tools": {
                        "good": {
                            "description": "fine",
                            "input": {},
                            "mcp": {},
                        },
                        "bad": {"description": "broken"},  # missing "input"/"mcp" keys
                    },
                }
            ),
            encoding="utf-8",
        )
        (meta / "tools.complete").write_text("", encoding="utf-8")

        loaded = load_parsed_tools("official", _FAKE_SHA)
        assert loaded is not None
        assert "good" in loaded
        assert "bad" not in loaded

    def test_different_shas_are_independent(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _setup_conductor_home(tmp_path, monkeypatch)
        save_parsed_tools("official", _FAKE_SHA, self._make_tools())
        assert load_parsed_tools("official", _FAKE_SHA2) is None

    def test_workflow_named_tools_does_not_collide_with_parse_cache(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A workflow literally named 'tools' must resolve offline even
        after the SHA-keyed parse cache (tools.json/tools.complete) is
        saved for the same registry+SHA (issue #530 review finding).

        Before the fix, both the workflow's readiness marker and the parse
        cache's own sentinel lived directly in the meta dir as
        'tools.complete', so save_parsed_tools() would overwrite the
        workflow's marker with an empty-string payload and
        get_cached_workflow_path() would then treat a fully-cached
        workflow as a cache miss.
        """
        home = _setup_conductor_home(tmp_path, monkeypatch)
        wf_path = _pre_populate_cache(
            home,
            registry_name="official",
            workflow_name="tools",
            sha=_FAKE_SHA,
            workflow_repo_path="workflows/tools.yaml",
            registry_source="myorg/workflows",
        )

        # Simulate the parse cache being (re)saved for this registry+SHA
        # after the workflow was fetched — this used to clobber the
        # workflow's own readiness marker.
        save_parsed_tools("official", _FAKE_SHA, self._make_tools())

        assert get_cached_workflow_path("official", "tools", _FAKE_SHA) == wf_path

        _patch_all_github_functions_to_raise(monkeypatch)
        entry = RegistryEntry(type=RegistryType.github, source="myorg/workflows")
        result = fetch_workflow("official", entry, "tools", ref=_FAKE_SHA, allow_network=False)
        assert result == wf_path

        # The parse cache itself must still be intact too.
        loaded = load_parsed_tools("official", _FAKE_SHA)
        assert loaded is not None
        assert "qa-bot" in loaded


# ---------------------------------------------------------------------------
# E5-T3: offline ref pointer
# ---------------------------------------------------------------------------


class TestRefPointer:
    """Tests for the _refs/<slug>.json pointer (E5-T3, R2)."""

    def test_write_then_read_round_trips(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from conductor.registry.cache import _read_ref_pointer

        _setup_conductor_home(tmp_path, monkeypatch)
        _write_ref_pointer("official", "main", _FAKE_SHA)
        assert _read_ref_pointer("official", "main") == _FAKE_SHA

    def test_read_normalizes_stored_uppercase_sha_to_lowercase(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A pointer file recorded with an uppercase SHA still reads lowercase."""
        from conductor.registry.cache import _read_ref_pointer, _ref_pointer_path

        _setup_conductor_home(tmp_path, monkeypatch)
        pointer = _ref_pointer_path("official", "main")
        pointer.parent.mkdir(parents=True, exist_ok=True)
        pointer.write_text(json.dumps({"ref": "main", "sha": _FAKE_SHA.upper()}), encoding="utf-8")
        assert _read_ref_pointer("official", "main") == _FAKE_SHA

    def test_none_and_latest_share_one_pointer(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """None and 'latest' both mean 'the default branch' and share a slug."""
        from conductor.registry.cache import _read_ref_pointer

        _setup_conductor_home(tmp_path, monkeypatch)
        _write_ref_pointer("official", None, _FAKE_SHA)
        assert _read_ref_pointer("official", "latest") == _FAKE_SHA
        assert _read_ref_pointer("official", None) == _FAKE_SHA
        assert _ref_slug(None) == _ref_slug("latest") == _ref_slug("LATEST")

    def test_missing_pointer_returns_none(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from conductor.registry.cache import _read_ref_pointer

        _setup_conductor_home(tmp_path, monkeypatch)
        assert _read_ref_pointer("official", "main") is None

    def test_malformed_pointer_returns_none(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from conductor.registry.cache import _read_ref_pointer, _ref_pointer_path

        home = _setup_conductor_home(tmp_path, monkeypatch)
        pointer = _ref_pointer_path("official", "main")
        pointer.parent.mkdir(parents=True, exist_ok=True)
        pointer.write_text("not json", encoding="utf-8")
        assert _read_ref_pointer("official", "main") is None

        pointer.write_text(json.dumps({"ref": "main", "sha": "not-a-sha"}), encoding="utf-8")
        assert _read_ref_pointer("official", "main") is None
        assert home  # keep home referenced

    @pytest.mark.parametrize(
        "ref",
        ["release/1.x", "feature/foo/bar", "a/b/c", "weird\\slashes\\ref"],
    )
    def test_slug_is_safe_for_slash_bearing_refs(self, ref: str) -> None:
        """A '/'-bearing ref cannot escape the _refs directory."""
        slug = _ref_slug(ref)
        assert "/" not in slug
        assert "\\" not in slug
        assert ".." not in slug

    def test_slug_disambiguates_similar_names(self) -> None:
        """Two distinct refs that sanitize to the same characters get distinct slugs."""
        assert _ref_slug("release/1.x") != _ref_slug("release_1.x")

    def test_write_is_atomic_via_tempfile_rename(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The pointer is written via the shared atomic tempfile+rename helper."""
        _setup_conductor_home(tmp_path, monkeypatch)
        calls: list[Path] = []
        original = __import__(
            "conductor.registry.cache", fromlist=["_atomic_write_text"]
        )._atomic_write_text

        def _tracking(target: Path, text: str) -> None:
            calls.append(target)
            original(target, text)

        monkeypatch.setattr("conductor.registry.cache._atomic_write_text", _tracking)
        _write_ref_pointer("official", "main", _FAKE_SHA)
        assert len(calls) == 1
        assert calls[0].name.endswith(".json")

    def test_write_failure_is_best_effort_and_does_not_raise(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        from conductor.registry.cache import _read_ref_pointer, _ref_pointer_path

        _setup_conductor_home(tmp_path, monkeypatch)
        _write_ref_pointer("official", "main", _FAKE_SHA)
        pointer = _ref_pointer_path("official", "main")
        old_contents = pointer.read_bytes()
        monkeypatch.setattr(
            "conductor.registry.cache._atomic_write_text",
            lambda *a, **k: (_ for _ in ()).throw(OSError("disk full")),
        )
        with caplog.at_level("WARNING", logger="conductor.registry.cache"):
            _write_ref_pointer("official", "main", _FAKE_SHA2)

        assert pointer.read_bytes() == old_contents
        assert _read_ref_pointer("official", "main") == _FAKE_SHA
        assert any(
            str(pointer) in record.getMessage()
            and "main" in record.getMessage()
            and _FAKE_SHA2 in record.getMessage()
            and "disk full" in record.getMessage()
            and "offline" in record.getMessage().lower()
            for record in caplog.records
            if record.levelname == "WARNING"
        )


# ---------------------------------------------------------------------------
# E5-T4: allow_network seam
# ---------------------------------------------------------------------------


def _patch_all_github_functions_to_raise(monkeypatch: pytest.MonkeyPatch) -> None:
    """Patch every function in registry/github.py to raise, everywhere it is
    bound — github.py itself, and the copies cache.py / version_resolver.py
    imported into their own namespaces via ``from ... import ...`` at their
    own module load time. Patching only the source module would leave those
    already-bound names untouched.
    """
    import conductor.registry.cache as cache_module
    import conductor.registry.github as github_module
    import conductor.registry.version_resolver as version_resolver_module

    def _boom(*args: object, **kwargs: object) -> None:
        raise AssertionError("registry/github.py function called during offline resolution")

    function_names = [
        "fetch_file",
        "fetch_file_text",
        "list_tags",
        "get_default_branch",
        "resolve_ref_to_sha",
        "list_directory",
        "list_files_recursive",
        "parse_github_source",
    ]
    for module in (github_module, cache_module, version_resolver_module):
        for name in function_names:
            if hasattr(module, name):
                monkeypatch.setattr(module, name, _boom)


class TestFetchWorkflowAllowNetwork:
    """Tests for the allow_network seam on fetch_workflow (E5-T4)."""

    def test_offline_with_pinned_sha_ref_never_touches_network(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A ref that is already a full SHA resolves without any network call."""
        home = _setup_conductor_home(tmp_path, monkeypatch)
        wf_path = _pre_populate_cache(
            home,
            registry_name="official",
            workflow_name="qa-bot",
            sha=_FAKE_SHA,
            workflow_repo_path="workflows/qa-bot.yaml",
            registry_source="myorg/workflows",
        )
        _patch_all_github_functions_to_raise(monkeypatch)

        entry = RegistryEntry(type=RegistryType.github, source="myorg/workflows")
        result = fetch_workflow("official", entry, "qa-bot", ref=_FAKE_SHA, allow_network=False)
        assert result == wf_path

    def test_offline_with_uppercase_sha_ref_normalizes_to_lowercase(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """An uppercase SHA ref resolves against the lowercase on-disk cache."""
        home = _setup_conductor_home(tmp_path, monkeypatch)
        wf_path = _pre_populate_cache(
            home,
            registry_name="official",
            workflow_name="qa-bot",
            sha=_FAKE_SHA,
            workflow_repo_path="workflows/qa-bot.yaml",
            registry_source="myorg/workflows",
        )
        _patch_all_github_functions_to_raise(monkeypatch)

        entry = RegistryEntry(type=RegistryType.github, source="myorg/workflows")
        result = fetch_workflow(
            "official", entry, "qa-bot", ref=_FAKE_SHA.upper(), allow_network=False
        )
        assert result == wf_path

    def test_offline_with_floating_ref_uses_pointer(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A floating ref resolves through the ref pointer recorded earlier."""
        home = _setup_conductor_home(tmp_path, monkeypatch)
        wf_path = _pre_populate_cache(
            home,
            registry_name="official",
            workflow_name="qa-bot",
            sha=_FAKE_SHA,
            workflow_repo_path="workflows/qa-bot.yaml",
            registry_source="myorg/workflows",
        )
        _write_ref_pointer("official", "main", _FAKE_SHA)
        _patch_all_github_functions_to_raise(monkeypatch)

        entry = RegistryEntry(type=RegistryType.github, source="myorg/workflows")
        result = fetch_workflow("official", entry, "qa-bot", ref="main", allow_network=False)
        assert result == wf_path

    def test_offline_with_no_pointer_raises_typed_error(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A cold pointer is a typed RegistryError naming the fetch path."""
        _setup_conductor_home(tmp_path, monkeypatch)
        _patch_all_github_functions_to_raise(monkeypatch)

        entry = RegistryEntry(type=RegistryType.github, source="myorg/workflows")
        with pytest.raises(RegistryError, match="network access is not permitted"):
            fetch_workflow("official", entry, "qa-bot", ref="main", allow_network=False)

    def test_offline_with_matching_sha_but_uncached_workflow_raises(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """SHA resolves offline, but the specific workflow was never cached."""
        home = _setup_conductor_home(tmp_path, monkeypatch)
        _pre_populate_cache(
            home,
            registry_name="official",
            workflow_name="qa-bot",
            sha=_FAKE_SHA,
            workflow_repo_path="workflows/qa-bot.yaml",
            registry_source="myorg/workflows",
        )
        _patch_all_github_functions_to_raise(monkeypatch)

        entry = RegistryEntry(type=RegistryType.github, source="myorg/workflows")
        with pytest.raises(RegistryError, match="not available in the local cache"):
            fetch_workflow("official", entry, "other-workflow", ref=_FAKE_SHA, allow_network=False)

    @patch("conductor.registry.cache._fetch_github")
    @patch("conductor.registry.cache.load_index")
    @patch("conductor.registry.cache.materialize_to_sha")
    @patch("conductor.registry.cache.resolve_ref")
    def test_online_path_unchanged_and_writes_pointer(
        self,
        mock_resolve_ref: object,
        mock_materialize: object,
        mock_load_index: object,
        mock_fetch_github: object,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Acceptance: a cold cache still resolves online exactly as today,
        and additionally writes the ref pointer as a side effect."""
        from conductor.registry.cache import _read_ref_pointer

        home = _setup_conductor_home(tmp_path, monkeypatch)
        mock_resolve_ref.return_value = "v1.0.0"  # type: ignore[union-attr]
        mock_materialize.return_value = _FAKE_SHA  # type: ignore[union-attr]
        mock_load_index.return_value = _make_index()  # type: ignore[union-attr]
        mock_fetch_github.side_effect = (  # type: ignore[union-attr]
            lambda entry, path, sha, dest_dir: _write_workflow_into_staging(dest_dir, path)
        )

        entry = RegistryEntry(type=RegistryType.github, source="myorg/workflows")
        result = fetch_workflow("official", entry, "qa-bot", ref="v1.0.0")

        assert result.exists()
        assert home  # keep home referenced
        # Side effect: the ref pointer now resolves offline too.
        assert _read_ref_pointer("official", "v1.0.0") == _FAKE_SHA

    def test_path_registry_ignores_allow_network(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Path registries never touch the network regardless of the flag."""
        _setup_conductor_home(tmp_path, monkeypatch)
        registry_dir = _create_path_registry(tmp_path)
        entry = RegistryEntry(type=RegistryType.path, source=str(registry_dir))

        result = fetch_workflow("my-registry", entry, "qa-bot", ref=None, allow_network=False)
        assert result.exists()


# ---------------------------------------------------------------------------
# E5-T5 load-bearing test: warm cache resolves with github.py fully patched
# ---------------------------------------------------------------------------


class TestWarmCacheZeroNetworkIO:
    """The load-bearing E5 test (NFR1, G9, R2).

    With every function in ``registry/github.py`` patched to raise, a warm
    cache must still resolve a GitHub registry's workflow to its schema
    (input + mcp block) and its pinned SHA — for both an explicit SHA ref
    and a floating ref recorded via the E5-T3 pointer.
    """

    def _populate_warm_cache_with_schema(
        self, home: Path, *, registry_name: str, sha: str, registry_source: str
    ) -> Path:
        from conductor.config.schema import InputDef, McpConfig
        from conductor.registry.cache import _index_to_yaml

        wf_path = _pre_populate_cache(
            home,
            registry_name=registry_name,
            workflow_name="qa-bot",
            sha=sha,
            workflow_repo_path="workflows/qa-bot.yaml",
            registry_source=registry_source,
        )
        # Overwrite the cached index with a tier-1 schema: input + mcp block,
        # serialized through the real _index_to_yaml (the same function
        # fetch_workflow uses to cache a fetched index) rather than
        # handwritten YAML, so the serializer itself is exercised.
        index = RegistryIndex(
            workflows={
                "qa-bot": WorkflowInfo(
                    description="Simple Q&A",
                    path="workflows/qa-bot.yaml",
                    input={
                        "question": InputDef(
                            type="string", required=True, description="The question to ask"
                        )
                    },
                    mcp=McpConfig(expose=True, mode="sync", read_only=True),
                )
            }
        )
        meta = home / "cache" / "registries" / registry_name / "_meta" / sha[:12]
        (meta / "index.yaml").write_text(_index_to_yaml(index), encoding="utf-8")
        return wf_path

    def test_resolves_schema_and_sha_for_pinned_ref(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        home = _setup_conductor_home(tmp_path, monkeypatch)
        wf_path = self._populate_warm_cache_with_schema(
            home, registry_name="official", sha=_FAKE_SHA, registry_source="myorg/workflows"
        )
        _patch_all_github_functions_to_raise(monkeypatch)

        entry = RegistryEntry(type=RegistryType.github, source="myorg/workflows")
        result = fetch_workflow("official", entry, "qa-bot", ref=_FAKE_SHA, allow_network=False)
        assert result == wf_path

        # The schema is answerable from the warm cache alone.
        from conductor.registry.cache import _load_cached_index, _meta_dir

        idx = _load_cached_index(_meta_dir("official", _FAKE_SHA))
        assert idx is not None
        info = idx.workflows["qa-bot"]
        assert info.input["question"].type == "string"
        assert info.mcp.mode == "sync"
        assert info.mcp.read_only is True

    def test_resolves_schema_and_sha_for_floating_ref(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Same as above, but for a floating ref resolved via the pointer."""
        home = _setup_conductor_home(tmp_path, monkeypatch)
        wf_path = self._populate_warm_cache_with_schema(
            home, registry_name="official", sha=_FAKE_SHA, registry_source="myorg/workflows"
        )
        _write_ref_pointer("official", "latest", _FAKE_SHA)
        _patch_all_github_functions_to_raise(monkeypatch)

        entry = RegistryEntry(type=RegistryType.github, source="myorg/workflows")
        result = fetch_workflow("official", entry, "qa-bot", ref=None, allow_network=False)
        assert result == wf_path

        from conductor.registry.cache import _load_cached_index, _meta_dir

        idx = _load_cached_index(_meta_dir("official", _FAKE_SHA))
        assert idx is not None
        info = idx.workflows["qa-bot"]
        assert info.input["question"].required is True
        assert info.mcp.expose is True

    def test_resolves_schema_via_parse_cache_when_index_lacks_it(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Tier-2 (parse cache) hit: the cached index has no input/mcp (a
        pre-E5 index, or one the source repo simply never declared), so the
        schema can only come from the SHA-keyed parse cache written by
        :func:`save_parsed_tools`. Workflow YAML parsing must never happen —
        ``conductor.config.loader.load_config_string`` is patched to raise,
        proving the schema was served from ``tools.json`` alone.
        """
        home = _setup_conductor_home(tmp_path, monkeypatch)
        wf_path = _pre_populate_cache(
            home,
            registry_name="official",
            workflow_name="qa-bot",
            sha=_FAKE_SHA,
            workflow_repo_path="workflows/qa-bot.yaml",
            registry_source="myorg/workflows",
        )
        # Tier-1 miss: the cached index has no input/mcp for this workflow.
        from conductor.registry.cache import _index_to_yaml

        meta = home / "cache" / "registries" / "official" / "_meta" / _SHA_DIR
        plain_index = RegistryIndex(
            workflows={
                "qa-bot": WorkflowInfo(description="Simple Q&A", path="workflows/qa-bot.yaml")
            }
        )
        (meta / "index.yaml").write_text(_index_to_yaml(plain_index), encoding="utf-8")

        # Tier-2 hit: the SHA-keyed parse cache carries the schema instead.
        from conductor.config.schema import InputDef, McpConfig

        save_parsed_tools(
            "official",
            _FAKE_SHA,
            {
                "qa-bot": ParsedToolInfo(
                    description="Simple Q&A",
                    input={"question": InputDef(type="string", required=True)},
                    mcp=McpConfig(mode="sync", read_only=True),
                )
            },
        )

        _patch_all_github_functions_to_raise(monkeypatch)
        monkeypatch.setattr(
            "conductor.config.loader.load_config_string",
            lambda *a, **k: (_ for _ in ()).throw(
                AssertionError("workflow YAML must not be parsed on a tier-2 cache hit")
            ),
        )

        entry = RegistryEntry(type=RegistryType.github, source="myorg/workflows")
        result = fetch_workflow("official", entry, "qa-bot", ref=_FAKE_SHA, allow_network=False)
        assert result == wf_path

        from conductor.registry.cache import _load_cached_index, _meta_dir

        idx = _load_cached_index(_meta_dir("official", _FAKE_SHA))
        assert idx is not None
        assert idx.workflows["qa-bot"].input is None
        assert idx.workflows["qa-bot"].mcp is None

        loaded = load_parsed_tools("official", _FAKE_SHA)
        assert loaded is not None
        assert loaded["qa-bot"].input["question"].type == "string"
        assert loaded["qa-bot"].mcp.mode == "sync"
        assert loaded["qa-bot"].mcp.read_only is True


# ---------------------------------------------------------------------------
# Declared requirements (issue #690)
# ---------------------------------------------------------------------------

_ENTRY = RegistryEntry(type=RegistryType.github, source="myorg/workflows")


def _cache_root(home: Path, registry: str = "official") -> Path:
    return home / "cache" / "registries" / registry


def _requires_index(spec: dict[str, tuple[str, list[str]]]) -> RegistryIndex:
    """Build an index from ``name -> (path, requires)``."""
    return RegistryIndex(
        workflows={
            name: WorkflowInfo(path=path, requires=list(requires))
            for name, (path, requires) in spec.items()
        }
    )


class _FakeRepo:
    """Stands in for ``_fetch_github`` over a synthetic repository.

    Writes every file beneath the workflow's containing directory into the
    staging dir, mirroring the real recursive acquisition, and records each
    ``(workflow_path, sha)`` call.
    """

    def __init__(self, files: dict[str, bytes], *, fail_paths: frozenset[str] = frozenset()):
        self.files = files
        self.fail_paths = fail_paths
        self.calls: list[tuple[str, str]] = []

    def __call__(self, entry: object, workflow_path: str, sha: str, dest_dir: Path) -> None:
        self.calls.append((workflow_path, sha))
        if workflow_path in self.fail_paths:
            raise RegistryError(f"Failed to download '{workflow_path}'")
        parent = str(Path(workflow_path).parent).replace("\\", "/")
        for repo_path, content in self.files.items():
            if parent == "." or repo_path.startswith(parent + "/"):
                target = dest_dir / repo_path
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(content)

    @property
    def paths(self) -> list[str]:
        return [path for path, _ in self.calls]


_REPO_FILES: dict[str, bytes] = {
    "flows/main/workflow.yaml": b"name: main\n",
    "flows/main/scripts/run.py": b"import shared\n",
    "lib/shared/workflow.yaml": b"name: shared\n",
    "lib/shared/shared/__init__.py": b"VALUE = 1\n",
    "lib/deep/workflow.yaml": b"name: deep\n",
    "lib/deep/data.txt": b"deep data\n",
    "other/unrelated/workflow.yaml": b"name: unrelated\n",
}


def _patch_fetch(
    monkeypatch: pytest.MonkeyPatch, index: RegistryIndex, repo: _FakeRepo
) -> list[str | None]:
    """Patch ref resolution, index loading, and ``_fetch_github``."""
    load_refs: list[str | None] = []

    def _load_index(entry: object, ref: str | None = None) -> RegistryIndex:
        load_refs.append(ref)
        return index

    monkeypatch.setattr("conductor.registry.cache.resolve_ref", lambda entry, ref: ref or "main")
    monkeypatch.setattr("conductor.registry.cache.materialize_to_sha", lambda *_a: _FAKE_SHA)
    monkeypatch.setattr("conductor.registry.cache.load_index", _load_index)
    monkeypatch.setattr("conductor.registry.cache._fetch_github", repo)
    return load_refs


def _marker_map(name: str) -> dict[str, str] | None:
    return _read_readiness_marker(_sentinel_path("official", _FAKE_SHA, name))


def _tree_snapshot(root: Path) -> dict[str, tuple[bytes, int]]:
    if not root.exists():
        return {}
    return {
        str(path.relative_to(root)): (path.read_bytes(), path.stat().st_mtime_ns)
        for path in sorted(root.rglob("*"))
        if path.is_file()
    }


_THREE_LEVEL = {
    "main": ("flows/main/workflow.yaml", ["shared"]),
    "shared": ("lib/shared/workflow.yaml", ["deep"]),
    "deep": ("lib/deep/workflow.yaml", []),
    "unrelated": ("other/unrelated/workflow.yaml", []),
}


class TestRequirementClosureFetch:
    def test_colliding_names_have_independent_readiness(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import shutil

        home = _setup_conductor_home(tmp_path, monkeypatch)
        index = _requires_index(
            {
                "a_b": ("flows/siblings/plain.yaml", []),
                "a/b": ("flows/siblings/dependent.yaml", ["shared"]),
                "shared": ("lib/shared/workflow.yaml", []),
            }
        )
        repo = _FakeRepo(
            {
                "flows/siblings/plain.yaml": b"name: plain\n",
                "flows/siblings/dependent.yaml": b"name: dependent\n",
                "lib/shared/workflow.yaml": b"name: shared\n",
                "lib/shared/data.txt": b"shared data\n",
            }
        )
        _patch_fetch(monkeypatch, index, repo)

        plain = fetch_workflow("official", _ENTRY, "a_b", ref=_FAKE_SHA)
        dependent = plain.with_name("dependent.yaml")
        assert dependent.is_file()
        assert _marker_map("a_b") == {}
        assert _marker_map("a/b") is None
        assert _sentinel_path("official", _FAKE_SHA, "a_b") != _sentinel_path(
            "official", _FAKE_SHA, "a/b"
        )
        with pytest.raises(RegistryError, match="not available in the local cache"):
            fetch_workflow("official", _ENTRY, "a/b", ref=_FAKE_SHA, allow_network=False)

        assert fetch_workflow("official", _ENTRY, "a/b", ref=_FAKE_SHA) == dependent
        assert _marker_map("a_b") == {}
        assert _marker_map("a/b") == {"shared": "lib/shared/workflow.yaml"}
        shared = _cache_root(home) / _SHA_DIR / "lib/shared"
        assert (shared / "data.txt").read_bytes() == b"shared data\n"
        assert (
            fetch_workflow("official", _ENTRY, "a/b", ref=_FAKE_SHA, allow_network=False)
            == dependent
        )

        shutil.rmtree(shared)
        assert (
            fetch_workflow("official", _ENTRY, "a_b", ref=_FAKE_SHA, allow_network=False) == plain
        )
        with pytest.raises(RegistryError, match="not available in the local cache"):
            fetch_workflow("official", _ENTRY, "a/b", ref=_FAKE_SHA, allow_network=False)
        repo.fail_paths = frozenset({"lib/shared/workflow.yaml"})
        with pytest.raises(RegistryError, match="Failed to download"):
            fetch_workflow("official", _ENTRY, "a/b", ref=_FAKE_SHA)
        assert get_cached_workflow_path("official", "a/b", _FAKE_SHA) is None
        assert get_cached_workflow_path("official", "a_b", _FAKE_SHA) == plain

    @pytest.mark.parametrize("name", ["a/b", "a_b"])
    def test_ambiguous_legacy_marker_is_a_miss(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str
    ) -> None:
        home = _setup_conductor_home(tmp_path, monkeypatch)
        index = _requires_index(
            {
                "a_b": ("flows/siblings/plain.yaml", []),
                "a/b": ("flows/siblings/dependent.yaml", ["shared"]),
                "shared": ("lib/shared/workflow.yaml", []),
            }
        )
        repo = _FakeRepo(
            {
                "flows/siblings/plain.yaml": b"name: plain\n",
                "flows/siblings/dependent.yaml": b"name: dependent\n",
            }
        )
        _patch_fetch(monkeypatch, index, repo)
        fetch_workflow("official", _ENTRY, "a_b", ref=_FAKE_SHA)
        marker = _sentinel_path("official", _FAKE_SHA, "a_b")
        marker.rename(marker.with_name("a_b.complete"))
        before = _tree_snapshot(_cache_root(home))

        with pytest.raises(RegistryError, match="not available in the local cache"):
            fetch_workflow("official", _ENTRY, name, ref=_FAKE_SHA, allow_network=False)

        assert _tree_snapshot(_cache_root(home)) == before

    def test_empty_workflow_name_rejected_before_acquisition(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _setup_conductor_home(tmp_path, monkeypatch)
        _patch_all_github_functions_to_raise(monkeypatch)
        with pytest.raises(RegistryError, match="must not be empty"):
            fetch_workflow("official", _ENTRY, "", ref=_FAKE_SHA)

    @pytest.mark.parametrize("names", [["shared"], ["a/b", "a_b"], ["κοινό", " shared "]])
    def test_accepted_requirement_names_round_trip_readiness(
        self, tmp_path: Path, names: list[str]
    ) -> None:
        info = WorkflowInfo(path="flows/main.yaml", requires=names)
        requires = {name: f"lib/{n}/workflow.yaml" for n, name in enumerate(info.requires)}
        sentinel = tmp_path / "workflow.complete"
        _write_readiness_marker(sentinel, requires)
        assert _read_readiness_marker(sentinel) == requires

    def test_direct_requirement_is_fetched_at_same_sha(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        home = _setup_conductor_home(tmp_path, monkeypatch)
        index = _requires_index(
            {
                "main": ("flows/main/workflow.yaml", ["shared"]),
                "shared": ("lib/shared/workflow.yaml", []),
                "unrelated": ("other/unrelated/workflow.yaml", []),
            }
        )
        repo = _FakeRepo(_REPO_FILES)
        load_refs = _patch_fetch(monkeypatch, index, repo)

        result = fetch_workflow("official", _ENTRY, "main", ref="main")

        root = _cache_root(home) / _SHA_DIR
        assert result == (root / "flows/main/workflow.yaml").resolve()
        assert (root / "lib/shared/shared/__init__.py").read_bytes() == b"VALUE = 1\n"
        assert not (root / "other").exists()
        assert sorted(repo.paths) == ["flows/main/workflow.yaml", "lib/shared/workflow.yaml"]
        assert {sha for _, sha in repo.calls} == {_FAKE_SHA}
        assert load_refs == [_FAKE_SHA]
        assert _marker_map("main") == {"shared": "lib/shared/workflow.yaml"}
        assert _marker_map("shared") == {}
        assert _marker_map("unrelated") is None

    def test_transitive_requirements_record_their_own_maps(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        home = _setup_conductor_home(tmp_path, monkeypatch)
        repo = _FakeRepo(_REPO_FILES)
        _patch_fetch(monkeypatch, _requires_index(_THREE_LEVEL), repo)

        fetch_workflow("official", _ENTRY, "main")

        assert (_cache_root(home) / _SHA_DIR / "lib/deep/data.txt").is_file()
        assert _marker_map("main") == {
            "shared": "lib/shared/workflow.yaml",
            "deep": "lib/deep/workflow.yaml",
        }
        assert _marker_map("shared") == {"deep": "lib/deep/workflow.yaml"}
        assert _marker_map("deep") == {}
        assert get_cached_workflow_path("official", "main", _FAKE_SHA) is not None

    def test_markers_published_dependencies_first_requester_last(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import conductor.registry.cache as cache_module

        _setup_conductor_home(tmp_path, monkeypatch)
        _patch_fetch(monkeypatch, _requires_index(_THREE_LEVEL), _FakeRepo(_REPO_FILES))
        order: list[Path] = []
        original = cache_module._write_readiness_marker

        def _record(sentinel: Path, requires: dict[str, str]) -> None:
            assert (sentinel.parent.parent / "source.json").is_file()
            assert (sentinel.parent.parent / "index.yaml").is_file()
            order.append(sentinel)
            original(sentinel, requires)

        monkeypatch.setattr(cache_module, "_write_readiness_marker", _record)

        fetch_workflow("official", _ENTRY, "main")

        assert order == [
            _sentinel_path("official", _FAKE_SHA, n) for n in ("deep", "shared", "main")
        ]

    def test_cycles_and_self_references_terminate(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _setup_conductor_home(tmp_path, monkeypatch)
        index = _requires_index(
            {
                "main": ("flows/main/workflow.yaml", ["main", "shared"]),
                "shared": ("lib/shared/workflow.yaml", ["main"]),
            }
        )
        repo = _FakeRepo(_REPO_FILES)
        _patch_fetch(monkeypatch, index, repo)

        fetch_workflow("official", _ENTRY, "main")

        assert sorted(repo.paths) == ["flows/main/workflow.yaml", "lib/shared/workflow.yaml"]
        assert _marker_map("main") == {"shared": "lib/shared/workflow.yaml"}
        assert _marker_map("shared") == {"main": "flows/main/workflow.yaml"}
        assert get_cached_workflow_path("official", "shared", _FAKE_SHA) is not None

    def test_duplicate_and_diamond_requirements_fetch_each_member_once(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _setup_conductor_home(tmp_path, monkeypatch)
        files = {**_REPO_FILES, "lib/other/workflow.yaml": b"name: other\n"}
        index = _requires_index(
            {
                "main": ("flows/main/workflow.yaml", ["shared", "other", "shared"]),
                "shared": ("lib/shared/workflow.yaml", ["deep"]),
                "other": ("lib/other/workflow.yaml", ["deep"]),
                "deep": ("lib/deep/workflow.yaml", []),
            }
        )
        repo = _FakeRepo(files)
        _patch_fetch(monkeypatch, index, repo)

        fetch_workflow("official", _ENTRY, "main")

        assert sorted(repo.paths) == [
            "flows/main/workflow.yaml",
            "lib/deep/workflow.yaml",
            "lib/other/workflow.yaml",
            "lib/shared/workflow.yaml",
        ]
        assert set(_marker_map("main") or {}) == {"shared", "other", "deep"}

    def test_overlapping_directories_are_coalesced(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        home = _setup_conductor_home(tmp_path, monkeypatch)
        files = {
            "lib/workflow.yaml": b"name: lib\n",
            "lib/helper.py": b"x = 1\n",
            "lib/nested/workflow.yaml": b"name: nested\n",
            "lib/nested/data.txt": b"nested\n",
            "flows/main/workflow.yaml": b"name: main\n",
        }
        index = _requires_index(
            {
                "main": ("flows/main/workflow.yaml", ["nested", "lib"]),
                "lib": ("lib/workflow.yaml", []),
                "nested": ("lib/nested/workflow.yaml", []),
            }
        )
        repo = _FakeRepo(files)
        _patch_fetch(monkeypatch, index, repo)

        fetch_workflow("official", _ENTRY, "main")

        assert sorted(repo.paths) == ["flows/main/workflow.yaml", "lib/workflow.yaml"]
        assert (_cache_root(home) / _SHA_DIR / "lib/nested/data.txt").is_file()
        assert _marker_map("nested") == {}

    def test_covered_member_without_entrypoint_fails(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _setup_conductor_home(tmp_path, monkeypatch)
        files = {"lib/workflow.yaml": b"name: lib\n", "flows/main/workflow.yaml": b"x\n"}
        index = _requires_index(
            {
                "main": ("flows/main/workflow.yaml", ["lib", "ghost"]),
                "lib": ("lib/workflow.yaml", []),
                "ghost": ("lib/ghost/workflow.yaml", []),
            }
        )
        _patch_fetch(monkeypatch, index, _FakeRepo(files))

        with pytest.raises(RegistryError, match="ghost"):
            fetch_workflow("official", _ENTRY, "main")

        assert _marker_map("main") is None
        assert _marker_map("lib") is None

    def test_unknown_transitive_requirement_fails_before_download(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        home = _setup_conductor_home(tmp_path, monkeypatch)
        index = _requires_index(
            {
                "main": ("flows/main/workflow.yaml", ["shared"]),
                "shared": ("lib/shared/workflow.yaml", ["missing-lib"]),
            }
        )
        repo = _FakeRepo(_REPO_FILES)
        _patch_fetch(monkeypatch, index, repo)

        with pytest.raises(RegistryError) as exc_info:
            fetch_workflow("official", _ENTRY, "main")

        message = str(exc_info.value)
        assert "'shared'" in message
        assert "'missing-lib'" in message
        assert repo.calls == []
        assert not (_cache_root(home) / _SHA_DIR).exists()
        assert _marker_map("main") is None

    def test_unsafe_dependency_path_fails_before_download(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _setup_conductor_home(tmp_path, monkeypatch)
        index = _requires_index(
            {
                "main": ("flows/main/workflow.yaml", ["evil"]),
                "evil": ("../escape/workflow.yaml", []),
            }
        )
        repo = _FakeRepo(_REPO_FILES)
        _patch_fetch(monkeypatch, index, repo)

        with pytest.raises(RegistryError, match=r"'evil'.*needed by 'main'"):
            fetch_workflow("official", _ENTRY, "main")
        assert repo.calls == []

    def test_unrelated_broken_entries_do_not_block_fetch(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _setup_conductor_home(tmp_path, monkeypatch)
        index = _requires_index(
            {
                "main": ("flows/main/workflow.yaml", []),
                "broken": ("../escape.yaml", ["missing"]),
            }
        )
        repo = _FakeRepo(_REPO_FILES)
        _patch_fetch(monkeypatch, index, repo)

        assert fetch_workflow("official", _ENTRY, "main").is_file()
        assert repo.paths == ["flows/main/workflow.yaml"]

    def test_complete_dependency_is_reused(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _setup_conductor_home(tmp_path, monkeypatch)
        repo = _FakeRepo(_REPO_FILES)
        _patch_fetch(monkeypatch, _requires_index(_THREE_LEVEL), repo)

        fetch_workflow("official", _ENTRY, "shared")
        fetch_workflow("official", _ENTRY, "unrelated")
        repo.calls.clear()
        fetch_workflow("official", _ENTRY, "main")

        assert repo.paths == ["flows/main/workflow.yaml"]
        # Unrelated ready workflows are preserved.
        assert get_cached_workflow_path("official", "unrelated", _FAKE_SHA) is not None

    @pytest.mark.parametrize("stage", ["download", "promote", "metadata"])
    def test_failure_leaves_requester_and_dependencies_unready(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stage: str
    ) -> None:
        import conductor.registry.cache as cache_module

        home = _setup_conductor_home(tmp_path, monkeypatch)
        fail = frozenset({"lib/shared/workflow.yaml"}) if stage == "download" else frozenset()
        _patch_fetch(
            monkeypatch, _requires_index(_THREE_LEVEL), _FakeRepo(_REPO_FILES, fail_paths=fail)
        )

        def _boom(*_a: object, **_k: object) -> None:
            raise RegistryError(f"{stage} exploded")

        if stage == "promote":
            monkeypatch.setattr(cache_module, "_promote_staged_files", _boom)
        elif stage == "metadata":
            monkeypatch.setattr(cache_module, "_save_cached_index", _boom)

        with pytest.raises(RegistryError):
            fetch_workflow("official", _ENTRY, "main")

        for name in ("main", "shared", "deep"):
            assert not _sentinel_path("official", _FAKE_SHA, name).exists()
        leftovers = [p for p in (_cache_root(home) / "_meta").rglob(".tmp-*") if p.is_dir()]
        assert leftovers == []
        assert get_cached_workflow_path("official", "main", _FAKE_SHA) is None

    def test_identical_sha_for_floating_ref_even_if_branch_moves_later(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _setup_conductor_home(tmp_path, monkeypatch)
        repo = _FakeRepo(_REPO_FILES)
        _patch_fetch(monkeypatch, _requires_index(_THREE_LEVEL), repo)
        shas = iter([_FAKE_SHA, _FAKE_SHA2])
        monkeypatch.setattr("conductor.registry.cache.materialize_to_sha", lambda *_a: next(shas))

        fetch_workflow("official", _ENTRY, "main", ref="main")

        assert len(repo.calls) == 3
        assert {sha for _, sha in repo.calls} == {_FAKE_SHA}


class TestRequirementAwareCacheHits:
    def _fetch_all(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, _FakeRepo]:
        home = _setup_conductor_home(tmp_path, monkeypatch)
        repo = _FakeRepo(_REPO_FILES)
        _patch_fetch(monkeypatch, _requires_index(_THREE_LEVEL), repo)
        fetch_workflow("official", _ENTRY, "main")
        repo.calls.clear()
        return home, repo

    def test_missing_dependency_directory_is_a_miss_and_refetches(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import shutil

        home, repo = self._fetch_all(tmp_path, monkeypatch)
        shutil.rmtree(_cache_root(home) / _SHA_DIR / "lib" / "deep")

        assert get_cached_workflow_path("official", "main", _FAKE_SHA) is None
        assert get_cached_workflow_path("official", "shared", _FAKE_SHA) is None

        fetch_workflow("official", _ENTRY, "main")
        assert (_cache_root(home) / _SHA_DIR / "lib/deep/data.txt").is_file()
        assert "lib/deep/workflow.yaml" in repo.paths
        assert get_cached_workflow_path("official", "main", _FAKE_SHA) is not None

    def test_missing_dependency_marker_is_a_miss(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._fetch_all(tmp_path, monkeypatch)
        _sentinel_path("official", _FAKE_SHA, "deep").unlink()
        assert get_cached_workflow_path("official", "main", _FAKE_SHA) is None

    @pytest.mark.parametrize(
        "requires",
        [
            ["shared"],
            {"shared": "../escape.yaml"},
            {"shared": 1},
            {"": "lib/shared/workflow.yaml"},
            None,
        ],
        ids=["list", "unsafe-path", "non-string", "empty-name", "null"],
    )
    def test_malformed_dependency_map_is_a_miss(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, requires: object
    ) -> None:
        self._fetch_all(tmp_path, monkeypatch)
        sentinel = _sentinel_path("official", _FAKE_SHA, "main")
        sentinel.write_text(
            json.dumps({"cache_layout_version": CACHE_LAYOUT_VERSION, "requires": requires})
        )
        assert get_cached_workflow_path("official", "main", _FAKE_SHA) is None

    def test_explicit_repo_path_does_not_bypass_dependency_checks(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import shutil

        home, _repo = self._fetch_all(tmp_path, monkeypatch)
        shutil.rmtree(_cache_root(home) / _SHA_DIR / "lib" / "shared")
        assert (
            get_cached_workflow_path(
                "official", "main", _FAKE_SHA, workflow_repo_path="flows/main/workflow.yaml"
            )
            is None
        )

    def test_version_only_marker_with_fresh_metadata_refetches(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        home = _setup_conductor_home(tmp_path, monkeypatch)
        _pre_populate_cache(
            home,
            registry_name="official",
            workflow_name="main",
            sha=_FAKE_SHA,
            workflow_repo_path="flows/main/workflow.yaml",
            registry_source="myorg/workflows",
        )
        sentinel = _sentinel_path("official", _FAKE_SHA, "main")
        sentinel.write_text(json.dumps({"cache_layout_version": CACHE_LAYOUT_VERSION}))
        assert get_cached_workflow_path("official", "main", _FAKE_SHA) is None

        repo = _FakeRepo(_REPO_FILES)
        load_refs = _patch_fetch(monkeypatch, _requires_index(_THREE_LEVEL), repo)
        fetch_workflow("official", _ENTRY, "main")

        assert load_refs == [_FAKE_SHA]
        assert _marker_map("main") == {
            "shared": "lib/shared/workflow.yaml",
            "deep": "lib/deep/workflow.yaml",
        }

    def test_old_cached_index_without_requires_is_not_trusted_on_miss(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """An older binary rewrote index.yaml without `requires`; the miss
        must reload the pinned upstream index and fetch the requirement."""
        home = _setup_conductor_home(tmp_path, monkeypatch)
        _pre_populate_cache(
            home,
            registry_name="official",
            workflow_name="main",
            sha=_FAKE_SHA,
            workflow_repo_path="flows/main/workflow.yaml",
            registry_source="myorg/workflows",
        )
        _sentinel_path("official", _FAKE_SHA, "main").write_text(
            json.dumps({"cache_layout_version": CACHE_LAYOUT_VERSION})
        )
        repo = _FakeRepo(_REPO_FILES)
        load_refs = _patch_fetch(monkeypatch, _requires_index(_THREE_LEVEL), repo)

        fetch_workflow("official", _ENTRY, "main")

        assert load_refs == [_FAKE_SHA]
        assert "lib/shared/workflow.yaml" in repo.paths
        cached_index = (_cache_root(home) / "_meta" / _SHA_DIR / "index.yaml").read_text()
        assert "requires" in cached_index

    def test_marker_map_is_authoritative_over_rewritten_cached_index(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        home, _repo = self._fetch_all(tmp_path, monkeypatch)
        meta = _cache_root(home) / "_meta" / _SHA_DIR
        (meta / "index.yaml").write_text(
            "workflows:\n  main:\n    description: ''\n    path: flows/main/workflow.yaml\n"
        )
        import shutil

        shutil.rmtree(_cache_root(home) / _SHA_DIR / "lib" / "shared")
        assert get_cached_workflow_path("official", "main", _FAKE_SHA) is None

    def test_stale_metadata_cleanup_keeps_lock_file(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        home = _setup_conductor_home(tmp_path, monkeypatch)
        _pre_populate_cache(
            home,
            registry_name="official",
            workflow_name="main",
            sha=_FAKE_SHA,
            workflow_repo_path="flows/main/workflow.yaml",
            registry_source="someone-else/workflows",
        )
        meta = _cache_root(home) / "_meta" / _SHA_DIR
        lock = meta / ".lock"
        lock.touch()
        inode = lock.stat().st_ino
        repo = _FakeRepo(_REPO_FILES)
        _patch_fetch(monkeypatch, _requires_index(_THREE_LEVEL), repo)
        seen: list[int] = []

        def _checking_fetch(entry: object, path: str, sha: str, dest: Path) -> None:
            seen.append(lock.stat().st_ino)
            assert not _sentinel_path("official", _FAKE_SHA, "main").exists()
            repo(entry, path, sha, dest)

        monkeypatch.setattr("conductor.registry.cache._fetch_github", _checking_fetch)

        fetch_workflow("official", _ENTRY, "main")

        assert seen and set(seen) == {inode}
        assert json.loads((meta / "source.json").read_text())["source"] == "myorg/workflows"


def _populate_closure(home: Path, *, registry: str = "official", sha: str = _FAKE_SHA) -> None:
    """Write a complete, current-format cache for main -> shared -> deep."""
    root = home / "cache" / "registries" / registry
    for repo_path, content in _REPO_FILES.items():
        if repo_path.startswith("other/"):
            continue
        target = root / sha[:12] / repo_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)
    meta = root / "_meta" / sha[:12]
    meta.mkdir(parents=True, exist_ok=True)
    source = registry.split("/", 1)[1] if registry.startswith("_adhoc/") else "myorg/workflows"
    (meta / "source.json").write_text(
        json.dumps(
            {
                "cache_layout_version": CACHE_LAYOUT_VERSION,
                "registry_type": "github",
                "source": source,
                "full_sha": sha,
            }
        )
    )
    from conductor.registry.cache import _index_to_yaml

    (meta / "index.yaml").write_text(_index_to_yaml(_requires_index(_THREE_LEVEL)))
    maps = {
        "main": {"shared": "lib/shared/workflow.yaml", "deep": "lib/deep/workflow.yaml"},
        "shared": {"deep": "lib/deep/workflow.yaml"},
        "deep": {},
    }
    for name, requires in maps.items():
        _write_readiness_marker(_sentinel_path(registry, sha, name), requires)


class TestEnsureCachedWorkflow:
    def test_ordinary_local_path_is_unchanged(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _setup_conductor_home(tmp_path, monkeypatch)
        _patch_all_github_functions_to_raise(monkeypatch)
        local = tmp_path / "workflow.yaml"
        assert ensure_cached_workflow(local) == local

    def test_complete_snapshot_returns_without_network(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        home = _setup_conductor_home(tmp_path, monkeypatch)
        _populate_closure(home)
        _patch_all_github_functions_to_raise(monkeypatch)
        path = _cache_root(home) / _SHA_DIR / "flows/main/workflow.yaml"
        before = _tree_snapshot(_cache_root(home))

        assert ensure_cached_workflow(path) == path
        assert _tree_snapshot(_cache_root(home)) == before

    def test_incomplete_snapshot_is_refilled_at_recorded_sha(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import shutil

        home = _setup_conductor_home(tmp_path, monkeypatch)
        _populate_closure(home)
        shutil.rmtree(_cache_root(home) / _SHA_DIR / "lib")
        repo = _FakeRepo(_REPO_FILES)
        _patch_fetch(monkeypatch, _requires_index(_THREE_LEVEL), repo)
        refs: list[str | None] = []
        monkeypatch.setattr(
            "conductor.registry.cache.resolve_ref",
            lambda entry, ref: refs.append(ref) or ref,
        )
        path = _cache_root(home) / _SHA_DIR / "flows/main/workflow.yaml"

        assert ensure_cached_workflow(path) == path

        assert refs == [_FAKE_SHA]
        assert (_cache_root(home) / _SHA_DIR / "lib/shared/shared/__init__.py").is_file()
        assert get_cached_workflow_path("official", "main", _FAKE_SHA) is not None

    def test_offline_incomplete_snapshot_fails_without_mutation(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import shutil

        home = _setup_conductor_home(tmp_path, monkeypatch)
        _populate_closure(home)
        shutil.rmtree(_cache_root(home) / _SHA_DIR / "lib" / "deep")
        _patch_all_github_functions_to_raise(monkeypatch)
        before = _tree_snapshot(_cache_root(home))
        path = _cache_root(home) / _SHA_DIR / "flows/main/workflow.yaml"

        with pytest.raises(RegistryError, match="network access is not permitted"):
            ensure_cached_workflow(path, allow_network=False)
        assert _tree_snapshot(_cache_root(home)) == before

    def test_aliases_sharing_a_path_are_all_ensured(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        home = _setup_conductor_home(tmp_path, monkeypatch)
        spec = {
            **_THREE_LEVEL,
            "main-alias": ("flows/main/workflow.yaml", ["deep"]),
        }
        repo = _FakeRepo(_REPO_FILES)
        _patch_fetch(monkeypatch, _requires_index(spec), repo)
        fetch_workflow("official", _ENTRY, "main")
        assert _marker_map("main-alias") is None
        path = _cache_root(home) / _SHA_DIR / "flows/main/workflow.yaml"

        ensure_cached_workflow(path)

        assert _marker_map("main-alias") == {"deep": "lib/deep/workflow.yaml"}
        assert get_cached_workflow_path("official", "main", _FAKE_SHA) is not None

    def test_unindexed_nested_file_is_unchanged(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        home = _setup_conductor_home(tmp_path, monkeypatch)
        _populate_closure(home)
        _patch_all_github_functions_to_raise(monkeypatch)
        nested = _cache_root(home) / _SHA_DIR / "flows/main/sub/child.yaml"
        assert ensure_cached_workflow(nested) == nested

    @pytest.mark.parametrize("damage", ["missing", "malformed", "wrong-sha", "path-type"])
    def test_missing_or_invalid_provenance_is_actionable(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, damage: str
    ) -> None:
        home = _setup_conductor_home(tmp_path, monkeypatch)
        _populate_closure(home)
        _patch_all_github_functions_to_raise(monkeypatch)
        source = _cache_root(home) / "_meta" / _SHA_DIR / "source.json"
        data = json.loads(source.read_text())
        if damage == "missing":
            source.unlink()
        elif damage == "malformed":
            source.write_text("{not json")
        elif damage == "wrong-sha":
            source.write_text(json.dumps({**data, "full_sha": "c" * 40}))
        else:
            source.write_text(json.dumps({**data, "registry_type": "path"}))
        path = _cache_root(home) / _SHA_DIR / "flows/main/workflow.yaml"

        with pytest.raises(RegistryError, match="missing or invalid") as exc_info:
            ensure_cached_workflow(path)
        assert "registry reference" in (exc_info.value.suggestion or "")

    def test_adhoc_namespace_must_match_recorded_source(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        home = _setup_conductor_home(tmp_path, monkeypatch)
        _populate_closure(home, registry="_adhoc/acme/flows")
        _patch_all_github_functions_to_raise(monkeypatch)
        path = _cache_root(home, "_adhoc/acme/flows") / _SHA_DIR / "flows/main/workflow.yaml"
        assert ensure_cached_workflow(path) == path

        source = _cache_root(home, "_adhoc/acme/flows") / "_meta" / _SHA_DIR / "source.json"
        data = json.loads(source.read_text())
        source.write_text(json.dumps({**data, "source": "evil/flows"}))
        with pytest.raises(RegistryError, match="missing or invalid"):
            ensure_cached_workflow(path)

    def test_provenance_survives_failed_refill_of_older_layout(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import shutil

        home = _setup_conductor_home(tmp_path, monkeypatch)
        _populate_closure(home)
        meta = _cache_root(home) / "_meta" / _SHA_DIR
        source = meta / "source.json"
        data = json.loads(source.read_text())
        source.write_text(json.dumps({**data, "cache_layout_version": CACHE_LAYOUT_VERSION - 1}))
        shutil.rmtree(_cache_root(home) / _SHA_DIR / "lib")
        failing = _FakeRepo(_REPO_FILES, fail_paths=frozenset({"lib/shared/workflow.yaml"}))
        _patch_fetch(monkeypatch, _requires_index(_THREE_LEVEL), failing)
        path = _cache_root(home) / _SHA_DIR / "flows/main/workflow.yaml"

        with pytest.raises(RegistryError):
            ensure_cached_workflow(path)
        retained = json.loads(source.read_text())
        assert retained["source"] == "myorg/workflows"
        assert retained["full_sha"] == _FAKE_SHA

        monkeypatch.setattr("conductor.registry.cache._fetch_github", _FakeRepo(_REPO_FILES))
        assert ensure_cached_workflow(path) == path
        assert get_cached_workflow_path("official", "main", _FAKE_SHA) is not None

    def test_file_dispatcher_uses_ensure(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from conductor.registry.cache import resolve_and_fetch
        from conductor.registry.resolver import ResolvedRef

        home = _setup_conductor_home(tmp_path, monkeypatch)
        _populate_closure(home)
        _sentinel_path("official", _FAKE_SHA, "deep").unlink()
        _patch_all_github_functions_to_raise(monkeypatch)
        path = _cache_root(home) / _SHA_DIR / "flows/main/workflow.yaml"

        with pytest.raises(RegistryError, match="incomplete"):
            resolve_and_fetch(ResolvedRef(kind="file", path=path), allow_network=False)
