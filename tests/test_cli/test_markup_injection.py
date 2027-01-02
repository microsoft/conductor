"""End-to-end markup safety across the CLI and gates (issue #406).

``tests/test_console.py`` covers the primitives. This file drives the real
commands and handlers, because the primitives being correct says nothing about
whether a given call site actually uses them — which is precisely how #387
fixed ``cli/run.py`` and still left ``title=`` broken in the function it
changed, and how two commands written the same week reintroduced the pattern.

Every value here is one a user or a fetched third-party repository can supply:
a workflow ``name:``, a for-each key derived from agent output, a PID file
stem, a plugin or marketplace name from a cloned checkout.

Both failure modes are asserted throughout. A crash-only suite cannot tell a
correct fix from one that silently deletes the value, and the silent half is
the one that ships unnoticed.
"""

from __future__ import annotations

import importlib
import io
import json
import sys
from pathlib import Path
from unittest.mock import patch

import pytest
from typer.testing import CliRunner

from conductor.cli.app import app
from conductor.console import make_console

# ``conductor.cli.app`` binds a Typer named ``app`` at module scope, so a
# plain ``import conductor.cli.app as _app_module`` resolves to the Typer
# rather than the module. Same trap documented in test_doctor.py.
_app_module = importlib.import_module("conductor.cli.app")

runner = CliRunner()


@pytest.fixture(autouse=True)
def _fixed_width(monkeypatch: pytest.MonkeyPatch) -> None:
    """Render at a fixed width regardless of the developer's terminal.

    These tests assert that a bracketed value survives *rendering*, so a
    narrow terminal wrapping a table cell reports a markup regression that did
    not happen. ``tests/test_cli/test_doctor.py`` pins the app consoles for
    the same reason; pinning ``COLUMNS`` covers the commands that build their
    own console too.
    """
    monkeypatch.setenv("COLUMNS", "200")
    monkeypatch.setenv("CONDUCTOR_NO_UPDATE_CHECK", "1")
    # The CLI's consoles are module-level, so they take their width at import
    # time and ``COLUMNS`` alone does not reach them.
    monkeypatch.setattr(_app_module, "output_console", make_console(width=200))
    monkeypatch.setattr(_app_module, "console", make_console(stderr=True, width=200))


# ``/``-leading tokens raise MarkupError; the rest are silently deleted.
CRASHING = "[/etc/x]"
DELETED = "[dim]"


def _write_workflow(path: Path, name: str) -> Path:
    path.write_text(
        "workflow:\n"
        f'  name: "{name}"\n'
        '  entry_point: "start"\n'
        "agents:\n"
        '  - name: "start"\n'
        "    type: script\n"
        '    command: "echo"\n'
        '    args: ["hi"]\n',
        encoding="utf-8",
    )
    return path


def test_apple_setup_renders_install_path_and_failure() -> None:
    path = Path(f"helper{DELETED}")
    with patch("conductor.providers._apple.build.install", return_value=path):
        result = runner.invoke(app, ["provider", "apple", "setup"])
    assert result.exit_code == 0
    assert str(path) in result.output
    assert "conductor doctor --provider apple --check" in result.output

    with patch("conductor.providers._apple.build.install", side_effect=OSError(CRASHING)):
        result = runner.invoke(app, ["provider", "apple", "setup"])
    assert result.exit_code == 1
    assert CRASHING in result.output
    assert "Installed" not in result.output


