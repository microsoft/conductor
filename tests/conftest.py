"""Pytest configuration and shared fixtures for Conductor tests.

This module contains fixtures used across multiple test modules. It also
defines a collection hook (``pytest_collection_modifyitems``) that auto-skips
tests carrying an opt-in marker unless explicitly selected via ``-m`` — see its
docstring and issues #326 / #331 for the full rationale.
"""

import re
import sys
import tempfile
from collections.abc import Iterator
from pathlib import Path
from typing import cast

import pytest

# Enables the `pytester` fixture used by tests/test_config/test_real_api_marker.py
# and tests/test_config/test_install_scripts_marker.py to exercise this file's
# collection hook via an inner pytest run.
pytest_plugins = ["pytester"]

# Marker names that are opt-in by default: unless the caller's `-m`
# expression explicitly references one of these (by name, as a whole word),
# tests carrying it are skipped rather than executed. See the function
# docstring below for the full rationale and per-invocation behavior.
_OPT_IN_MARKER_NAMES = ("real_api", "install_scripts", "kubernetes_integration")


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    """Make opt-in markers skip by default unless named in ``-m``.

    Without this hook, nothing deselects tests carrying one of
    ``_OPT_IN_MARKER_NAMES`` unless the caller's ``-m`` expression already
    references that marker name (as CI/release workflows do). These markers
    gate tests that can reach out and disrupt the *host* environment:
    ``real_api`` spawns real Copilot/Claude subprocesses (issue #326);
    ``install_scripts`` drives the install scripts' host-wide
    process-killing ``--auto-stop`` path (issue #331); and
    ``kubernetes_integration`` creates a real kind cluster. The first two can
    collide with and kill a live ``conductor run --web-bg`` session.

    A plain ``pytest`` or ``pytest -m "not performance"`` never mentions any
    opt-in marker, so all are only caught by this hook. The official
    ``make test`` and CI commands explicitly deselect them as defense in depth.

    For each marker name, if the caller's ``-m`` expression already
    references it (e.g. ``-m real_api`` / ``-m install_scripts`` to opt in,
    or the default suite's full exclusion expression), pytest's own
    marker-expression evaluation already produces the correct
    selection/deselection, so this hook steps aside for that marker.
    """
    marker_expr = config.getoption("markexpr") or ""
    for mark_name in _OPT_IN_MARKER_NAMES:
        # Matches the marker name as a whole word (not merely a substring)
        # inside the `-m` expression, e.g. "install_scripts", "not
        # install_scripts", "not real_api and not performance" all match for
        # their respective marker; "install_scripts_other" does not.
        if re.search(rf"\b{re.escape(mark_name)}\b", marker_expr):
            continue  # explicitly referenced; pytest's own evaluation handles it

        skip = pytest.mark.skip(reason=f"{mark_name} test: opt in with -m {mark_name}")
        for item in items:
            if mark_name in item.keywords:
                item.add_marker(skip)


