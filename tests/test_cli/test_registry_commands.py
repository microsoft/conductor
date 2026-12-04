"""Tests for the ``conductor registry`` CLI subcommand group."""

from __future__ import annotations

import importlib
import io
import json
import re
from pathlib import Path
from unittest.mock import patch

import pytest
from typer.testing import CliRunner

from conductor.cli.app import app
from conductor.console import make_console
from conductor.registry.config import RegistriesConfig, RegistryEntry, RegistryType, save_config
from conductor.registry.index import RegistryIndex, WorkflowInfo

runner = CliRunner()
_ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")
registry_module = importlib.import_module("conductor.cli.registry")


@pytest.fixture(autouse=True)
def _isolate_config(monkeypatch: pytest.MonkeyPatch, tmp_path: pytest.TempPathFactory) -> None:  # type: ignore[type-arg]
    """Point CONDUCTOR_HOME to a temp directory so tests don't touch real config."""
    monkeypatch.setenv("CONDUCTOR_HOME", str(tmp_path))


# ---------------------------------------------------------------------------
# Help
# ---------------------------------------------------------------------------


class TestRegistryHelp:
    """Verify the registry subcommand group is wired up."""

    def test_registry_help(self) -> None:
        result = runner.invoke(app, ["registry", "--help"])
        assert result.exit_code == 0
        assert "registry" in result.output.lower()
        # All subcommands should be listed
        for cmd in ("list", "add", "remove", "set-default", "update", "show"):
            assert cmd in result.output


# ---------------------------------------------------------------------------
# list (no registries)
# ---------------------------------------------------------------------------


class TestListEmpty:
    """Listing when no registries are configured."""

    def test_list_no_registries(self) -> None:
        result = runner.invoke(app, ["registry", "list"])
        assert result.exit_code == 0
        assert "No registries configured" in result.output


# ---------------------------------------------------------------------------
# add / list
# ---------------------------------------------------------------------------


class TestAddAndList:
    """Adding registries and listing them."""

    def test_add_registry(self) -> None:
        result = runner.invoke(app, ["registry", "add", "team", "acme/workflows"])
        assert result.exit_code == 0
        assert "team" in result.output
        assert "added" in result.output

    def test_add_with_default(self) -> None:
        result = runner.invoke(app, ["registry", "add", "team", "acme/workflows", "--default"])
        assert result.exit_code == 0
        assert "default" in result.output.lower()

    def test_add_duplicate_name(self) -> None:
        runner.invoke(app, ["registry", "add", "dup", "acme/workflows"])
        result = runner.invoke(app, ["registry", "add", "dup", "acme/other"])
        assert result.exit_code == 1
        assert "already exists" in result.output

    def test_list_after_add(self) -> None:
        runner.invoke(app, ["registry", "add", "myteam", "acme/workflows", "--default"])
        result = runner.invoke(app, ["registry", "list"])
        assert result.exit_code == 0
        assert "myteam" in result.output
        assert "acme/workflows" in result.output
        assert "✓" in result.output  # default marker