class TestValidateRendersWorkflowNames:
    """The lead repro: ``conductor validate`` died on a bracketed name."""

    @pytest.mark.parametrize("name", [f"probe {CRASHING} name", f"probe {DELETED} name"])
    def test_bracketed_workflow_name_survives(self, tmp_path: Path, name: str) -> None:
        wf = _write_workflow(tmp_path / "wf.yaml", name)
        result = runner.invoke(app, ["validate", str(wf)])
        assert result.exit_code == 0, result.output
        assert name in result.output

    def test_bracketed_description_survives(self, tmp_path: Path) -> None:
        wf = tmp_path / "wf.yaml"
        wf.write_text(
            "workflow:\n"
            '  name: "wf"\n'
            f'  description: "handles {CRASHING} paths"\n'
            '  entry_point: "start"\n'
            "agents:\n"
            '  - name: "start"\n'
            "    type: script\n"
            '    command: "echo"\n'
            '    args: ["hi"]\n',
            encoding="utf-8",
        )
        result = runner.invoke(app, ["validate", str(wf)])
        assert result.exit_code == 0, result.output
        assert f"handles {CRASHING} paths" in result.output

    @pytest.mark.parametrize("agent_name", [f"step{CRASHING}", f"step{DELETED}"])
    def test_bracketed_agent_name_survives_the_agents_table(
        self, tmp_path: Path, agent_name: str
    ) -> None:
        wf = tmp_path / "wf.yaml"
        wf.write_text(
            "workflow:\n"
            '  name: "wf"\n'
            f'  entry_point: "{agent_name}"\n'
            "agents:\n"
            f'  - name: "{agent_name}"\n'
            "    type: script\n"
            '    command: "echo"\n'
            '    args: ["hi"]\n',
            encoding="utf-8",
        )
        result = runner.invoke(app, ["validate", str(wf)])
        assert result.exit_code == 0, result.output
        assert agent_name in result.output


class TestShowRendersWorkflowNames:
    """``conductor show`` prints the same fields through ``output_console``."""

    @pytest.mark.parametrize("name", [f"probe {CRASHING} name", f"probe {DELETED} name"])
    def test_bracketed_workflow_name_survives(self, tmp_path: Path, name: str) -> None:
        wf = _write_workflow(tmp_path / "wf.yaml", name)
        result = runner.invoke(app, ["show", str(wf)])
        assert result.exit_code == 0, result.output
        assert name in result.output


