"""Plugin resolution through a real :class:`WorkflowEngine` (issue #378).

An :class:`~conductor.executor.agent.AgentExecutor` built directly in a
test is handed ``workflow_plugins`` and ``workflow_dir`` by the test
itself, so it cannot detect the engine failing to supply either. The
whole feature would silently degrade to "``runtime.plugins`` does
nothing" with every other plugin test still green.

Same reasoning as ``tests/test_skills/test_engine_integration.py``,
applied to the field that carries subagents and MCP servers.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

from conductor.config.schema import (
    AgentDef,
    OutputField,
    PluginDef,
    RuntimeConfig,
    WorkflowConfig,
    WorkflowDef,
    WorkflowStepDef,
)
from conductor.engine.workflow import WorkflowEngine
from conductor.plugins.errors import PluginNotFoundError
from conductor.providers.base import AgentOutput, AgentProvider, EventCallback
from conductor.providers.capabilities import ProviderCapabilities

from .conftest import make_plugin

_CAPS = ProviderCapabilities(
    tier="stable",
    mcp_tools=True,
    workflow_tools_passthrough=True,
    streaming_events=True,
    agent_reasoning_events=True,
    reasoning_effort=None,
    structured_output="native",
    interrupt=True,
    max_session_seconds=True,
    checkpoint_resume=True,
    usage_tracking=True,
    concurrent_safe=True,
    skills=True,
    plugins=True,
    plugin_flavor="copilot",
)


class _CapturingProvider(AgentProvider, abstract=True):
    """Records what the executor forwarded on the last ``execute`` call."""

    CAPABILITIES = _CAPS

    def __init__(self) -> None:
        self.skill_directories: list[str] | None = None
        self.custom_agents: list[dict[str, Any]] | None = None
        self.extra_mcp_servers: dict[str, Any] | None = None

    @property
    def supports_native_skills(self) -> bool:
        return True

    @property
    def supports_native_plugins(self) -> bool:
        return True

    async def execute(
        self,
        agent: AgentDef,
        context: dict[str, Any],
        rendered_prompt: str,
        tools: list[str] | None = None,
        interrupt_signal: asyncio.Event | None = None,
        event_callback: EventCallback | None = None,
        skill_directories: list[str] | None = None,
        custom_agents: list[dict[str, Any]] | None = None,
        extra_mcp_servers: dict[str, Any] | None = None,
        continuation_state: Any = None,
    ) -> AgentOutput:
        self.skill_directories = skill_directories
        self.custom_agents = custom_agents
        self.extra_mcp_servers = extra_mcp_servers
        return AgentOutput(content={"result": "done"}, raw_response="{}")

    async def validate_connection(self) -> bool:
        return True

    async def close(self) -> None:
        return None


class _ClaudeFlavorProvider(_CapturingProvider, abstract=True):
    """Declares the Claude build's plugin flavor (issue #497)."""

    CAPABILITIES = _CAPS.model_copy(update={"plugin_flavor": "claude"})


def _config(
    plugins: list[PluginDef],
    agent_plugins: list[PluginDef] | None = None,
) -> WorkflowConfig:
    return WorkflowConfig(
        workflow=WorkflowDef(
            name="wf",
            entry_point="worker",
            runtime=RuntimeConfig(provider="copilot", plugins=plugins),
        ),
        agents=[
            AgentDef(
                name="worker",
                prompt="Do the thing.",
                output={"result": OutputField(type="string")},
                plugins=agent_plugins,
            )
        ],
        output={"result": "{{ worker.output.result }}"},
    )


class _StubRegistry:
    """Minimal stand-in for :class:`~conductor.providers.registry.ProviderRegistry`.

    ``conductor run`` always constructs the engine with ``registry=``
    (``cli/run.py``), never with a bare ``provider=`` — so the registry
    branch of ``_get_executor_for_agent`` is the one production takes.
    Only exercising the single-provider branch let the registry branch's
    ``workflow_plugins=`` be deleted with the whole suite still green.
    """

    def __init__(self, provider: AgentProvider) -> None:
        self._provider = provider

    async def get_provider(self, agent: object) -> AgentProvider:
        return self._provider

    def provider_type_for(self, agent: object) -> str:
        provider = getattr(agent, "provider", None)
        return provider or "copilot"

    def provider_settings_for(self, provider_type: object) -> None:
        """The stub provider carries no structured runtime settings."""
        return None

    async def close(self) -> None:
        return None