@pytest.fixture(autouse=True)
def _isolate_event_log_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Redirect ``tempfile.gettempdir()`` to this test's own ``tmp_path`` for
    *every* test, not just the ones that already know to isolate it.

    ``conductor.fleet.retention.event_log_root()`` (and every other caller
    of ``tempfile.gettempdir()`` -- ``engine/event_log.py``,
    ``cli/bg_runner.py``) resolve ``$TMPDIR/conductor/`` from this same
    function. Since Fleet Manager E5, ``run_workflow_async`` /
    ``resume_workflow_async`` call ``maybe_prune_event_logs()`` on startup
    with retention *enabled by default* (``keep_last = 200``) -- without
    this guard, any test that drives those functions (directly, or via a
    CLI command) prunes the *developer's actual* ``$TMPDIR/conductor/``,
    permanently deleting real ``conductor replay`` material. This was
    reproduced empirically: planting sentinel logs in the real
    ``/tmp/conductor`` and running a single wiring test alone deleted two of
    them.

    Returns pytest's own ``tmp_path`` verbatim (not a nested subdirectory
    of it) so that any other code in the same test which independently
    builds a path under ``tmp_path`` and compares it against
    ``tempfile.gettempdir()`` (e.g. ``mcp/manager.py``'s spill-dir
    symlink policy, which checks ``spill_dir.is_relative_to(temp_root)``)
    still sees a consistent root -- a nested subdirectory would make such
    paths spuriously "outside" the patched temp root and change behavior
    unrelated to this guard's purpose.

    An autouse fixture here means no future test needs to remember to
    isolate this itself. Tests that need a specific isolated root (e.g.
    ``tests/test_fleet/test_retention.py``'s own ``temp_root`` fixture) can
    still patch ``tempfile.gettempdir`` again themselves -- the later
    ``monkeypatch.setattr`` simply wins, and both this fixture and theirs
    ultimately point at a location under pytest's own ``tmp_path``, never
    the real system temp directory.
    """
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path))
    for name in ("TMPDIR", "TEMP", "TMP"):
        monkeypatch.setenv(name, str(tmp_path))


@pytest.fixture(autouse=True)
def _isolate_run_records_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Redirect both run-record directories away from the developer's real home.

    The sibling guard above closes the ``$TMPDIR/conductor/`` leak; this one
    closes the ``~/.conductor/runs/`` half, which is the more destructive of
    the two. ``conductor.fleet.records.read_run_records()`` is a *pruning*
    reader: it deletes any record it judges corrupt, identity-mismatched, or
    owned by a dead PID. Anything that reaches it -- ``conductor stop``,
    ``fleet list``, the TUI poll, and ``retention.prune_event_logs()`` via
    ``_live_event_log_paths()`` -- therefore deletes the developer's *live*
    run records unless both directories are redirected.

    Both are needed because they resolve differently on purpose:
    ``records.run_records_dir()`` honors ``CONDUCTOR_HOME``, while
    ``cli.pid.pid_dir()`` deliberately does not (legacy ``.pid`` files must
    stay readable at their original, unredirected location). Redirecting only
    one leaves the other pointing at the real home, which is what
    ``tests/test_fleet/test_retention.py`` did.

    ``CONDUCTOR_HOME`` is set rather than patching ``run_records_dir``
    itself, so a test that sets the variable for its own purposes still
    wins -- patching the function would make that variable inert.
    """
    monkeypatch.setenv("CONDUCTOR_HOME", str(tmp_path / "conductor-home"))

    legacy_pid_dir = tmp_path / "legacy-pid-dir"

    def _isolated_pid_dir() -> Path:
        legacy_pid_dir.mkdir(parents=True, exist_ok=True)
        return legacy_pid_dir

    monkeypatch.setattr("conductor.cli.pid.pid_dir", _isolated_pid_dir)


@pytest.fixture
def fixtures_dir() -> Path:
    """Return the path to the test fixtures directory."""
    return Path(__file__).parent / "fixtures"


@pytest.fixture
def sample_workflow_yaml() -> str:
    """Return a minimal valid workflow YAML for testing."""
    return """\
workflow:
  name: test-workflow
  description: A test workflow
  entry_point: agent1

agents:
  - name: agent1
    model: gpt-4
    prompt: "Hello, world!"
    routes:
      - to: $end
"""


@pytest.fixture
def tmp_workflow_file(tmp_path: Path, sample_workflow_yaml: str) -> Path:
    """Create a temporary workflow YAML file."""
    workflow_file = tmp_path / "test-workflow.yaml"
    workflow_file.write_text(sample_workflow_yaml)
    return workflow_file


@pytest.fixture(autouse=True)
def _isolated_runs_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Point ``conductor.rundir.runs_dir()`` at ``tmp_path`` for every test.

    ``conductor.rundir.runs_dir()`` backs both the PID registry
    (``cli/pid.py``) and the dashboard token file (``web/auth.py``, issue
    #397); several call paths (``conductor gate respond`` / ``guide`` /
    the graceful-kill rung of ``conductor stop``, and ``WebDashboard.start``/
    ``stop``) read or write it when no explicit ``--token``/env var is
    supplied. Making this autouse and global — rather than the four
    hand-copied per-file versions it replaces — closes the gap where a test
    module that never opted in (``test_markup_injection.py``) read the
    developer's real ``~/.conductor/runs`` and, on a machine with a live
    dashboard, its live token.

    Install the guard before every test, but only create the directory on
    the first lookup so tests that never use the registry do no filesystem work.
    """
    runs_dir = tmp_path / "runs_isolated_for_tests"
    real_home_runs_dir = Path.home() / ".conductor" / "runs"
    created = False

    def _isolated() -> Path:
        # The real-harness isolation check verifies this function's code origin.
        nonlocal created
        assert runs_dir != real_home_runs_dir
        if not created:
            runs_dir.mkdir(exist_ok=True)
            created = True
        return runs_dir

    monkeypatch.setattr("conductor.rundir.runs_dir", _isolated)


@pytest.fixture(autouse=True)
def _stub_claude_auth_readiness(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Keep every test away from a real ``claude auth status --json``.

    ``ClaudeAgentSdkProvider.execute()`` and ``validate_connection()`` run an
    authentication preflight that can spawn the ``claude`` CLI. Left real, any
    test driving the provider — directly or through ``WorkflowEngine`` — would
    depend on whether this machine has the CLI installed and logged in.

    * **Default:** ``_check_auth_readiness`` is stubbed to a ready status, so
      ordinary tests never reach the preflight at all.
    * **Opt-in** (``@pytest.mark.claude_auth_readiness_mocked``): the real
      method runs, for tests of the preflight itself. Process creation is
      replaced with a guard that fails the test, so an opted-in test must mock
      ``asyncio.create_subprocess_exec`` (or ``_run_auth_status_subprocess``)
      itself; one that forgets fails here instead of silently probing the real
      CLI with the developer's credentials. Those tests control the
      environment themselves (``patch.dict(os.environ, ..., clear=True)`` or an
      explicitly built ``EffectiveAuthContext``).
    """
    if request.node.get_closest_marker("claude_auth_readiness_mocked") is not None:

        async def _refuse_real_spawn(*args: object, **kwargs: object) -> None:
            raise AssertionError(
                "claude_auth_readiness_mocked test reached real process creation; "
                "mock asyncio.create_subprocess_exec or _run_auth_status_subprocess."
            )

        monkeypatch.setattr("asyncio.create_subprocess_exec", _refuse_real_spawn)
        return

    from conductor.providers.claude_agent_sdk import (
        ClaudeAgentSdkProvider,
        ClaudeAuthMode,
        ClaudeAuthStatus,
    )

    async def _always_ready(self: ClaudeAgentSdkProvider, **kwargs: object) -> ClaudeAuthStatus:
        return ClaudeAuthStatus(
            requested_mode=cast(ClaudeAuthMode, self._auth_mode),
            inferred_mode="subscription",
            ready=True,
        )

    monkeypatch.setattr(ClaudeAgentSdkProvider, "_check_auth_readiness", _always_ready)


@pytest.fixture(autouse=True)
def _reset_cli_verbosity() -> Iterator[None]:
    """Reset CLI verbosity ContextVars so ``--silent``/``--quiet`` CLI tests cannot leak.

    ``conductor.cli.app.main`` writes ``console_verbosity``, ``verbose_mode``,
    and ``full_mode`` directly into module-level ``ContextVar``s and never
    resets them (a real CLI invocation exits afterwards). Under ``pytest -n``
    an in-process ``CliRunner().invoke(..., ["--silent", ...])`` leaves
    ``verbose_mode`` set to ``False`` for every subsequent test on the same
    worker, causing helpers gated on ``is_verbose()`` (such as
    ``display_usage_summary``) to silently no-op.

    Only touches ``conductor.cli.app`` when it is already imported so tests
    that never load the CLI pay no import cost.
    """

    def _restore() -> None:
        app_mod = sys.modules.get("conductor.cli.app")
        if app_mod is not None:
            app_mod.console_verbosity.set(app_mod.ConsoleVerbosity.FULL)
            app_mod.verbose_mode.set(True)
            app_mod.full_mode.set(True)

    _restore()
    try:
        yield
    finally:
        _restore()