class TestListEncoding:
    @staticmethod
    def _save_registries(*, default: str | None) -> None:
        save_config(
            RegistriesConfig(
                default=default,
                registries={
                    "primary": RegistryEntry(type=RegistryType.github, source="acme/primary"),
                    "secondary": RegistryEntry(type=RegistryType.github, source="acme/secondary"),
                },
            )
        )

    @staticmethod
    def _list_on_stream(
        monkeypatch: pytest.MonkeyPatch, encoding: str, *, errors: str = "strict"
    ) -> str:
        monkeypatch.setenv("CONDUCTOR_NO_UPDATE_CHECK", "1")
        buffer = io.BytesIO()
        stream = io.TextIOWrapper(buffer, encoding=encoding, errors=errors, newline="")
        monkeypatch.setattr(registry_module, "output_console", make_console(file=stream, width=200))
        result = runner.invoke(app, ["registry", "list"])
        stream.flush()
        assert result.exception is None, repr(result.exception)
        assert result.exit_code == 0
        return buffer.getvalue().decode(encoding)

    @pytest.mark.parametrize(
        ("encoding", "errors", "marker"),
        [
            ("cp1252", "strict", "OK"),
            ("cp1252", "surrogateescape", "OK"),
            ("ascii", "strict", "OK"),
            ("utf-8", "strict", "✓"),
            ("gb18030", "strict", "✓"),
        ],
    )
    def test_list_default_marker_uses_output_encoding(
        self, monkeypatch: pytest.MonkeyPatch, encoding: str, errors: str, marker: str
    ) -> None:
        self._save_registries(default="primary")
        output = self._list_on_stream(monkeypatch, encoding, errors=errors)
        primary = next(line for line in output.splitlines() if "acme/primary" in line)
        secondary = next(line for line in output.splitlines() if "acme/secondary" in line)
        assert "primary" in primary and "github" in primary
        assert "secondary" in secondary and "github" in secondary
        assert primary.rsplit(primary.lstrip()[0], 2)[1].strip() == marker
        assert output.count(marker) == 1
        assert secondary.rsplit(secondary.lstrip()[0], 2)[1].strip() == ""

    def test_list_without_default_has_blank_markers(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self._save_registries(default=None)
        output = self._list_on_stream(monkeypatch, "cp1252")
        for source in ("acme/primary", "acme/secondary"):
            row = next(line for line in output.splitlines() if source in line)
            assert row.rsplit(row.lstrip()[0], 2)[1].strip() == ""
        assert "OK" not in output and "✓" not in output

    def test_list_resolves_marker_again_for_each_console(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._save_registries(default="primary")
        for encoding, marker in (("cp1252", "OK"), ("utf-8", "✓"), ("cp1252", "OK")):
            output = self._list_on_stream(monkeypatch, encoding)
            assert output.count(marker) == 1


# ---------------------------------------------------------------------------
# list <name> (workflows)
# ---------------------------------------------------------------------------


class TestListWorkflows:
    """Listing workflows in a specific registry (index mocked)."""

    def test_list_workflows(self) -> None:
        runner.invoke(app, ["registry", "add", "team", "acme/workflows"])

        mock_index = RegistryIndex(
            workflows={
                "qa-bot": WorkflowInfo(description="QA helper", path="qa/bot.yaml"),
                "summarizer": WorkflowInfo(description="Summarize docs", path="summarizer.yaml"),
            }
        )

        with (
            patch("conductor.cli.registry.load_index", return_value=mock_index),
            patch(
                "conductor.cli.registry.list_tags",
                return_value=["v2.0.0", "v1.5.0", "v1.4.0", "v1.3.0", "v1.2.0", "v1.1.0"],
            ),
        ):
            result = runner.invoke(app, ["registry", "list", "team"])

        assert result.exit_code == 0
        assert "qa-bot" in result.output
        assert "summarizer" in result.output
        assert "Latest tags:" in result.output
        assert "v2.0.0" in result.output
        assert "..." in result.output  # >5 tags → truncation indicator

    def test_list_workflows_unknown_registry(self) -> None:
        result = runner.invoke(app, ["registry", "list", "nope"])
        assert result.exit_code == 1
        assert "not found" in result.output


# ---------------------------------------------------------------------------
# remove
# ---------------------------------------------------------------------------


class TestRemove:
    """Removing registries."""

    def test_remove_existing(self) -> None:
        runner.invoke(app, ["registry", "add", "removeme", "acme/workflows"])
        result = runner.invoke(app, ["registry", "remove", "removeme"])
        assert result.exit_code == 0
        assert "removed" in result.output

        # Should be gone now
        result = runner.invoke(app, ["registry", "list"])
        assert "removeme" not in result.output

    def test_remove_nonexistent(self) -> None:
        result = runner.invoke(app, ["registry", "remove", "ghost"])
        assert result.exit_code == 1
        assert "not found" in result.output


# ---------------------------------------------------------------------------
# set-default
# ---------------------------------------------------------------------------


class TestSetDefault:
    """Setting the default registry."""

    def test_set_default(self) -> None:
        runner.invoke(app, ["registry", "add", "first", "acme/a"])
        runner.invoke(app, ["registry", "add", "second", "acme/b"])
        result = runner.invoke(app, ["registry", "set-default", "second"])
        assert result.exit_code == 0
        assert "second" in result.output

        # Verify via list
        result = runner.invoke(app, ["registry", "list"])
        assert "✓" in result.output

    def test_set_default_nonexistent(self) -> None:
        result = runner.invoke(app, ["registry", "set-default", "nope"])
        assert result.exit_code == 1
        assert "not found" in result.output


# ---------------------------------------------------------------------------
# show
# ---------------------------------------------------------------------------


class TestShow:
    """Showing registry details."""

    def test_show_registry(self) -> None:
        runner.invoke(app, ["registry", "add", "team", "acme/workflows", "--default"])

        mock_index = RegistryIndex(
            workflows={
                "qa-bot": WorkflowInfo(description="QA helper", path="qa/bot.yaml"),
            }
        )

        with (
            patch("conductor.cli.registry.load_index", return_value=mock_index),
            patch("conductor.cli.registry.list_tags", return_value=["v1.0.0"]),
        ):
            result = runner.invoke(app, ["registry", "show", "team"])

        assert result.exit_code == 0
        assert "team" in result.output
        assert "acme/workflows" in result.output
        assert "qa-bot" in result.output
        assert "QA helper" in result.output
        assert "Latest tags:" in result.output
        assert "v1.0.0" in result.output
        assert "conductor show" in result.output

    def test_show_unknown_registry(self) -> None:
        result = runner.invoke(app, ["registry", "show", "missing"])

        assert result.exit_code == 1
        assert "not found" in result.output


# ---------------------------------------------------------------------------
# update
# ---------------------------------------------------------------------------

_SHA_A = "a" * 40
_SHA_B = "b" * 40


def _cache_base(home: Path) -> Path:
    return home / "cache" / "registries"


def _populate_snapshot(namespace_root: Path, sha: str, *, staging: bool = False) -> None:
    """Write a realistic cached snapshot (payload + metadata) for one SHA."""
    workflow = namespace_root / sha[:12] / "workflows" / "poller" / "workflow.yaml"
    workflow.parent.mkdir(parents=True, exist_ok=True)
    workflow.write_text(f"name: poller-{sha[:4]}\n", encoding="utf-8")
    script = workflow.parent / "scripts" / "poll.py"
    script.parent.mkdir(parents=True, exist_ok=True)
    script.write_text("print('poll')\n", encoding="utf-8")
    meta = namespace_root / "_meta" / sha[:12]
    (meta / "workflows").mkdir(parents=True, exist_ok=True)
    (meta / "source.json").write_text(json.dumps({"full_sha": sha}), encoding="utf-8")
    (meta / "index.yaml").write_text("workflows: {}\n", encoding="utf-8")
    (meta / "workflows" / "poller.complete").write_text("{}", encoding="utf-8")
    (meta / "tools.json").write_text("{}", encoding="utf-8")
    (meta / ".lock").write_bytes(b"\0")
    refs = namespace_root / "_meta" / "_refs"
    refs.mkdir(parents=True, exist_ok=True)
    (refs / "_default.json").write_text(json.dumps({"ref": None, "sha": sha}), encoding="utf-8")
    if staging:
        (meta / ".tmp-poller-orphan").mkdir()


def _tree(root: Path) -> dict[str, bytes]:
    """Return every regular file below *root* keyed by its relative POSIX path."""
    return {
        path.relative_to(root).as_posix(): path.read_bytes()
        for path in sorted(root.rglob("*"))
        if path.is_file()
    }


def _populate_cache(home: Path) -> Path:
    """Populate named, ad-hoc and unconfigured snapshots across two SHAs."""
    base = _cache_base(home)
    for sha in (_SHA_A, _SHA_B):
        _populate_snapshot(base / "team", sha)
        _populate_snapshot(base / "other", sha)
        _populate_snapshot(base / "_adhoc" / "acme" / "workflows", sha)
        _populate_snapshot(base / "unconfigured", sha)
    return base


class TestUpdate:
    """Updating registry indexes refreshes them without evicting snapshots."""

    def test_update_single_refreshes_index_and_keeps_snapshots(self, tmp_path: Path) -> None:
        runner.invoke(app, ["registry", "add", "team", "acme/workflows"])
        base = _populate_cache(tmp_path)
        before = _tree(base)

        with patch(
            "conductor.cli.registry.load_index", return_value=RegistryIndex(workflows={})
        ) as mock_load:
            result = runner.invoke(app, ["registry", "update", "team"])

        assert result.exit_code == 0, result.output
        assert "Registry 'team' index re-fetched and validated" in result.output
        assert "not persisted; cached ref pointers unchanged" in " ".join(result.output.split())
        assert "Pruned" not in result.output
        mock_load.assert_called_once_with(
            RegistryEntry(type=RegistryType.github, source="acme/workflows")
        )
        assert _tree(base) == before

    def test_update_all_keeps_named_adhoc_and_unconfigured_snapshots(self, tmp_path: Path) -> None:
        runner.invoke(app, ["registry", "add", "team", "acme/workflows"])
        runner.invoke(app, ["registry", "add", "other", "acme/other"])
        base = _populate_cache(tmp_path)
        before = _tree(base)

        with patch(
            "conductor.cli.registry.load_index", return_value=RegistryIndex(workflows={})
        ) as mock_load:
            result = runner.invoke(app, ["registry", "update"])

        assert result.exit_code == 0, result.output
        assert "Registry 'team' index re-fetched and validated" in result.output
        assert "Registry 'other' index re-fetched and validated" in result.output
        assert [call.args[0].source for call in mock_load.call_args_list] == [
            "acme/workflows",
            "acme/other",
        ]
        assert _tree(base) == before

    def test_update_keeps_snapshots_when_index_refresh_fails(self, tmp_path: Path) -> None:
        from conductor.registry.errors import RegistryError

        runner.invoke(app, ["registry", "add", "team", "acme/workflows"])
        base = _populate_cache(tmp_path)
        before = _tree(base)

        for argv in (["registry", "update", "team"], ["registry", "update"]):
            with patch(
                "conductor.cli.registry.load_index",
                side_effect=RegistryError("GitHub unavailable"),
            ):
                result = runner.invoke(app, argv)

            assert result.exit_code == 1
            assert "GitHub unavailable" in result.output
            assert _tree(base) == before

    def test_update_nonexistent(self, tmp_path: Path) -> None:
        base = _populate_cache(tmp_path)
        before = _tree(base)

        with patch("conductor.cli.registry.load_index") as mock_load:
            result = runner.invoke(app, ["registry", "update", "nope"])

        assert result.exit_code == 1
        assert "not found" in result.output
        mock_load.assert_not_called()
        assert _tree(base) == before

    def test_update_no_registries(self, tmp_path: Path) -> None:
        base = _populate_cache(tmp_path)
        (base / "unconfigured" / "_meta" / _SHA_A[:12] / ".tmp-orphan").mkdir()
        before = _tree(base)

        result = runner.invoke(app, ["registry", "update"])

        assert result.exit_code == 0
        assert "No registries configured" in result.output
        assert _tree(base) == before
        assert (base / "unconfigured" / "_meta" / _SHA_A[:12] / ".tmp-orphan").is_dir()

    def test_update_help_describes_retained_snapshots(self) -> None:
        result = runner.invoke(app, ["registry", "update", "--help"])

        assert result.exit_code == 0
        # CI forces color, so strip ANSI codes Rich inserts around wrapped lines.
        output = " ".join(_ANSI_RE.sub("", result.output).split())
        assert "without removing cached workflows" in output
        assert "Cached workflow snapshots are kept" in output
        assert "without persisting it or advancing cached ref pointers" in output
        assert "does not prime offline resolution" in output
        assert "clear" not in output.lower()


# ---------------------------------------------------------------------------
# update: tmp dir pruning
# ---------------------------------------------------------------------------


class TestUpdatePrunesTempDirs:
    def test_update_prunes_staging_dirs(self, tmp_path: Path) -> None:
        runner.invoke(app, ["registry", "add", "team", "acme/workflows"])

        cache_base = _cache_base(tmp_path)
        staging = cache_base / "team" / "_meta" / _SHA_A[:12] / ".tmp-wf-123"
        staging.mkdir(parents=True)
        (staging / "partial.yaml").write_text("x", encoding="utf-8")
        # A `.tmp-*` directory in the mirrored snapshot path is workflow payload.
        payload = cache_base / "team" / "wf" / ".tmp-orphan"
        payload.mkdir(parents=True)
        snapshot_payload = cache_base / "team" / _SHA_A[:12] / "workflows" / ".tmp-data"
        snapshot_payload.mkdir(parents=True)

        with patch("conductor.cli.registry.load_index", return_value=RegistryIndex(workflows={})):
            result = runner.invoke(app, ["registry", "update", "team"])

        assert result.exit_code == 0, result.output
        assert not staging.exists()
        assert payload.is_dir()
        assert snapshot_payload.is_dir()
        assert "Pruned 1 stale .tmp-* directories." in result.output

    def test_update_all_prunes_named_and_adhoc_staging(self, tmp_path: Path) -> None:
        runner.invoke(app, ["registry", "add", "team", "acme/workflows"])
        base = _cache_base(tmp_path)
        _populate_snapshot(base / "team", _SHA_A, staging=True)
        _populate_snapshot(base / "_adhoc" / "acme" / "workflows", _SHA_B, staging=True)
        expected = {
            path: content
            for path, content in _tree(base).items()
            if ".tmp-poller-orphan" not in path
        }

        with patch("conductor.cli.registry.load_index", return_value=RegistryIndex(workflows={})):
            result = runner.invoke(app, ["registry", "update"])

        assert result.exit_code == 0, result.output
        assert "Pruned 2 stale .tmp-* directories." in result.output
        assert not list(base.rglob(".tmp-poller-orphan"))
        assert _tree(base) == expected

    def test_update_scoped_prune_leaves_other_namespaces(self, tmp_path: Path) -> None:
        runner.invoke(app, ["registry", "add", "team", "acme/workflows"])
        base = _cache_base(tmp_path)
        _populate_snapshot(base / "team", _SHA_A, staging=True)
        _populate_snapshot(base / "_adhoc" / "acme" / "workflows", _SHA_B, staging=True)

        with patch("conductor.cli.registry.load_index", return_value=RegistryIndex(workflows={})):
            result = runner.invoke(app, ["registry", "update", "team"])

        assert result.exit_code == 0, result.output
        assert "Pruned 1 stale .tmp-* directories." in result.output
        assert not (base / "team" / "_meta" / _SHA_A[:12] / ".tmp-poller-orphan").exists()
        adhoc_meta = base / "_adhoc" / "acme" / "workflows" / "_meta" / _SHA_B[:12]
        assert (adhoc_meta / ".tmp-poller-orphan").is_dir()

    def test_update_no_prune_message_when_zero(self) -> None:
        runner.invoke(app, ["registry", "add", "team", "acme/workflows"])

        with patch("conductor.cli.registry.load_index", return_value=RegistryIndex(workflows={})):
            result = runner.invoke(app, ["registry", "update", "team"])

        assert result.exit_code == 0
        assert "Pruned" not in result.output


# ---------------------------------------------------------------------------
# _format_latest_tags: error surfacing
# ---------------------------------------------------------------------------


class TestFormatLatestTagsErrors:
    def test_format_latest_tags_surfaces_registry_error_message(self) -> None:
        from conductor.registry.errors import RegistryError
        from conductor.registry.index import RegistryIndex, WorkflowInfo

        runner.invoke(app, ["registry", "add", "team", "acme/workflows"])

        mock_index = RegistryIndex(
            workflows={"qa-bot": WorkflowInfo(description="QA helper", path="qa/bot.yaml")},
        )

        with (
            patch("conductor.cli.registry.load_index", return_value=mock_index),
            patch(
                "conductor.cli.registry.list_tags",
                side_effect=RegistryError("rate limit"),
            ),
        ):
            result = runner.invoke(app, ["registry", "list", "team"])

        assert result.exit_code == 0
        assert "rate limit" in result.output
        assert "unavailable" in result.output

    def test_format_latest_tags_surfaces_http_error_class(self) -> None:
        import httpx

        from conductor.registry.index import RegistryIndex, WorkflowInfo

        runner.invoke(app, ["registry", "add", "team", "acme/workflows"])

        mock_index = RegistryIndex(
            workflows={"qa-bot": WorkflowInfo(description="QA helper", path="qa/bot.yaml")},
        )

        with (
            patch("conductor.cli.registry.load_index", return_value=mock_index),
            patch(
                "conductor.cli.registry.list_tags",
                side_effect=httpx.ConnectError("boom"),
            ),
        ):
            result = runner.invoke(app, ["registry", "list", "team"])

        assert result.exit_code == 0
        assert "ConnectError" in result.output