class TestStatusAndStopRenderWorkflowNames:
    """``conductor status`` (#389) was written against the unfixed pattern.

    The crash mode is unreachable here — the value is a path *stem*, which
    cannot contain ``/`` — but corruption still damages the name a user reads
    to pick a port for ``conductor stop``.
    """

    @pytest.fixture()
    def pid_dir(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
        runs = tmp_path / "runs"
        runs.mkdir()
        monkeypatch.setattr("conductor.cli.pid.pid_dir", lambda: runs)
        # `stop` discovers via conductor.fleet.records (CONDUCTOR_HOME-aware),
        # so redirecting pid_dir() alone would read the developer's real runs.
        home = tmp_path / "home"
        home.mkdir()
        monkeypatch.setenv("CONDUCTOR_HOME", str(home))
        # Issue #399: the hardcoded ``pid: 610745`` below must never be
        # misidentified as this test process's own run by a coincidental
        # ancestor PID, which would make this markup test flaky.
        monkeypatch.setattr("conductor.cli.self_run.own_run_pids", lambda: frozenset())
        return runs

    def _write_pid(self, pid_dir: Path, stem: str) -> None:
        (pid_dir / f"{stem}-8124.pid").write_text(
            json.dumps(
                {
                    "pid": 610745,
                    "port": 8124,
                    "workflow": f"/tmp/{stem}.yaml",
                    "url": "http://127.0.0.1:8124",
                    "started_at": "2026-01-01T00:00:00Z",
                    "run_id": "a1b2c3d4",
                }
            ),
            encoding="utf-8",
        )

    def test_status_shows_the_whole_workflow_name(self, pid_dir: Path) -> None:
        self._write_pid(pid_dir, f"report {DELETED} run")
        with patch("conductor.cli.pid.is_process_alive", return_value=True):
            result = runner.invoke(app, ["status"])
        assert result.exit_code == 0, result.output
        assert f"report {DELETED} run" in result.output

    def test_stop_listing_shows_the_whole_workflow_name(self, pid_dir: Path) -> None:
        self._write_pid(pid_dir, f"report {DELETED} run")
        self._write_pid(pid_dir, "other")
        with patch("conductor.cli.pid.is_process_alive", return_value=True):
            result = runner.invoke(app, ["stop"])
        assert f"report {DELETED} run" in result.output


class TestForEachIterationIdentitySurvives:
    """``verbose_log_section``'s panel title — corrupted on every run today.

    The engine rewrites a for-each member's name to ``<agent>[<key>]`` so
    interleaved verbose output can be attributed to one iteration. A key from
    ``key_by:`` is agent-derived, so a lowercase key erased exactly the
    identity the qualified name exists to carry, and a ``/`` key killed the run
    from a logging call. ``is_verbose()``/``is_full()`` both default true, so
    this is a plain ``conductor run``.
    """

    KEYS = ["0", "task1", "kpi-7", "docs/a.md", "/etc/x", "#42", "user@host"]

    @pytest.mark.parametrize("key", KEYS)
    def test_console_panel_title_keeps_the_key(self, key: str) -> None:
        from conductor.cli import run as run_module

        title = f"Prompt for 'review[{key}]'"
        with (
            patch("conductor.cli.app.is_verbose", return_value=True),
            patch("conductor.cli.app.is_full", return_value=True),
            run_module._verbose_console.capture() as captured,
        ):
            run_module.verbose_log_section(title, "body")
        assert "".join(title.split()) in "".join(captured.get().split())

    @pytest.mark.parametrize("key", KEYS)
    def test_file_panel_title_keeps_the_key(self, tmp_path: Path, key: str) -> None:
        """The file sink has no verbosity gate, so it is live on ``--log-file``."""
        from conductor.cli import run as run_module

        log = tmp_path / "run.log"
        title = f"Prompt for 'review[{key}]'"
        try:
            run_module.init_file_logging(log)
            with (
                patch("conductor.cli.app.is_verbose", return_value=False),
                patch("conductor.cli.app.is_full", return_value=False),
            ):
                run_module.verbose_log_section(title, "body")
        finally:
            run_module.close_file_logging()
        written = "".join(log.read_text(encoding="utf-8").split())
        assert "".join(title.split()) in written

    def test_every_iteration_renders_a_distinct_title(self) -> None:
        """The regression in one assertion: all titles used to read the same."""
        from conductor.cli import run as run_module

        rendered = []
        for key in ["task1", "task2", "task3"]:
            with (
                patch("conductor.cli.app.is_verbose", return_value=True),
                patch("conductor.cli.app.is_full", return_value=True),
                run_module._verbose_console.capture() as captured,
            ):
                run_module.verbose_log_section(f"Prompt for 'review[{key}]'", "body")
            rendered.append("".join(captured.get().split()))
        assert len(set(rendered)) == 3


class TestDialogRendersAgentNames:
    """``gates/dialog.py`` builds a Panel title from the same qualified name."""

    @pytest.mark.parametrize("key", ["task1", "kpi-7", "#42", "user@host", "/etc/x", "0"])
    def test_dialog_opening_renders_the_agent_name_in_body_and_title(self, key: str) -> None:
        """Render for real rather than inspecting a mocked ``Panel``.

        Reading ``str(panel.title)`` off a ``MagicMock`` cannot see this bug: a
        regressed f-string title is a ``str`` that still *contains* the name,
        so the assertion holds while the rendered output has the name deleted.
        Rendering also covers the ``Panel`` body, which carries the same name.

        The name appears twice — once in the "Dialog Mode" body and once as the
        question panel's title — so ``count >= 2`` is what isolates the title.
        A plain ``in`` would be satisfied by the body alone.
        """
        from conductor.config.schema import AgentDef
        from conductor.console import make_console
        from conductor.gates.dialog import DialogHandler

        buf = io.StringIO()
        handler = DialogHandler(console=make_console(file=buf, width=300, no_color=True))
        agent = AgentDef(name=f"review[{key}]", prompt="p")

        handler._display_dialog_start(agent, {"out": 1}, "question?")

        rendered = "".join(buf.getvalue().split())
        needle = "".join(f"review[{key}]".split())
        assert rendered.count(needle) >= 2, rendered


class TestErrorPanelsRenderExceptionText:
    """``print_error`` titles and bodies carry arbitrary exception text."""

    @pytest.mark.parametrize("message", [f"cannot read {CRASHING}", f"cannot read {DELETED}"])
    def test_exception_message_survives(self, message: str) -> None:
        from conductor.cli.app import console, print_error

        with console.capture() as captured:
            print_error(RuntimeError(message))
        assert "".join(message.split()) in "".join(captured.get().split())

    def test_error_type_survives_in_the_title(self) -> None:
        """``error_type`` defaults to the class name, which is the title."""
        from conductor.cli.app import console, print_error
        from conductor.exceptions import ConductorError

        class Weird(ConductorError):
            @property
            def error_type(self) -> str:
                return f"Weird{CRASHING}Type"

        with console.capture() as captured:
            print_error(Weird("boom"))
        assert f"Weird{CRASHING}Type" in "".join(captured.get().split())


class TestPrintErrorSurvivesBlockingIOError:
    """``print_error`` must not let a stderr write failure mask the real error (#543).

    stderr can be a non-blocking pipe with a slow or absent reader; error
    teardown/recovery reusing the same unguarded console printing meant a
    ``BlockingIOError`` from *reporting* the failure replaced the failure
    itself.
    """

    def test_blocking_io_error_on_conductor_error_does_not_propagate(self) -> None:
        from conductor.cli.app import print_error
        from conductor.exceptions import ConfigurationError

        with patch("conductor.cli.app.console.print", side_effect=BlockingIOError(11, "eagain")):
            print_error(ConfigurationError("bad config"))  # must not raise

    def test_blocking_io_error_on_generic_error_does_not_propagate(self) -> None:
        from conductor.cli.app import print_error

        with patch("conductor.cli.app.console.print", side_effect=BlockingIOError(11, "eagain")):
            print_error(RuntimeError("boom"))  # must not raise

    def test_other_write_errors_still_propagate(self) -> None:
        """Only ``BlockingIOError`` is swallowed; print_error is not a blanket try/except."""
        from conductor.cli.app import print_error

        with (
            patch("conductor.cli.app.console.print", side_effect=ValueError("unrelated")),
            pytest.raises(ValueError, match="unrelated"),
        ):
            print_error(RuntimeError("boom"))


class TestFetchedPluginMetadataRenders:
    """#398 made these strings third-party rather than the author's own YAML.

    ``conductor plugin list`` and ``conductor validate`` render plugin,
    marketplace, skill and subagent names read out of a cloned repository.
    """

    @pytest.mark.parametrize(
        "marker",
        [
            pytest.param(
                CRASHING,
                marks=pytest.mark.skipif(
                    sys.platform == "win32",
                    reason="'/' is a path separator on Windows, so 'plug[/etc/x]' becomes "
                    "three nested directories rather than one named component. Rich's "
                    "crashing form is a closing tag and needs the slash, so this marker "
                    "cannot exist inside a Windows path at all. The escaping it checks is "
                    "covered there by the 10 non-path CRASHING cases in this module.",
                ),
            ),
            DELETED,
        ],
    )
    def test_plugin_path_survives_the_report(self, tmp_path: Path, marker: str) -> None:
        """The plugin *root* is rendered, and a path can contain brackets.

        The plugin *name* cannot — it is charset-validated against
        ``[A-Za-z0-9_.-]+`` because it is joined into the CLI's
        delimiter-separated tool list — so the path and the MCP server name
        are the reachable surfaces here.
        """
        root = tmp_path / f"plug{marker}"
        (root / ".claude-plugin").mkdir(parents=True)
        (root / ".claude-plugin" / "plugin.json").write_text(
            json.dumps({"name": "acme", "description": "d", "version": "1.0.0"}),
            encoding="utf-8",
        )
        (root / "agents").mkdir()
        (root / "agents" / "review.agent.md").write_text(
            "---\nname: review\ndescription: reviews things\n---\n\nBody.\n",
            encoding="utf-8",
        )

        wf = tmp_path / "wf.yaml"
        wf.write_text(
            "workflow:\n"
            '  name: "wf"\n'
            '  entry_point: "start"\n'
            "  runtime:\n"
            "    provider: copilot\n"
            # json.dumps rather than an f-string: a YAML double-quoted scalar
            # processes backslash escapes, so a Windows tmp_path interpolated
            # raw makes "C:\\Users" read as the Unicode escape \\U and the
            # fixture fails to parse. YAML is a superset of JSON, so JSON
            # string escaping produces a valid scalar on every platform.
            f"    plugins: [{json.dumps(str(root))}]\n"
            "agents:\n"
            '  - name: "start"\n'
            '    prompt: "hi"\n'
            "    output:\n"
            "      answer:\n"
            "        type: string\n",
            encoding="utf-8",
        )

        result = runner.invoke(app, ["validate", str(wf)])
        assert result.exit_code == 0, result.output
        rendered = "".join(result.output.split())
        assert f"plug{marker}" in rendered
        assert "acme:review" in rendered

    @pytest.mark.parametrize("message", [f"bad manifest {CRASHING}", f"bad manifest {DELETED}"])
    def test_plugin_error_text_survives_the_report(self, message: str) -> None:
        """``str(exc)`` from the plugin layer reaches a markup-parsing sink."""
        from conductor.cli.app import console, print_error
        from conductor.plugins.errors import PluginManifestError

        with console.capture() as captured:
            print_error(PluginManifestError(message))
        assert "".join(message.split()) in "".join(captured.get().split())


class TestTyperHelpDocumentsRegistrySyntax:
    """Typer renders help through its own rich console, which parses markup.

    ``[@registry]`` starts with ``@``, so rich read it as a tag and deleted
    it: every command that accepts a registry reference documented the syntax
    as plain ``name``, and it appears nowhere else in ``--help``.
    """

    @pytest.mark.parametrize("command", ["run", "resume", "validate", "show"])
    def test_registry_reference_syntax_is_visible(self, command: str) -> None:
        result = runner.invoke(app, [command, "--help"])
        assert result.exit_code == 0, result.output
        rendered = "".join(result.output.split())
        assert "name[@registry][@version]" in rendered


class TestGateResponseRendersServerPayloads:
    """``conductor gate respond`` prints a ``detail`` string from the API."""

    @pytest.mark.parametrize("detail", [f"bad {CRASHING}", f"bad {DELETED}"])
    def test_server_detail_survives(self, detail: str) -> None:
        import httpx

        from conductor.cli.gate import console

        response = httpx.Response(409, json={"error": detail})
        status = httpx.Response(
            200,
            json={"waiting": True, "agent_name": "a", "prompt_id": "a:1"},
            request=httpx.Request("GET", "http://127.0.0.1:8080/api/gate-status"),
        )
        with (
            patch("httpx.get", return_value=status),
            patch("httpx.post", return_value=response),
            console.capture() as captured,
        ):
            result = runner.invoke(
                app, ["gate", "respond", "--port", "8080", "--choice", "ok", "--agent", "a"]
            )
        assert result.exit_code == 1
        assert detail in captured.get()


class TestServiceCommandsRenderRuntimeValues:
    """``conductor service`` prints paths, errors and monitor state it does not control."""

    @pytest.fixture(autouse=True)
    def _wide_service_consoles(self, monkeypatch: pytest.MonkeyPatch) -> None:
        service_module = importlib.import_module("conductor.cli.service")
        monkeypatch.setattr(service_module, "output_console", make_console(width=300))
        monkeypatch.setattr(service_module, "console", make_console(stderr=True, width=300))
        monkeypatch.setattr(
            "conductor.service.platforms.get_manager",
            lambda *a, **k: pytest.fail("no service manager in markup tests"),
        )

    @pytest.mark.parametrize("marker", [CRASHING, DELETED])
    def test_validate_shows_bracketed_paths(self, tmp_path: Path, marker: str) -> None:
        config = tmp_path / "service.yaml"
        config.write_text(
            f"monitors:\n  mon:\n    workflow: './{marker}/wf.yaml'\n", encoding="utf-8"
        )
        result = runner.invoke(app, ["service", "validate", str(config)])
        assert result.exit_code == 0, result.output
        # The path is printed resolved, so Windows shows the marker with backslashes.
        assert str(Path(marker)) in "".join(result.output.split())

    @pytest.mark.parametrize("marker", [CRASHING, DELETED])
    def test_validate_error_text_survives(self, tmp_path: Path, marker: str) -> None:
        config = tmp_path / "service.yaml"
        config.write_text(f"monitors:\n  mon:\n    workflow: x\n    '{marker}': 1\n")
        result = runner.invoke(app, ["service", "validate", str(config)])
        assert result.exit_code == 1
        assert marker in "".join(result.output.split())

    @pytest.mark.parametrize("marker", [CRASHING, DELETED])
    def test_status_shows_bracketed_errors(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, marker: str
    ) -> None:
        from conductor.service.config import conductor_home, config_path, service_dir
        from conductor.service.state import MonitorState, ServiceState, StateStore
        from conductor.service.supervisor import Inventory

        monkeypatch.setattr(
            "conductor.service.adapter.CliServiceAdapter.discover",
            lambda self, known=(): Inventory(runs=[]),
        )
        monkeypatch.setattr(
            "conductor.cli.service._manager_status",
            lambda problems: {"manager": "m", "installed": False, "enabled": None, "running": None},
        )
        home = conductor_home()
        home.mkdir(parents=True, exist_ok=True)
        config_path(home).write_text("monitors:\n  mon:\n    workflow: ./wf.yaml\n")
        StateStore(service_dir(home) / "state.json").save(
            ServiceState(monitors={"mon": MonitorState(last_error=f"launch failed {marker}")})
        )
        result = runner.invoke(app, ["service", "status"])
        assert result.exit_code == 0, result.output
        assert f"launchfailed{marker}" in "".join(result.output.split())

    @pytest.mark.parametrize("marker", [CRASHING, DELETED])
    @pytest.mark.parametrize("action", ["trigger", "pause", "resume"])
    def test_control_commands_show_bracketed_names_and_diagnostics(
        self, monkeypatch: pytest.MonkeyPatch, marker: str, action: str
    ) -> None:
        from conductor.service.control import ControlResponse, ControlResult

        responses = [
            ControlResult(ok=True, outcome="paused", message=f"done {marker}"),
            ControlResult.refused("blocked", f"refused {marker}"),
            ControlResult(ok=False, outcome="unknown", code="indeterminate", message=marker),
        ]
        for response in responses:
            monkeypatch.setattr(
                "conductor.service.control.submit",
                lambda sdir, act, monitor, _r=response, **kw: ControlResponse(
                    act, monitor, None, _r
                ),
            )
            result = runner.invoke(app, ["service", action, f"mon{marker}"])
            assert result.exit_code == (0 if response.ok else 1), result.output
            flat = "".join(result.output.split())
            assert f"mon{marker}" in flat and marker in flat.replace(f"mon{marker}", "", 1)

    @pytest.mark.parametrize("marker", [CRASHING, DELETED])
    def test_control_command_without_supervisor_keeps_a_bracketed_name(self, marker: str) -> None:
        result = runner.invoke(app, ["service", "trigger", f"x{marker}"])
        assert result.exit_code == 1
        assert f"x{marker}" in "".join(result.output.split())
        assert "conductorservicestart" in "".join(result.output.split())