def _run(
    config: WorkflowConfig,
    provider: AgentProvider,
    workflow_path: Path | None,
    *,
    via_registry: bool = False,
) -> None:
    if via_registry:
        engine = WorkflowEngine(
            config, registry=_StubRegistry(provider), workflow_path=workflow_path
        )
    else:
        engine = WorkflowEngine(config, provider, workflow_path=workflow_path)
    asyncio.run(engine.run({}))


def _workflow_file(tmp_path: Path) -> Path:
    path = tmp_path / "wf.yaml"
    path.write_text("# placeholder\n")
    return path


class TestRuntimePluginsReachTheProvider:
    def test_engine_supplies_workflow_plugins(self, tmp_path: Path) -> None:
        """Fails if the engine stops threading ``runtime.plugins`` through."""
        make_plugin(
            tmp_path / "prs",
            "prs",
            skills=["review"],
            agents=["code-reviewer"],
            mcp={"srv": {"type": "stdio", "command": "npx"}},
        )
        provider = _CapturingProvider()
        _run(_config([PluginDef(name="./prs")]), provider, _workflow_file(tmp_path))
        assert provider.skill_directories == [str(tmp_path / "prs" / "skills" / "review")]
        assert [spec["name"] for spec in provider.custom_agents or []] == ["prs:code-reviewer"]
        assert list(provider.extra_mcp_servers or {}) == ["srv"]

    def test_relative_path_resolves_against_the_workflow_file(self, tmp_path: Path) -> None:
        """Fails if the engine stops passing ``workflow_dir`` to the executor."""
        make_plugin(tmp_path / "tools" / "mine", "mine", agents=["helper"])
        provider = _CapturingProvider()
        _run(_config([PluginDef(name="./tools/mine")]), provider, _workflow_file(tmp_path))
        assert [spec["name"] for spec in provider.custom_agents or []] == ["mine:helper"]

    def test_resolution_does_not_depend_on_the_process_cwd(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        make_plugin(tmp_path / "flows" / "p", "p", agents=["helper"])
        path = tmp_path / "flows" / "wf.yaml"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("# placeholder\n")
        elsewhere = tmp_path / "elsewhere"
        elsewhere.mkdir()
        monkeypatch.chdir(elsewhere)
        provider = _CapturingProvider()
        _run(_config([PluginDef(name="./p")]), provider, path)
        assert [spec["name"] for spec in provider.custom_agents or []] == ["p:helper"]

    def test_agent_level_override_wins(self, tmp_path: Path) -> None:
        make_plugin(tmp_path / "wide", "wide", agents=["from-workflow"])
        make_plugin(tmp_path / "narrow", "narrow", agents=["from-agent"])
        provider = _CapturingProvider()
        _run(
            _config([PluginDef(name="./wide")], agent_plugins=[PluginDef(name="./narrow")]),
            provider,
            _workflow_file(tmp_path),
        )
        assert [spec["name"] for spec in provider.custom_agents or []] == ["narrow:from-agent"]

    def test_agent_opt_out_wins(self, tmp_path: Path) -> None:
        make_plugin(tmp_path / "p", "p", agents=["helper"])
        provider = _CapturingProvider()
        _run(
            _config([PluginDef(name="./p")], agent_plugins=[]),
            provider,
            _workflow_file(tmp_path),
        )
        assert provider.custom_agents is None

    def test_no_plugins_forwards_nothing(self, tmp_path: Path) -> None:
        provider = _CapturingProvider()
        _run(_config([]), provider, _workflow_file(tmp_path))
        assert provider.custom_agents is None
        assert provider.extra_mcp_servers is None


class TestFailuresSurfaceThroughTheEngine:
    def test_missing_plugin_fails_the_run(self, tmp_path: Path) -> None:
        provider = _CapturingProvider()
        with pytest.raises(PluginNotFoundError, match="does not exist"):
            _run(_config([PluginDef(name="./gone")]), provider, _workflow_file(tmp_path))


@pytest.mark.parametrize("via_registry", [False, True], ids=["single-provider", "registry"])
class TestBothEngineProviderModes:
    """Both engine branches must thread ``runtime.plugins`` through.

    Parametrized rather than duplicated because the *registry* branch is
    the one ``conductor run`` uses, and it was previously uncovered — its
    ``workflow_plugins=`` argument could be deleted with 5107 tests still
    passing.
    """

    def test_plugins_reach_the_provider(self, tmp_path: Path, via_registry: bool) -> None:
        make_plugin(
            tmp_path / "prs",
            "prs",
            skills=["review"],
            agents=["code-reviewer"],
            mcp={"srv": {"type": "stdio", "command": "npx"}},
        )
        provider = _CapturingProvider()
        _run(
            _config([PluginDef(name="./prs")]),
            provider,
            _workflow_file(tmp_path),
            via_registry=via_registry,
        )
        assert provider.skill_directories == [str(tmp_path / "prs" / "skills" / "review")]
        assert [spec["name"] for spec in provider.custom_agents or []] == ["prs:code-reviewer"]
        assert list(provider.extra_mcp_servers or {}) == ["srv"]

    def test_claude_built_plugin_subagents_reach_the_provider(
        self, tmp_path: Path, via_registry: bool
    ) -> None:
        # Mirrors the executor-level regression test at the engine level
        # (the ``_StubRegistry`` branch is the one ``conductor run`` uses).
        make_plugin(
            tmp_path / "prs",
            "prs",
            manifest=".claude-plugin",
            agents=["code-reviewer"],
            agent_suffix=".md",
            mcp={"srv": {"type": "stdio", "command": "npx"}},
        )
        provider = _ClaudeFlavorProvider()
        _run(
            _config([PluginDef(name="./prs")]),
            provider,
            _workflow_file(tmp_path),
            via_registry=via_registry,
        )
        assert [spec["name"] for spec in provider.custom_agents or []] == ["prs:code-reviewer"]
        assert list(provider.extra_mcp_servers or {}) == ["srv"]

    def test_agent_override_reaches_the_provider(self, tmp_path: Path, via_registry: bool) -> None:
        make_plugin(tmp_path / "wide", "wide", agents=["from-workflow"])
        make_plugin(tmp_path / "narrow", "narrow", agents=["from-agent"])
        provider = _CapturingProvider()
        _run(
            _config([PluginDef(name="./wide")], agent_plugins=[PluginDef(name="./narrow")]),
            provider,
            _workflow_file(tmp_path),
            via_registry=via_registry,
        )
        assert [spec["name"] for spec in provider.custom_agents or []] == ["narrow:from-agent"]


def _sourced_config(
    sources: dict[str, Any],
    plugins: list[str],
) -> WorkflowConfig:
    """A workflow whose plugins come from ``runtime.plugin_sources``."""
    return WorkflowConfig(
        workflow=WorkflowDef(
            name="wf",
            entry_point="worker",
            runtime=RuntimeConfig(provider="copilot", plugin_sources=sources, plugins=plugins),
        ),
        agents=[
            AgentDef(
                name="worker",
                prompt="Do the thing.",
                output={"result": OutputField(type="string")},
            )
        ],
        output={"result": "{{ worker.output.result }}"},
    )


class TestSourcedPluginsReachTheProvider:
    """A sourced plugin's components must arrive at ``execute`` (issue #380).

    This is the load-bearing test for the feature. A plugin's subagents
    and MCP servers have no fallback delivery path — if they do not reach
    the provider they are simply gone, and a negative assertion could not
    tell a working path from a dropped one. Resolution succeeding in
    isolation proves nothing about the engine actually handing the
    marketplace table to the executor.
    """

    def test_all_three_components_arrive(self, tmp_path: Path) -> None:
        from .conftest import make_marketplace

        make_plugin(
            tmp_path / "catalog" / "prs",
            "prs",
            skills=["review"],
            agents=["code-reviewer"],
            mcp={"srv": {"type": "stdio", "command": "npx"}},
        )
        make_marketplace(tmp_path / "catalog", "acme", {"prs": "./prs"})
        provider = _CapturingProvider()

        _run(
            _sourced_config({"acme": "./catalog"}, ["prs@acme"]),
            provider,
            _workflow_file(tmp_path),
            via_registry=True,
        )

        assert provider.skill_directories == [
            str(tmp_path / "catalog" / "prs" / "skills" / "review")
        ]
        assert [spec["name"] for spec in provider.custom_agents or []] == ["prs:code-reviewer"]
        assert list(provider.extra_mcp_servers or {}) == ["srv"]

    def test_component_switches_still_apply(self, tmp_path: Path) -> None:
        from .conftest import make_marketplace

        make_plugin(
            tmp_path / "catalog" / "prs",
            "prs",
            skills=["review"],
            agents=["code-reviewer"],
            mcp={"srv": {"type": "stdio", "command": "npx"}},
        )
        make_marketplace(tmp_path / "catalog", "acme", {"prs": "./prs"})
        config = WorkflowConfig(
            workflow=WorkflowDef(
                name="wf",
                entry_point="worker",
                runtime=RuntimeConfig(
                    provider="copilot",
                    plugin_sources={"acme": "./catalog"},
                    plugins=[PluginDef(name="prs@acme", mcp=False)],
                ),
            ),
            agents=[
                AgentDef(
                    name="worker",
                    prompt="Do it.",
                    output={"result": OutputField(type="string")},
                )
            ],
            output={"result": "{{ worker.output.result }}"},
        )
        provider = _CapturingProvider()

        _run(config, provider, _workflow_file(tmp_path), via_registry=True)

        assert [spec["name"] for spec in provider.custom_agents or []] == ["prs:code-reviewer"]
        assert not provider.extra_mcp_servers

    def test_a_sourced_plugin_is_unreachable_without_the_declaration(self, tmp_path: Path) -> None:
        """Removing ``plugin_sources`` must break the reference, not fall
        back to whatever happens to be installed."""
        from .conftest import make_marketplace

        make_plugin(tmp_path / "catalog" / "prs", "prs", skills=["review"])
        make_marketplace(tmp_path / "catalog", "acme", {"prs": "./prs"})

        with pytest.raises(PluginNotFoundError, match="neither declared"):
            _run(
                _sourced_config({}, ["prs@acme"]),
                _CapturingProvider(),
                _workflow_file(tmp_path),
                via_registry=True,
            )


class TestSubworkflowSources:
    """A sub-workflow's plugin sources (issue #380).

    A sub-workflow is a separate file with its own ``runtime``, so its
    ``plugin_sources`` are its own and nothing at the CLI resolves them.
    It also inherits the parent's table, matching how
    ``instructions_preamble`` is inherited: the child was invoked by the
    parent, not run standalone.
    """

    @staticmethod
    def _parent(tmp_path: Path, sources: dict[str, Any]) -> WorkflowConfig:
        from conductor.config.schema import RouteDef

        return WorkflowConfig(
            workflow=WorkflowDef(
                name="parent",
                entry_point="delegate",
                runtime=RuntimeConfig(provider="copilot", plugin_sources=sources),
            ),
            agents=[
                WorkflowStepDef(
                    name="delegate",
                    workflow="child.yaml",
                    routes=[RouteDef(to="$end")],
                )
            ],
            output={"result": "{{ delegate.output.result }}"},
        )

    @staticmethod
    def _write_child(tmp_path: Path, sources: str, plugins: str) -> None:
        (tmp_path / "child.yaml").write_text(
            "workflow:\n"
            "  name: child\n"
            "  entry_point: worker\n"
            "  runtime:\n"
            "    provider: copilot\n"
            f"{sources}"
            f"{plugins}"
            "agents:\n"
            "  - name: worker\n"
            '    prompt: "Do it."\n'
            "    output:\n"
            "      result:\n"
            "        type: string\n"
            "output:\n"
            '  result: "{{ worker.output.result }}"\n',
            encoding="utf-8",
        )

    @pytest.mark.parametrize("oci", [False, True])
    def test_a_child_inherits_the_parent_table(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, oci: bool
    ) -> None:
        # Requirement: a packed child inherits the root's marketplace and provider flavor.
        from .conftest import make_marketplace

        source = tmp_path / "producer"
        source.mkdir()
        make_plugin(
            source / "catalog" / "prs", "prs", agents=["code-reviewer"], manifest=".github/plugin"
        )
        make_plugin(source / "catalog" / "different", "different", agents=["not-selected"])
        make_marketplace(source / "catalog", "acme", {"prs": "./different"})
        make_marketplace(source / "catalog", "acme", {"prs": "./prs"}, manifest=".github/plugin")
        self._write_child(source, "", "    plugins:\n      - prs@acme\n")
        provider = _CapturingProvider()

        root = self._parent(source, {"acme": "./catalog"})
        path = _workflow_file(source)
        if oci:
            from conductor.bundle.collector import collect_bundle
            from conductor.bundle.importer import import_bundle, prepare_bundle_push
            from conductor.bundle.oci_source import (
                OciWorkflowFiles,
                OciWorkflowIdentity,
                OciWorkflowSource,
            )
            from conductor.config.loader import ConfigLoader
            from conductor.config.schema import ProviderSettings
            from conductor.config.validator import validate_workflow_config
            from conductor.exceptions import ConfigurationError
            from conductor.providers.registry import ProviderRegistry

            path.write_text(root.model_dump_json(exclude_none=True), encoding="utf-8")
            child_path = source / "child.yaml"
            child_path.write_text(
                child_path.read_text(encoding="utf-8").replace(
                    "provider: copilot", "provider: claude-agent-sdk"
                ),
                encoding="utf-8",
            )
            monkeypatch.setattr(
                _CapturingProvider, "CAPABILITIES", _CAPS.model_copy(update={"working_dir": True})
            )
            collected = collect_bundle(
                path, environment=None, allow_network=False, on_warning=lambda _: None, oci=True
            )
            with prepare_bundle_push(collected) as (config, _, layer):
                source.rename(tmp_path / "unavailable")
                monkeypatch.setenv("CONDUCTOR_HOME", str(tmp_path / "consumer"))
                store_path = import_bundle(layer, config)
            pin = "oci://registry.example/repo@sha256:" + "f" * 64
            files = OciWorkflowFiles(
                OciWorkflowSource(
                    OciWorkflowIdentity(pin, pin, config.bundle_digest, config.entrypoint),
                    store_path,
                    config.bindings,
                )
            )
            loaded = ConfigLoader(oci_files=files).load(files.entrypoint)
            registry = ProviderRegistry(loaded)
            registry._providers["copilot"] = provider
            validate_workflow_config(loaded, files.entrypoint, oci_files=files)
            engine = WorkflowEngine(
                loaded, registry=registry, workflow_path=files.entrypoint, oci_files=files
            )
            assert asyncio.run(engine.run({})) == {"result": "done"}
            override = loaded.model_copy(deep=True)
            override.workflow.runtime.provider = ProviderSettings(name="claude-agent-sdk")
            refused = WorkflowEngine(
                override,
                registry=ProviderRegistry(override),
                workflow_path=files.entrypoint,
                oci_files=files,
            )
            with pytest.raises(ConfigurationError, match="changes the dependency flavor"):
                asyncio.run(refused.run({}))
        else:
            _run(root, provider, path, via_registry=True)

        assert [spec["name"] for spec in provider.custom_agents or []] == ["prs:code-reviewer"]

    def test_a_child_resolves_a_source_it_declares_itself(self, tmp_path: Path) -> None:
        from .conftest import make_marketplace

        make_plugin(tmp_path / "own" / "ado", "ado", agents=["work-items"])
        make_marketplace(tmp_path / "own", "mine", {"ado": "./ado"})
        self._write_child(
            tmp_path,
            "    plugin_sources:\n      mine: ./own\n",
            "    plugins:\n      - ado@mine\n",
        )
        provider = _CapturingProvider()

        _run(self._parent(tmp_path, {}), provider, _workflow_file(tmp_path), via_registry=True)

        assert [spec["name"] for spec in provider.custom_agents or []] == ["ado:work-items"]


class TestSourcedPluginsInSingleProviderMode:
    """The single-provider engine path (issue #380 review follow-up).

    ``WorkflowEngine(config, provider)`` builds its executor in the
    constructor, before ``run()`` can resolve ``plugin_sources`` — so the
    table arrives afterwards via ``set_plugin_marketplaces``. Every other
    sourced-plugin test passes ``via_registry=True``, which builds a fresh
    executor per agent and never exercises that seam. It is the documented
    embedding API (see the ``WorkflowEngine`` class docstring), and
    without a test the whole method could be deleted with the suite green.
    """

    def test_components_arrive_without_a_registry(self, tmp_path: Path) -> None:
        from .conftest import make_marketplace

        make_plugin(
            tmp_path / "catalog" / "prs",
            "prs",
            skills=["review"],
            agents=["code-reviewer"],
            mcp={"srv": {"type": "stdio", "command": "npx"}},
        )
        make_marketplace(tmp_path / "catalog", "acme", {"prs": "./prs"})
        provider = _CapturingProvider()

        _run(
            _sourced_config({"acme": "./catalog"}, ["prs@acme"]),
            provider,
            _workflow_file(tmp_path),
            via_registry=False,
        )

        assert provider.skill_directories == [
            str(tmp_path / "catalog" / "prs" / "skills" / "review")
        ]
        assert [spec["name"] for spec in provider.custom_agents or []] == ["prs:code-reviewer"]
        assert list(provider.extra_mcp_servers or {}) == ["srv"]


@pytest.mark.parametrize("surface", ["runtime", "validator"])
@pytest.mark.parametrize("own_source", [False, True])
@pytest.mark.parametrize("inline_file_child", [False, True])
@pytest.mark.parametrize("packed_intermediary", [False, True])
async def test_oci_inline_external_marketplace_boundary(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    surface: str,
    own_source: bool,
    inline_file_child: bool,
    packed_intermediary: bool,
) -> None:
    # Marketplace refusals survive packed and external inline edges; only the
    # consuming workflow's own declaration authorizes another source.
    from hashlib import sha256
    from shutil import copytree

    from conductor.bundle.importer import import_bundle
    from conductor.bundle.model import BundleEntry, BundleManifest, compute_bundle_digest
    from conductor.bundle.oci import parse_oci_reference, prepare_oci_config
    from conductor.bundle.oci_receipts import record_receipt
    from conductor.bundle.oci_remote import OciRemote
    from conductor.bundle.oci_source import OciWorkflowFiles, resolve_oci_source
    from conductor.bundle.store import publish_bundle
    from conductor.config.loader import ConfigLoader
    from conductor.config.validator import validate_workflow_config
    from conductor.exceptions import ConfigurationError, ExecutionError
    from conductor.plugins import registry as plugin_registry
    from conductor.registry import cache, version_resolver
    from conductor.registry.config import RegistryEntry
    from conductor.registry.index import RegistryIndex, WorkflowInfo

    payload = b"""\
workflow:
  name: root
  entry_point: each
  runtime:
    plugin_sources: {acme: ./not-present}
  input: {items: {type: array}}
agents: []
for_each:
  - name: each
    type: for_each
    source: workflow.input.items
    as: item
    agent: {name: call, type: workflow, workflow: 'child@owner/repo#main'}
    routes: [{to: '$end'}]
"""
    snapshots = {"tree/main/root.yaml": payload}
    if packed_intermediary:
        snapshots["tree/main/root.yaml"] = payload.replace(
            b"child@owner/repo#main", b"./intermediary.yaml"
        )
        snapshots["tree/main/intermediary.yaml"] = payload.replace(
            b"  runtime:\n    plugin_sources: {acme: ./not-present}\n", b""
        ).replace(b"name: root", b"name: intermediary")
    entries = tuple(
        BundleEntry(
            logical_path=path,
            kind="file",
            size=len(content),
            digest=f"sha256:{sha256(content).hexdigest()}",
            executable=False,
            link_target=None,
            origin_kind="workflow" if path.endswith("/root.yaml") else "subworkflow",
            origin_detail=f"workflow:{Path(path).stem}",
        )
        for path, content in sorted(snapshots.items())
    )
    digest = compute_bundle_digest(entries, {}, {})
    manifest = BundleManifest(
        version=1, bundle_digest=digest, entries=entries, skills_topology={}, plugins_topology={}
    )
    config, _ = prepare_oci_config(manifest)
    monkeypatch.setenv("CONDUCTOR_HOME", str(tmp_path / "producer"))
    layer = publish_bundle(manifest, snapshots, {}) / "bundle.tar.gz"
    monkeypatch.setenv("CONDUCTOR_HOME", str(tmp_path / "consumer"))
    import_bundle(layer, config)
    manifest_digest = "sha256:" + "f" * 64
    pin = f"oci://registry.example/repo@{manifest_digest}"
    record_receipt(parse_oci_reference(pin), manifest_digest, config)
    monkeypatch.setattr(OciRemote, "pull", lambda self: pytest.fail("Unexpected OCI pull"))
    files = OciWorkflowFiles(resolve_oci_source(pin, offline=True))

    upstream = tmp_path / "git-fixture"
    upstream.mkdir()
    child = upstream / "child.yaml"
    consumer = child
    if inline_file_child:
        consumer = upstream / "leaf.yaml"
        child.write_text(
            """\
workflow:
  name: fixture
  entry_point: each
  input: {items: {type: array}}
agents: []
for_each:
  - name: each
    type: for_each
    source: workflow.input.items
    as: item
    agent: {name: call, type: workflow, workflow: ./leaf.yaml, input_mapping: {}}
    routes: [{to: '$end'}]
""",
            encoding="utf-8",
        )
    declaration = "    plugin_sources: {acme: ./owned}\n" if own_source else ""
    consumer.write_text(
        "workflow:\n  name: fixture\n  entry_point: worker\n"
        "  runtime:\n    plugins: [prs@acme]\n"
        f"{declaration}"
        "agents: [{name: worker, prompt: inert}]\n",
        encoding="utf-8",
    )
    make_plugin(upstream / "owned", "prs", agents=["declared"])
    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    decoy = make_plugin(home / ".copilot/installed-plugins/acme/prs", "prs")
    sha = "a" * 40
    cache_root = cache.get_cache_base() / "_adhoc" / "owner" / "repo"
    assert not cache_root.exists()

    def resolve_git_ref(owner: str, repo: str, ref: str) -> str:
        return {("owner", "repo", "main"): sha}[owner, repo, ref]

    def read_git_index(entry: RegistryEntry, ref: str | None = None) -> RegistryIndex:
        assert (entry.source, ref) == ("owner/repo", sha)
        return RegistryIndex(workflows={"child": WorkflowInfo(path=child.name)})

    def stage_git_files(entry: RegistryEntry, path: str, ref: str, destination: Path) -> None:
        assert (entry.source, path, ref) == ("owner/repo", child.name, sha)
        copytree(upstream, destination, dirs_exist_ok=True)

    read_manifest = plugin_registry.read_plugin_manifest
    selected: list[Path] = []

    def observe(root: Path, **kwargs: Any) -> Any:
        if root == decoy:
            raise PluginNotFoundError("Unexpected installed fixture selection before manifest read")
        selected.append(root)
        return read_manifest(root, **kwargs)

    monkeypatch.setattr(version_resolver, "resolve_ref_to_sha", resolve_git_ref)
    monkeypatch.setattr(cache, "load_index", read_git_index)
    monkeypatch.setattr(cache, "_fetch_github", stage_git_files)
    monkeypatch.setattr(plugin_registry, "read_plugin_manifest", observe)
    provider = _CapturingProvider()
    if not own_source:
        monkeypatch.setattr(
            provider, "execute", lambda *args, **kwargs: pytest.fail("Unexpected provider dispatch")
        )
    loaded = ConfigLoader(oci_files=files).load(files.entrypoint)
    if surface == "validator":
        if own_source:
            validate_workflow_config(loaded, files.entrypoint, oci_files=files)
        else:
            with pytest.raises(ConfigurationError, match="unavailable OCI marketplace 'acme'"):
                validate_workflow_config(loaded, files.entrypoint, oci_files=files)
        assert provider.custom_agents is None
    else:
        engine = WorkflowEngine(loaded, provider, workflow_path=files.entrypoint, oci_files=files)
        if own_source:
            await engine.run({"items": [0]})
            assert [agent["name"] for agent in provider.custom_agents or []] == ["prs:declared"]
        else:
            with pytest.raises(ExecutionError, match="unavailable OCI marketplace 'acme'"):
                await engine.run({"items": [0]})
            assert provider.custom_agents is None
    cached_root = cache_root / sha[:12]
    assert (cached_root / child.name).read_bytes() == child.read_bytes()
    if inline_file_child:
        assert (cached_root / consumer.name).read_bytes() == consumer.read_bytes()
    assert selected == ([cached_root / "owned"] if own_source else [])


class TestSubworkflowMarketplaceMerge:
    """Both halves of the parent/child merge (issue #380 review follow-up).

    The existing pair of tests each reach only one side: one child
    declares nothing (so ``_resolve_child_marketplaces`` returns early),
    the other has an empty parent table (so the child's own sources are
    resolved by ``_ensure_plugin_marketplaces`` instead). Neither runs the
    merge itself.
    """

    def test_child_sees_both_its_own_and_the_parents_sources(self, tmp_path: Path) -> None:
        from .conftest import make_marketplace

        make_plugin(tmp_path / "parent" / "prs", "prs", agents=["code-reviewer"])
        make_marketplace(tmp_path / "parent", "acme", {"prs": "./prs"})
        make_plugin(tmp_path / "own" / "ado", "ado", agents=["work-items"])
        make_marketplace(tmp_path / "own", "mine", {"ado": "./ado"})
        TestSubworkflowSources._write_child(
            tmp_path,
            "    plugin_sources:\n      mine: ./own\n",
            "    plugins:\n      - ado@mine\n      - prs@acme\n",
        )
        provider = _CapturingProvider()

        _run(
            TestSubworkflowSources._parent(tmp_path, {"acme": "./parent"}),
            provider,
            _workflow_file(tmp_path),
            via_registry=True,
        )

        assert sorted(spec["name"] for spec in provider.custom_agents or []) == [
            "ado:work-items",
            "prs:code-reviewer",
        ]

    def test_a_child_source_wins_a_name_clash_with_its_parent(self, tmp_path: Path) -> None:
        """The child is the file being run, so its declaration is the one
        the author of that file wrote."""
        from .conftest import make_marketplace

        make_plugin(tmp_path / "parent" / "prs", "prs", agents=["parent-agent"])
        make_marketplace(tmp_path / "parent", "acme", {"prs": "./prs"})
        make_plugin(tmp_path / "child" / "prs", "prs", agents=["child-agent"])
        make_marketplace(tmp_path / "child", "acme", {"prs": "./prs"})
        TestSubworkflowSources._write_child(
            tmp_path,
            "    plugin_sources:\n      acme: ./child\n",
            "    plugins:\n      - prs@acme\n",
        )
        provider = _CapturingProvider()

        _run(
            TestSubworkflowSources._parent(tmp_path, {"acme": "./parent"}),
            provider,
            _workflow_file(tmp_path),
            via_registry=True,
        )

        assert [spec["name"] for spec in provider.custom_agents or []] == ["prs:child-agent"]
