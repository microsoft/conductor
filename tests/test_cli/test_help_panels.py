"""Tests for the top-level CLI help-panel grouping (issue #275).

Verifies the hybrid command surface: hot-path verbs stay flat while the long
tail is grouped under noun sub-apps, all organised into ``rich_help_panel``
sections. Help output is rendered at a pinned width so panel titles do not
wrap on narrow CI terminals.
"""

from __future__ import annotations

import click
import pytest
import typer
from typer.testing import CliRunner

from conductor.cli.app import app

runner = CliRunner()

# Pinned width so Rich renders panel titles on a single header line.
_WIDE = {"COLUMNS": "200"}


class TestHelpPanels:
    """The root ``--help`` groups commands into the expected panels."""

    def test_all_panel_titles_present(self) -> None:
        result = runner.invoke(app, ["--help"], env=_WIDE)
        assert result.exit_code == 0
        for panel in (
            "Run & Recover",
            "Author & Inspect",
            "Interact",
            "State",
            "Environment",
        ):
            assert panel in result.output

    def test_flat_commands_listed(self) -> None:
        result = runner.invoke(app, ["--help"], env=_WIDE)
        assert result.exit_code == 0
        for cmd in (
            "run",
            "resume",
            "status",
            "stop",
            "replay",
            "validate",
            "show",
            "update",
            "doctor",
        ):
            assert cmd in result.output

    def test_noun_groups_listed(self) -> None:
        result = runner.invoke(app, ["--help"], env=_WIDE)
        assert result.exit_code == 0
        for group in ("gate", "checkpoint", "registry", "fleet", "mcp", "service", "provider"):
            assert group in result.output

    def test_commands_mapped_to_correct_panels(self) -> None:
        """Each command sits under its designated panel (structural check).

        Asserting the ``rich_help_panel`` mapping directly catches a
        miscategorised command that a presence-only check would miss, and is
        immune to help-output width wrapping.
        """
        group = typer.main.get_command(app)
        ctx = click.Context(group)
        expected = {
            "run": "Run & Recover",
            "resume": "Run & Recover",
            "status": "Run & Recover",
            "stop": "Run & Recover",
            "replay": "Run & Recover",
            "fleet": "Run & Recover",
            "service": "Run & Recover",
            "validate": "Author & Inspect",
            "show": "Author & Inspect",
            "gate": "Interact",
            "guide": "Interact",
            "checkpoint": "State",
            "registry": "Environment",
            "plugin": "Environment",
            "mcp": "Environment",
            "provider": "Environment",
            "update": "Environment",
            "doctor": "Environment",
        }
        for name, panel in expected.items():
            cmd = group.get_command(ctx, name)
            assert cmd is not None, f"{name} should be registered"
            assert cmd.rich_help_panel == panel, f"{name} should be under {panel!r}"


class TestNounGroupBareInvocation:
    """Invoking a noun group with no subcommand shows usage, not a crash."""

    @pytest.mark.parametrize(
        "args, child", [(["provider"], "apple"), (["provider", "apple"], "setup")]
    )
    def test_provider_groups_show_usage(self, args: list[str], child: str) -> None:
        result = runner.invoke(app, args, env=_WIDE)
        assert result.exit_code == 2
        assert "Usage" in result.output and child in result.output

    def test_gate_bare_invocation_shows_usage(self) -> None:
        result = runner.invoke(app, ["gate"], env=_WIDE)
        assert result.exit_code == 2
        assert "Usage" in result.output

    def test_checkpoint_bare_invocation_shows_usage(self) -> None:
        result = runner.invoke(app, ["checkpoint"], env=_WIDE)
        assert result.exit_code == 2
        assert "Usage" in result.output

    def test_plugin_bare_invocation_shows_usage(self) -> None:
        result = runner.invoke(app, ["plugin"], env=_WIDE)
        assert result.exit_code == 2
        assert "Usage" in result.output

    def test_service_bare_invocation_shows_usage(self) -> None:
        result = runner.invoke(app, ["service"], env=_WIDE)
        assert result.exit_code == 2
        assert "Usage" in result.output

    def test_mcp_bare_invocation_shows_usage(self) -> None:
        result = runner.invoke(app, ["mcp"], env=_WIDE)
        assert result.exit_code == 2
        assert "Usage" in result.output


class TestNounGroupHelp:
    """Each noun group's own ``--help`` renders its description and subcommands."""

    def test_gate_group_help(self) -> None:
        result = runner.invoke(app, ["gate", "--help"], env=_WIDE)
        assert result.exit_code == 0
        assert "Interact with human gates in running workflows." in result.output
        assert "respond" in result.output

    def test_checkpoint_group_help(self) -> None:
        result = runner.invoke(app, ["checkpoint", "--help"], env=_WIDE)
        assert result.exit_code == 0
        assert "Inspect workflow checkpoints." in result.output
        assert "list" in result.output

    def test_mcp_group_help(self) -> None:
        result = runner.invoke(app, ["mcp", "--help"], env=_WIDE)
        assert result.exit_code == 0
        assert "Expose Conductor workflows as MCP tools over stdio." in result.output
        assert "serve" in result.output

    def test_service_group_help(self) -> None:
        result = runner.invoke(app, ["service", "--help"], env=_WIDE)
        assert result.exit_code == 0
        assert "Keep monitor workflows running in the background" in result.output
        for sub in (
            "install",
            "status",
            "validate",
            "trigger",
            "pause",
            "resume",
            "stop",
            "start",
            "uninstall",
            "run",
        ):
            assert sub in result.output

    @pytest.mark.parametrize(
        "sub",
        [
            "install",
            "status",
            "validate",
            "trigger",
            "pause",
            "resume",
            "stop",
            "start",
            "uninstall",
            "run",
        ],
    )
    def test_service_subcommand_help(self, sub: str) -> None:
        result = runner.invoke(app, ["service", sub, "--help"], env=_WIDE)
        assert result.exit_code == 0, result.output
        assert "Usage" in result.output


class TestDeprecatedAliasesHidden:
    """The deprecated aliases are still invokable but hidden from ``--help``."""

    def test_aliases_registered_but_hidden(self) -> None:
        group = typer.main.get_command(app)
        ctx = click.Context(group)
        for alias in ("checkpoints", "gate-respond"):
            cmd = group.get_command(ctx, alias)
            assert cmd is not None, f"{alias} should still be invokable"
            assert cmd.hidden is True, f"{alias} should be hidden from --help"

    def test_canonical_targets_visible(self) -> None:
        group = typer.main.get_command(app)
        ctx = click.Context(group)
        for name in ("checkpoint", "gate"):
            cmd = group.get_command(ctx, name)
            assert cmd is not None
            assert cmd.hidden is False
