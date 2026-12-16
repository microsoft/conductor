"""Contract tests for the run-bundle dependency collector."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
from collections.abc import Callable, Sequence
from pathlib import Path
from textwrap import indent

import pytest

import conductor.bundle.collector as collector_module
from conductor.bundle.collector import MAX_SUBWORKFLOW_DEPTH, CollectedBundle, collect_bundle
from conductor.bundle.errors import (
    BundleCapsError,
    BundleCycleError,
    BundleDynamicTemplateError,
    BundleError,
    BundleRootEscapeError,
    BundleSymlinkEscapeError,
)
from conductor.bundle.importer import import_bundle, prepare_bundle_push
from conductor.bundle.model import compute_bundle_digest
from conductor.bundle.oci import (
    OciFormatError,
    encode_oci_config,
    parse_oci_config,
    prepare_oci_config,
)
from conductor.bundle.oci_source import OciWorkflowFiles, OciWorkflowIdentity, OciWorkflowSource
from conductor.bundle.store import publish_bundle
from conductor.config.schema import PluginDef
from conductor.config.validator import _MAX_SUBWORKFLOW_VALIDATION_DEPTH
from conductor.exceptions import ConfigurationError
from conductor.executor.agent import _merge_skills
from conductor.plugins.errors import PluginNotFoundError
from conductor.plugins.registry import resolve_plugins
from conductor.registry.cache import CACHE_LAYOUT_VERSION, _readiness_marker_payload, _sentinel_path
from conductor.skills.discovery import DiscoverySource, resolve_effective_skills
from conductor.skills.frontmatter import SkillManifestError
from conductor.skills.registry import ResolvedSkill, SkillPluginError, resolve_skill_plugin


def _workflow(prompt: str, *, extra_workflow: str = "") -> str:
    return f"""\
workflow:
  name: test
  entry_point: agent
  bundle:{extra_workflow or " {}"}
agents:
  - name: agent
    prompt: {prompt}
    routes:
      - to: $end
"""


def _collect(path: Path, *, oci: bool = False) -> CollectedBundle:
    return collect_bundle(
        path, environment=None, allow_network=False, on_warning=lambda _m: None, oci=oci
    )


@pytest.fixture
def imported_workflow_files(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> OciWorkflowFiles:
    producer = tmp_path / "producer"
    producer.mkdir()
    root = producer / "start.yaml"
    root.write_text(
        """\
workflow:
  name: root
  entry_point: explicit
  bundle:
    assets: [explicit.yaml, 'glob-*.yaml']
agents:
  - name: explicit
    type: workflow
    workflow: ./explicit.yaml
    routes: [{to: globbed}]
  - name: globbed
    type: workflow
    workflow: ./glob-child.yaml
    routes: [{to: review}]
  - name: review
    prompt: Sample
    skills: [./local-skills, ./local-skills/review, ./local-skills/./review, ./local-skills]
    routes: [{to: '$end'}]
""",
        encoding="utf-8",
    )
    for child in ("explicit.yaml", "glob-child.yaml"):
        (producer / child).write_text(_workflow("Sample"), encoding="utf-8")
    for name in ("review", "summary"):
        skill = producer / "local-skills" / name
        skill.mkdir(parents=True)
        (skill / "SKILL.md").write_text(
            f"---\nname: {name}\ndescription: Test.\n---\n", encoding="utf-8"
        )

    monkeypatch.setenv("CONDUCTOR_HOME", str(tmp_path / "publisher-store"))
    with prepare_bundle_push(_collect(root, oci=True)) as (_, raw, layer):
        producer.rename(tmp_path / "unavailable-producer")
        monkeypatch.setenv("CONDUCTOR_HOME", str(tmp_path / "reader-store"))
        config = parse_oci_config(raw)
        path = import_bundle(layer, config)
    ref = f"oci://registry.example/team/run@sha256:{'a' * 64}"
    return OciWorkflowFiles(
        OciWorkflowSource(
            OciWorkflowIdentity(ref, ref, config.bundle_digest, config.entrypoint),
            path,
            config.bindings,
        )
    )


@pytest.mark.parametrize("filename", ["explicit.yaml", "glob-child.yaml"])
def test_oci_child_also_declared_as_asset_opens(
    imported_workflow_files: OciWorkflowFiles, filename: str
) -> None:
    # Requirement: a child staged as an asset still resolves to its exact packed workflow path.
    files = imported_workflow_files
    resolution = files.child(files.entrypoint, f"./{filename}")
    assert resolution is not None
    assert resolution.path == files.entrypoint.parent / filename


def test_oci_overlapping_skill_selections_keep_exact_targets(
    imported_workflow_files: OciWorkflowFiles,
) -> None:
    # Requirement: each authored selector opens its exact targets; overlap enables each skill once.
    files = imported_workflow_files
    owner = files.owner(files.entrypoint)
    selectors = ["./local-skills", "./local-skills/review", "./local-skills/./review"]
    expected_targets = [["review", "summary"], ["review"], ["review"]]
    for selector, expected in zip(selectors, expected_targets, strict=True):
        assert [skill.name for skill in files.skills(owner, [selector])] == expected
    assert [skill.name for skill in files.skills(owner, selectors)] == ["review", "summary"]


def _write_plugin(root: Path, *, skill: str = "plugin-skill") -> None:
    (root / ".github" / "plugin").mkdir(parents=True)
    (root / ".github" / "plugin" / "plugin.json").write_text(
        '{"name":"review","mcpServers":".mcp.json"}', encoding="utf-8"
    )
    (root / ".mcp.json").write_text(
        '{"mcpServers":{"review-tools":{"command":"review"}}}', encoding="utf-8"
    )
    skill_dir = root / "skills" / skill
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text(
        f"---\nname: {skill}\ndescription: Test.\n---\n\nPlugin body.\n", encoding="utf-8"
    )
    (root / "agents").mkdir()
    (root / "agents" / "reviewer.agent.md").write_text(
        "---\nname: reviewer\ndescription: Reviews.\n---\n\nReview.\n", encoding="utf-8"
    )


def _plugin_workflow(plugin_block: str, *, skills: str = "") -> str:
    return f"""\
workflow:
  name: plugin-components
  entry_point: agent
agents:
  - name: agent
    prompt: test
{skills}    plugins:
{plugin_block}
    routes:
      - to: $end
"""


def test_loader_graph_and_payload_are_complete(tmp_path: Path) -> None:
    # Requirement: nested !yamlfile/!file dependencies become materializable payload entries.
    prompt = tmp_path / "prompt.md"
    prompt.write_text("Prompt body", encoding="utf-8")
    metadata = tmp_path / "metadata.yaml"
    metadata.write_text("note: !file prompt.md\n", encoding="utf-8")
    workflow = tmp_path / "workflow.yaml"
    workflow.write_text(
        _workflow("!file prompt.md").replace("bundle: {}", "metadata: !yamlfile metadata.yaml"),
        encoding="utf-8",
    )

    bundle = _collect(workflow)
    portable = _collect(workflow, oci=True)

    # Requirement: reconstructible includes do not change B or add optional OCI config fields.
    assert portable.manifest == bundle.manifest
    assert prepare_oci_config(portable.manifest, portable.oci_bindings)[1] == encode_oci_config(
        bundle.manifest
    )

    assert {"tree/main/workflow.yaml", "tree/main/prompt.md", "tree/main/metadata.yaml"} <= {
        entry.logical_path for entry in bundle.entries
    }
    assert set(bundle.files) == {
        entry.logical_path for entry in bundle.entries if entry.kind == "file"
    }
    assert set(bundle.links) == {
        entry.logical_path for entry in bundle.entries if entry.kind == "symlink"
    }
    assert bundle.manifest.bundle_digest == compute_bundle_digest(
        bundle.entries,
        bundle.manifest.skills_topology,
        bundle.manifest.plugins_topology,
    )


def test_jinja_recursive_closure_and_include_semantics(tmp_path: Path) -> None:
    # Requirement: fixed-root recursive includes bundle every existing literal candidate.
    templates = tmp_path / "templates"
    templates.mkdir()
    (templates / "base.md").write_text("{% import 'macro.md' as m %}", encoding="utf-8")
    (templates / "macro.md").write_text("{% macro x() %}x{% endmacro %}", encoding="utf-8")
    (templates / "present.md").write_text("present", encoding="utf-8")
    prompt = templates / "prompt.md"
    prompt.write_text(
        "{% extends 'base.md' %}{% include ['missing.md', 'present.md'] %}"
        "{% include 'optional.md' ignore missing %}",
        encoding="utf-8",
    )
    workflow = tmp_path / "workflow.yaml"
    workflow.write_text(_workflow("!file templates/prompt.md"), encoding="utf-8")

    bundle = _collect(workflow)
    paths = {entry.logical_path for entry in bundle.entries}

    assert "tree/main/templates/base.md" in paths
    assert "tree/main/templates/macro.md" in paths
    assert "tree/main/templates/present.md" in paths


@pytest.mark.parametrize(
    "context",
    [
        "!file templates/context.md",
        "\n  nested:\n    - body: !file templates/context.md",
        "\n  - nested:\n      - body: !file templates/context.md",
    ],
    ids=["text", "object-leaf", "array-leaf"],
)
@pytest.mark.parametrize("for_each", [False, True], ids=["step", "for-each-inline"])
def test_decision_context_transitive_includes_affect_bundle_digest(
    tmp_path: Path, context: str, for_each: bool
) -> None:
    templates = tmp_path / "templates"
    templates.mkdir()
    (templates / "context.md").write_text("{% include 'partial.md' %}", encoding="utf-8")
    (templates / "partial.md").write_text("{% include 'leaf.md' %}", encoding="utf-8")
    leaf = templates / "leaf.md"
    leaf.write_text("original context", encoding="utf-8")
    step = (
        "name: decide\n"
        "type: decision\n"
        f"context: {context}\n"
        "questions:\n"
        "  relevant:\n"
        "    kind: boolean\n"
        "    instructions: Is this relevant?\n"
    )
    if for_each:
        body = (
            "agents: []\n"
            "for_each:\n"
            "  - name: batch\n"
            "    type: for_each\n"
            "    source: workflow.input.items\n"
            "    as: item\n"
            "    agent:\n"
            f"{indent(step, '      ')}"
            "    routes:\n"
            "      - to: $end\n"
        )
    else:
        body = f"agents:\n  -\n{indent(step, '    ')}    routes:\n      - to: $end\n"
    workflow = tmp_path / "workflow.yaml"
    workflow.write_text(
        "workflow:\n"
        "  name: decision-bundle\n"
        f"  entry_point: {'batch' if for_each else 'decide'}\n"
        f"{body}",
        encoding="utf-8",
    )

    original = _collect(workflow)

    assert {
        "tree/main/templates/context.md",
        "tree/main/templates/partial.md",
        "tree/main/templates/leaf.md",
    } <= {entry.logical_path for entry in original.entries}
    assert original.files["tree/main/templates/leaf.md"] == b"original context"

    leaf.write_text("changed context", encoding="utf-8")
    changed = _collect(workflow)

    assert changed.files["tree/main/templates/leaf.md"] == b"changed context"
    assert changed.manifest.bundle_digest != original.manifest.bundle_digest


@pytest.mark.skipif(os.name == "nt", reason="Symlink semantics require POSIX privileges")
def test_jinja_visited_key_includes_normalized_search_root(tmp_path: Path) -> None:
    # Requirement: one resolved prompt is rescanned when reached through a distinct search root.
    shared = tmp_path / "shared"
    shared.mkdir()
    (shared / "prompt.md").write_text("{% include 'partial.md' %}", encoding="utf-8")
    (shared / "partial.md").write_text("shared", encoding="utf-8")
    alternate = tmp_path / "alternate"
    alternate.mkdir()
    (alternate / "partial.md").write_text("alternate", encoding="utf-8")
    (alternate / "prompt.md").symlink_to(shared / "prompt.md")
    workflow = tmp_path / "workflow.yaml"
    workflow.write_text(
        _workflow("!file shared/prompt.md").replace(
            "routes:\n", "system_prompt: !file alternate/prompt.md\n    routes:\n"
        ),
        encoding="utf-8",
    )

    paths = {entry.logical_path for entry in _collect(workflow).entries}

    assert "tree/main/shared/partial.md" in paths
    assert "tree/main/alternate/partial.md" in paths


def test_local_and_for_each_subworkflows_collect_their_includes(tmp_path: Path) -> None:
    # Requirement: top-level and inline for_each workflow steps recurse with their own graphs.
    for name in ("one", "two"):
        directory = tmp_path / name
        directory.mkdir()
        (directory / "prompt.md").write_text(name, encoding="utf-8")
        (directory / "workflow.yaml").write_text(_workflow("!file prompt.md"), encoding="utf-8")
    root = tmp_path / "workflow.yaml"
    root.write_text(
        """\
workflow:
  name: root
  entry_point: first
agents:
  - name: first
    type: workflow
    workflow: one/workflow.yaml
    routes:
      - to: batch
for_each:
  - name: batch
    type: for_each
    source: workflow.input.items
    as: item
    agent:
      name: nested
      type: workflow
      workflow: two/workflow.yaml
    routes:
      - to: $end
""",
        encoding="utf-8",
    )

    paths = {entry.logical_path for entry in _collect(root).entries}

    assert "tree/main/one/prompt.md" in paths
    assert "tree/main/two/prompt.md" in paths


@pytest.mark.parametrize("inline", [False, True])
def test_oci_refuses_interpolated_workflow_selectors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, inline: bool
) -> None:
    # Requirement: root and inline workflow selectors are checked before substitution.
    (tmp_path / "child.yaml").write_text(_workflow("ok"), encoding="utf-8")
    monkeypatch.delenv("TEST_OCI_CHILD", raising=False)
    root = tmp_path / "workflow.yaml"
    step = 'name: nested, type: workflow, workflow: "${TEST_OCI_CHILD:-./child.yaml}"'
    if inline:
        body = (
            "agents: []\nfor_each:\n  - name: batch\n    type: for_each\n"
            "    source: workflow.input.items\n"
            f"    as: item\n    agent: {{{step}}}\n    routes: [{{to: $end}}]\n"
        )
    else:
        body = f"agents: [{{{step}, routes: [{{to: $end}}]}}]\n"
    entry = "batch" if inline else "nested"
    root.write_text(f"workflow: {{name: root, entry_point: {entry}}}\n{body}", encoding="utf-8")
    assert "tree/main/child.yaml" in _collect(root).files

    with pytest.raises(ConfigurationError, match="cannot use environment substitution"):
        _collect(root, oci=True)


def test_pinned_registry_subworkflow_uses_cache_namespace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Requirement: a pinned registry workflow resolves offline and preserves repository layout.
    sha = "a" * 40
    home = tmp_path / "home"
    monkeypatch.setenv("CONDUCTOR_HOME", str(home))
    cache = home / "cache" / "registries"
    child = cache / "_adhoc" / "acme" / "flows" / sha[:12] / "nested" / "child.yaml"
    child.parent.mkdir(parents=True)
    child.write_text(_workflow("inline"), encoding="utf-8")
    metadata = cache / "_adhoc" / "acme" / "flows" / "_meta" / sha[:12]
    metadata.mkdir(parents=True)
    (metadata / "source.json").write_text(
        json.dumps(
            {
                "cache_layout_version": CACHE_LAYOUT_VERSION,
                "registry_type": "github",
                "source": "acme/flows",
                "full_sha": sha,
            }
        ),
        encoding="utf-8",
    )
    (metadata / "index.yaml").write_text(
        "workflows:\n  child:\n    description: ''\n    path: nested/child.yaml\n",
        encoding="utf-8",
    )
    sentinel = _sentinel_path("_adhoc/acme/flows", sha, "child")
    sentinel.parent.mkdir(parents=True, exist_ok=True)
    sentinel.write_text(_readiness_marker_payload({}), encoding="utf-8")
    root = tmp_path / "workflow.yaml"
    root.write_text(
        """\
workflow:
  name: root
  entry_point: nested
agents:
  - name: nested
    type: workflow
    workflow: child@acme/flows#aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa
    routes:
      - to: $end
""",
        encoding="utf-8",
    )

    bundle = _collect(root)

    assert any(
        entry.logical_path == "tree/registry/_adhoc/acme/flows/aaaaaaaaaaaa/nested/child.yaml"
        for entry in bundle.entries
    )
    assert bundle.descriptor.provenance.registry[0].resolved_sha == sha


def test_per_agent_skill_union_and_claude_plugin_flavor(tmp_path: Path) -> None:
    # Requirement: tri-state skills and Claude-flavored plugin agent files are bundled.
    for name in ("default", "override"):
        skill = tmp_path / "skills" / name
        skill.mkdir(parents=True)
        (skill / "SKILL.md").write_text(
            f"---\nname: {name}\ndescription: Test.\n---\n\nBody.\n", encoding="utf-8"
        )
    discovered = tmp_path / ".claude" / "skills" / "discovered"
    discovered.mkdir(parents=True)
    (discovered / "SKILL.md").write_text(
        "---\nname: discovered\ndescription: Test.\n---\n\nBody.\n", encoding="utf-8"
    )
    plugin = tmp_path / "plugin"
    (plugin / ".claude-plugin").mkdir(parents=True)
    (plugin / ".claude-plugin" / "plugin.json").write_text('{"name":"review"}', encoding="utf-8")
    (plugin / "agents").mkdir()
    (plugin / "agents" / "reviewer.md").write_text(
        "---\nname: reviewer\ndescription: Reviews.\n---\n\nReview.\n", encoding="utf-8"
    )
    (plugin / "hooks").mkdir()
    (plugin / "hooks" / "unsafe.sh").write_text("exit 0", encoding="utf-8")
    workflow = tmp_path / "workflow.yaml"
    workflow.write_text(
        """\
workflow:
  name: union
  entry_point: inherited
  runtime:
    provider: claude-agent-sdk
    skills: [./skills/default]
    skill_discovery:
      sources: [project]
    plugins: [./plugin]
agents:
  - name: inherited
    prompt: inherited
    routes:
      - to: overridden
  - name: overridden
    prompt: overridden
    skills: [./skills/override]
    plugins: []
    routes:
      - to: opted-out
  - name: opted-out
    prompt: opted-out
    skills: []
    plugins: []
    routes:
      - to: $end
""",
        encoding="utf-8",
    )

    bundle = _collect(workflow)
    paths = {entry.logical_path for entry in bundle.entries}

    assert set(bundle.manifest.skills_topology) == {"default", "override", "discovered"}
    assert "tree/plugins/review/agents/reviewer.md" in paths
    assert all("hooks" not in path for path in paths)
    assert bundle.descriptor.provenance.plugins[0].flavor == "claude"


def test_plugin_component_switches_exclude_agents_and_mcp(tmp_path: Path) -> None:
    # Requirement: disabled agent and MCP components stay out while enabled skills remain.
    plugin = tmp_path / "plugin"
    _write_plugin(plugin)
    workflow = tmp_path / "workflow.yaml"
    workflow.write_text(
        _plugin_workflow("      - name: ./plugin\n        agents: false\n        mcp: false\n"),
        encoding="utf-8",
    )

    bundle = _collect(workflow)
    paths = {entry.logical_path for entry in bundle.entries}

    assert "tree/plugins/review/.github/plugin/plugin.json" in paths
    assert "tree/plugins/review/skills/plugin-skill/SKILL.md" in paths
    assert "tree/plugins/review/agents/reviewer.agent.md" not in paths
    assert "tree/plugins/review/.mcp.json" not in paths
    assert bundle.manifest.skills_topology["plugin-skill"] == (
        "tree/plugins/review/skills/plugin-skill/SKILL.md"
    )
    assert bundle.descriptor.provenance.plugins[0].model_dump() == {
        "name": "review",
        "flavor": "copilot",
        "origin": "path",
        "sha": None,
    }


def test_oci_keeps_both_aliases_for_one_plugin_projection(tmp_path: Path) -> None:
    # Requirement: aliases survive deduplication, but component switches still have to agree.
    _write_plugin(tmp_path / "plugin")
    workflow = tmp_path / "workflow.yaml"
    aliases = ("./plugin", "./plugin/.")
    workflow.write_text(_plugin_workflow("".join(f"      - {alias}\n" for alias in aliases)))

    collected = _collect(workflow, oci=True)

    target = "tree/plugins/review/.github/plugin/plugin.json"
    assert {
        binding.ref_digest: binding.targets
        for binding in collected.oci_bindings
        if binding.kind == "plugin"
    } == {f"sha256:{hashlib.sha256(alias.encode()).hexdigest()}": (target,) for alias in aliases}
    assert collected.agent_dependencies[0].plugins == (("./plugin", "plugins/review"),)
    assert collected.manifest == _collect(workflow).manifest

    workflow.write_text(
        _plugin_workflow("      - ./plugin\n      - name: ./plugin/.\n        mcp: false\n")
    )
    with pytest.raises(PluginNotFoundError, match="different components"):
        _collect(workflow, oci=True)


@pytest.mark.parametrize("enabled", [True, False])
def test_oci_selected_empty_mcp_preserves_only_enabled_address(
    tmp_path: Path, enabled: bool
) -> None:
    # Requirement: the selected flavor's explicit empty MCP file survives only when enabled.
    plugin = tmp_path / "plugin"
    _write_plugin(plugin)
    (plugin / ".mcp.json").write_text('{"mcpServers":{}}', encoding="utf-8")
    alternate = plugin / ".claude-plugin/plugin.json"
    alternate.parent.mkdir()
    alternate.write_text('{"name":"review","mcpServers":"missing.json"}', encoding="utf-8")
    workflow = tmp_path / "workflow.yaml"
    switch = str(enabled).lower()
    workflow.write_text(_plugin_workflow(f"      - name: ./plugin\n        mcp: {switch}\n"))
    collected = _collect(workflow, oci=True)

    manifest = json.loads(collected.files["tree/plugins/review/.github/plugin/plugin.json"])
    assert manifest.get("mcpServers") == (".mcp.json" if enabled else None)
    assert ("tree/plugins/review/.mcp.json" in collected.files) is enabled
    assert "tree/plugins/review/missing.json" not in collected.files
    # Requirement: a reconstructible MCP path does not need an explicit binding.
    assert all(binding.kind != "plugin_mcp" for binding in collected.oci_bindings)


@pytest.mark.parametrize("source", ['{% include "${CHILD:-a.txt}" %}', "${EXTRA}"])
def test_oci_rejects_environment_changes_to_jinja_declarations(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, source: str
) -> None:
    # Requirement: replacing an existing target or adding a directive fails before lookup.
    workflow = tmp_path / "workflow.yaml"
    workflow.write_text(_workflow("!file prompt.md"), encoding="utf-8")
    (tmp_path / "prompt.md").write_text(source, encoding="utf-8")
    (tmp_path / "b.txt").write_text("ordinary text", encoding="utf-8")
    monkeypatch.setenv("CHILD", "b.txt")
    monkeypatch.setenv("EXTRA", '{% include "b.txt" %}')
    assert "tree/main/b.txt" in _collect(workflow).files

    with pytest.raises(OciFormatError, match="changes Jinja routes"):
        _collect(workflow, oci=True)


def test_plugin_manifest_selected_mcp_file_is_collected_only_when_enabled(tmp_path: Path) -> None:
    # Requirement: the manifest-selected MCP source, not an assumed default, follows mcp enablement.
    plugin = tmp_path / "plugin"
    (plugin / ".github" / "plugin").mkdir(parents=True)
    (plugin / "config").mkdir()
    (plugin / ".github" / "plugin" / "plugin.json").write_text(
        '{"name":"review","mcpServers":"config/servers.json"}', encoding="utf-8"
    )
    (plugin / "config" / "servers.json").write_text(
        '{"mcpServers":{"review-tools":{"command":"review"}}}', encoding="utf-8"
    )
    workflow = tmp_path / "workflow.yaml"
    workflow.write_text(_plugin_workflow("      - ./plugin\n"), encoding="utf-8")

    enabled_paths = {entry.logical_path for entry in _collect(workflow).entries}
    workflow.write_text(
        _plugin_workflow("      - name: ./plugin\n        mcp: false\n"), encoding="utf-8"
    )
    disabled_paths = {entry.logical_path for entry in _collect(workflow).entries}

    source = "tree/plugins/review/config/servers.json"
    assert source in enabled_paths
    assert source not in disabled_paths


@pytest.mark.parametrize("inline", [True, False])
@pytest.mark.parametrize("switches", [(True, False), (False, True), (False, False)])
def test_shared_plugin_projection_preserves_selected_union(
    tmp_path: Path, *, inline: bool, switches: tuple[bool, bool]
) -> None:
    # Requirement: independent MCP switches share canonical bytes and exclude unselected components.
    plugin = tmp_path / "plugin"
    _write_plugin(plugin)
    manifest = plugin / ".github/plugin/plugin.json"
    servers = {"review-tools": {"command": "review"}}
    declaration = servers if inline else ".mcp.json"
    manifest.write_text(json.dumps({"name": "review", "mcpServers": declaration}))
    (plugin / "hooks").mkdir()
    (plugin / "hooks/hook.json").write_text('{"unselected":true}')
    workflow = tmp_path / "workflow.yaml"
    workflow.write_text(
        json.dumps(
            {
                "workflow": {"name": "shared-plugin", "entry_point": "first"},
                "agents": [
                    {
                        "name": name,
                        "prompt": "fixture",
                        "skills": [],
                        "plugins": [
                            {"name": "./plugin", "agents": False, "skills": False, "mcp": enabled}
                        ],
                        "routes": [{"to": "$end"}],
                    }
                    for name, enabled in zip(("first", "second"), switches, strict=True)
                ],
            }
        )
    )

    bundle = _collect(workflow)

    canonical = "tree/plugins/review/.github/plugin/plugin.json"
    expected_manifest = {"name": "review", **({"mcpServers": declaration} if any(switches) else {})}
    assert json.loads(bundle.files[canonical]) == expected_manifest
    expected_paths = {canonical}
    if any(switches) and not inline:
        expected_paths.add("tree/plugins/review/.mcp.json")
    assert {p for p in bundle.files if p.startswith("tree/plugins/")} == expected_paths
    assert [selection.plugins for selection in bundle.agent_dependencies] == [
        (("./plugin", "plugins/review"),),
        (("./plugin", "plugins/review"),),
    ]

    # Reversing agents changes authored YAML, but must preserve the plugin payload byte for byte.
    data = json.loads(workflow.read_text())
    data["agents"].reverse()
    workflow.write_text(json.dumps(data))
    reversed_bundle = _collect(workflow)
    assert {p: b for p, b in reversed_bundle.files.items() if p.startswith("tree/plugins/")} == {
        p: b for p, b in bundle.files.items() if p.startswith("tree/plugins/")
    }


@pytest.mark.skipif(os.name == "nt", reason="Symlink semantics require POSIX privileges")
def test_plugin_manifest_symlinked_mcp_file_collects_target(tmp_path: Path) -> None:
    # Requirement: a manifest-selected MCP symlink includes its target bytes in the bundle.
    plugin = tmp_path / "plugin"
    (plugin / ".github" / "plugin").mkdir(parents=True)
    (plugin / "config").mkdir()
    (plugin / ".github" / "plugin" / "plugin.json").write_text(
        '{"name":"review","mcpServers":"config/servers.json"}', encoding="utf-8"
    )
    actual = plugin / "config" / "actual-servers.json"
    actual.write_text('{"mcpServers":{"review-tools":{"command":"review"}}}', encoding="utf-8")
    (plugin / "config" / "servers.json").symlink_to("actual-servers.json")
    workflow = tmp_path / "workflow.yaml"
    workflow.write_text(_plugin_workflow("      - ./plugin\n"), encoding="utf-8")

    bundle = _collect(workflow)
    entries = {entry.logical_path: entry for entry in bundle.entries}

    link = "tree/plugins/review/config/servers.json"
    assert entries[link].link_target == "actual-servers.json"
    assert "tree/plugins/review/config/actual-servers.json" in entries


def test_plugin_manifest_mcp_file_outside_plugin_root_keeps_relative_layout(tmp_path: Path) -> None:
    # Requirement: an authorized manifest MCP path outside the plugin root stays relocatable.
    plugin = tmp_path / "plugins" / "review"
    shared = tmp_path / "plugins" / "shared"
    (plugin / ".github" / "plugin").mkdir(parents=True)
    shared.mkdir(parents=True)
    (plugin / ".github" / "plugin" / "plugin.json").write_text(
        '{"name":"review","mcpServers":"../shared/servers.json"}', encoding="utf-8"
    )
    (shared / "servers.json").write_text(
        '{"mcpServers":{"review-tools":{"command":"review"}}}', encoding="utf-8"
    )
    workflow = tmp_path / "workflow.yaml"
    workflow.write_text(_plugin_workflow("      - ./plugins/review\n"), encoding="utf-8")

    paths = {entry.logical_path for entry in _collect(workflow).entries}

    assert "tree/plugins/shared/servers.json" in paths


@pytest.mark.skipif(os.name == "nt", reason="Symlink semantics require POSIX privileges")
def test_plugin_manifest_external_mcp_symlink_keeps_relative_layout(tmp_path: Path) -> None:
    # Requirement: an external MCP symlink and its target share the portable sibling namespace.
    plugin = tmp_path / "plugins" / "review"
    shared = tmp_path / "plugins" / "shared"
    (plugin / ".github" / "plugin").mkdir(parents=True)
    shared.mkdir(parents=True)
    (plugin / ".github" / "plugin" / "plugin.json").write_text(
        '{"name":"review","mcpServers":"../shared/servers.json"}', encoding="utf-8"
    )
    (shared / "actual-servers.json").write_text(
        '{"mcpServers":{"review-tools":{"command":"review"}}}', encoding="utf-8"
    )
    (shared / "servers.json").symlink_to("actual-servers.json")
    workflow = tmp_path / "workflow.yaml"
    workflow.write_text(_plugin_workflow("      - ./plugins/review\n"), encoding="utf-8")

    bundle = _collect(workflow)
    entries = {entry.logical_path: entry for entry in bundle.entries}

    link = "tree/plugins/shared/servers.json"
    assert entries[link].link_target == "actual-servers.json"
    assert "tree/plugins/shared/actual-servers.json" in entries


@pytest.mark.skipif(os.name == "nt", reason="Symlink semantics require POSIX privileges")
def test_plugin_skill_symlink_collects_directory_target(tmp_path: Path) -> None:
    # Requirement: plugin skill directory links collect their targets into the plugin namespace.
    plugin = tmp_path / "plugin"
    _write_plugin(plugin)
    shared = plugin / "shared-references"
    shared.mkdir()
    (shared / "guide.md").write_text("guide", encoding="utf-8")
    references = plugin / "skills" / "plugin-skill" / "references"
    references.symlink_to("../../shared-references", target_is_directory=True)
    workflow = tmp_path / "workflow.yaml"
    workflow.write_text(_plugin_workflow("      - ./plugin\n"), encoding="utf-8")

    bundle = _collect(workflow)
    entries = {entry.logical_path: entry for entry in bundle.entries}

    link = "tree/plugins/review/skills/plugin-skill/references"
    assert entries[link].link_target == "../../shared-references"
    assert "tree/plugins/review/shared-references/guide.md" in entries


@pytest.mark.skipif(os.name == "nt", reason="Symlink semantics require POSIX privileges")
def test_plugin_skill_symlink_cycle_is_rejected(tmp_path: Path) -> None:
    # Requirement: plugin skill directory link cycles fail explicitly instead of hanging.
    plugin = tmp_path / "plugin"
    _write_plugin(plugin)
    skill = plugin / "skills" / "plugin-skill"
    (skill / "loop").symlink_to(skill, target_is_directory=True)
    workflow = tmp_path / "workflow.yaml"
    workflow.write_text(_plugin_workflow("      - ./plugin\n"), encoding="utf-8")

    with pytest.raises(BundleCycleError, match="Circular bundle directory traversal"):
        _collect(workflow)


@pytest.mark.parametrize(
    ("child_default", "explicit", "child_source", "expected"),
    [
        (None, "claude-agent-sdk", False, "claude"),
        ("claude-agent-sdk", None, False, "copilot"),
        ("copilot", "claude-agent-sdk", True, "claude"),
    ],
)
def test_per_agent_provider_override_selects_plugin_flavor(
    tmp_path: Path,
    child_default: str | None,
    explicit: str | None,
    child_source: bool,
    expected: str,
) -> None:
    # Requirement: each agent resolves plugins with its effective provider's flavor.
    # An OCI file child inherits both the marketplace and the root registry default.
    checkout = tmp_path / "checkout"
    copilot = checkout / "copilot-plugin"
    claude = checkout / "claude-plugin"
    (copilot / ".github" / "plugin").mkdir(parents=True)
    (copilot / ".github" / "plugin" / "plugin.json").write_text(
        '{"name":"review"}', encoding="utf-8"
    )
    (claude / ".claude-plugin").mkdir(parents=True)
    (claude / ".claude-plugin" / "plugin.json").write_text('{"name":"review"}', encoding="utf-8")
    (checkout / ".github" / "plugin").mkdir(parents=True)
    (checkout / ".github" / "plugin" / "marketplace.json").write_text(
        json.dumps({"name": "acme", "plugins": [{"name": "review", "source": "copilot-plugin"}]}),
        encoding="utf-8",
    )
    (checkout / ".claude-plugin").mkdir(exist_ok=True)
    (checkout / ".claude-plugin" / "marketplace.json").write_text(
        json.dumps({"name": "acme", "plugins": [{"name": "review", "source": "claude-plugin"}]}),
        encoding="utf-8",
    )
    workflow = tmp_path / "workflow.yaml"
    top = """\
workflow:
  name: provider-flavor
  entry_point: agent
  runtime:
    provider: copilot
    plugin_sources:
      acme:
        source: ./checkout
"""
    step = """\
agents:
  - name: agent
    prompt: test
    plugins: [review@acme]
    routes:
      - to: $end
"""
    if explicit is not None:
        step = step.replace("    prompt:", f"    provider: {explicit}\n    prompt:")
    if child_default is None:
        workflow.write_text(top + step, encoding="utf-8")
    else:
        source = ""
        if child_source:
            override = tmp_path / "override/.claude-plugin/plugin.json"
            override.parent.mkdir(parents=True)
            override.write_text('{"name":"review","description":"child"}', encoding="utf-8")
            source = "    plugin_sources: {acme: {source: ./override}}\n"
        (tmp_path / "child.yaml").write_text(
            "workflow:\n  name: child\n  entry_point: agent\n  runtime:\n"
            f"    provider: {child_default}\n{source}{step}",
            encoding="utf-8",
        )
        workflow.write_text(
            top + "agents:\n  - name: agent\n    type: workflow\n    workflow: ./child.yaml\n"
            "    routes: [{to: $end}]\n",
            encoding="utf-8",
        )

    bundle = _collect(workflow, oci=child_default is not None)

    convention = ".claude-plugin" if expected == "claude" else ".github/plugin"
    target = f"tree/plugins/review/{convention}/plugin.json"
    assert bundle.manifest.plugins_topology["review"] == target
    assert bundle.descriptor.provenance.plugins[0].flavor == expected
    description = json.loads(bundle.files[target]).get("description")
    assert description == ("child" if child_source else None)
    if child_default is not None:
        (binding,) = bundle.oci_bindings
        assert binding.owner == "tree/main/child.yaml"
        assert binding.targets == (target,)
        assert binding.flavor == expected


def test_plugin_skills_switch_excludes_skill_content_and_topology(tmp_path: Path) -> None:
    # Requirement: disabling plugin skills removes their files and topology dependency.
    plugin = tmp_path / "plugin"
    _write_plugin(plugin)
    workflow = tmp_path / "workflow.yaml"
    workflow.write_text(
        _plugin_workflow("      - name: ./plugin\n        skills: false\n"),
        encoding="utf-8",
    )

    bundle = _collect(workflow)
    paths = {entry.logical_path for entry in bundle.entries}

    assert all(not path.startswith("tree/plugins/review/skills/") for path in paths)
    assert "plugin-skill" not in bundle.manifest.skills_topology
    assert "tree/plugins/review/agents/reviewer.agent.md" in paths
    assert "tree/plugins/review/.mcp.json" in paths


def test_declared_skill_shadows_same_named_plugin_skill(tmp_path: Path) -> None:
    # Requirement: declared skills win plugin collisions in bundle topology as at runtime.
    name = "shared"
    declared = tmp_path / "declared" / name
    declared.mkdir(parents=True)
    (declared / "SKILL.md").write_text(
        f"---\nname: {name}\ndescription: Test.\n---\n\nDeclared body.\n", encoding="utf-8"
    )
    plugin = tmp_path / "plugin"
    _write_plugin(plugin, skill=name)
    workflow = tmp_path / "workflow.yaml"
    workflow.write_text(
        _plugin_workflow(
            "      - ./plugin\n",
            skills="    skills: [./declared/shared]\n",
        ),
        encoding="utf-8",
    )
    collector_warnings: list[str] = []

    bundle = collect_bundle(
        workflow,
        environment=None,
        allow_network=False,
        on_warning=collector_warnings.append,
    )
    runtime_warnings: list[str] = []
    declared_skills = resolve_effective_skills(
        ["./declared/shared"],
        sources=(),
        exclude=(),
        base_dir=tmp_path,
        on_warning=runtime_warnings.append,
    )
    plugin_skills = list(
        resolve_plugins(
            [PluginDef(name="./plugin")],
            base_dir=tmp_path,
            flavor="copilot",
        )[0].skills
    )
    runtime_winner = _merge_skills(
        declared_skills, plugin_skills, on_warning=runtime_warnings.append
    )[0]
    paths = {entry.logical_path for entry in bundle.entries}

    assert runtime_winner.directory == declared
    assert bundle.manifest.skills_topology[name] == "tree/skills/shared/SKILL.md"
    assert "tree/skills/shared/SKILL.md" in paths
    assert "tree/plugins/review/skills/shared/SKILL.md" in paths
    assert collector_warnings == runtime_warnings
    assert "shadowed by the declared skill" in collector_warnings[0]


def test_assets_hidden_rules_and_additional_root(tmp_path: Path) -> None:
    # Requirement: assets honor hidden glob rules and use stable additional-root metadata.
    (tmp_path / "run.sh").write_text("run", encoding="utf-8")
    (tmp_path / ".github").mkdir()
    (tmp_path / ".github" / "ci.sh").write_text("ci", encoding="utf-8")
    (tmp_path / ".git").mkdir()
    (tmp_path / ".git" / "secret.sh").write_text("secret", encoding="utf-8")
    outside = tmp_path.parent / f"{tmp_path.name}-assets"
    outside.mkdir()
    (outside / "data.txt").write_text("data", encoding="utf-8")
    authored = f"../{outside.name}"
    workflow = tmp_path / "workflow.yaml"
    workflow.write_text(
        _workflow(
            "inline",
            extra_workflow=(
                "\n    assets: ['*.sh', '.github/**', '**', "
                f"'{authored}/data.txt']\n    additional_roots: ['{authored}']"
            ),
        ),
        encoding="utf-8",
    )

    bundle = _collect(workflow)
    paths = {entry.logical_path for entry in bundle.entries}

    assert "tree/main/run.sh" in paths
    assert "tree/main/.github/ci.sh" in paths
    assert all("/.git/" not in f"/{path}/" for path in paths)
    root_entry = next(entry for entry in bundle.entries if entry.logical_path.endswith("data.txt"))
    assert root_entry.origin_detail == "asset:3;additional_root=00"
    assert str(outside.parent) not in root_entry.origin_detail


def test_additional_root_is_permission_not_inclusion(tmp_path: Path) -> None:
    # Requirement: granting a root never implicitly bundles its files or grants native ownership.
    project = tmp_path / "project"
    project.mkdir()
    shared = tmp_path / "shared"
    shared.mkdir()
    (shared / "not-selected.txt").write_bytes(b"not selected")
    workflow = project / "workflow.yaml"
    workflow.write_text(
        _workflow("inline", extra_workflow="\n    additional_roots: [../shared]"),
        encoding="utf-8",
    )

    bundle = _collect(workflow)

    assert set(bundle.files) == {"tree/main/workflow.yaml"}
    assert (str(shared), "roots/00") in bundle.source_roots
    assert bundle.agent_paths == ()


@pytest.mark.parametrize("provider", ["claude", "openai"])
@pytest.mark.parametrize(
    "frontmatter",
    [
        "description: Fixture.",
        "name: local-guide",
        "name: [local-guide]\ndescription: Fixture.",
        "name: local-guide\ndescription: invalid: scalar",
    ],
)
def test_eager_collection_rejects_invalid_original_frontmatter(
    tmp_path: Path, provider: str, frontmatter: str
) -> None:
    # Requirement: freezing identity must still parse and validate the original skill manifest.
    skill = tmp_path / "skills/local-guide"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text(f"---\n{frontmatter}\n---\nBody.\n")
    workflow = tmp_path / "workflow.yaml"
    workflow.write_text(
        _workflow("fixture").replace(
            "    prompt: fixture",
            f"    prompt: fixture\n    provider: {provider}\n    skills: [./skills/local-guide]",
        )
    )

    with pytest.raises(SkillManifestError):
        _collect(workflow)


def test_native_collection_rejects_distinct_frontmatter_identity(tmp_path: Path) -> None:
    # Requirement: native SDK skill qualification still requires name equal to directory basename.
    plugin = tmp_path / "plugin"
    _write_plugin(plugin, skill="local-guide")
    manifest = plugin / "skills/local-guide/SKILL.md"
    manifest.write_text(manifest.read_text().replace("name: local-guide", "name: acme-guide"))
    workflow = tmp_path / "workflow.yaml"
    workflow.write_text(
        _workflow("fixture").replace(
            "    prompt: fixture",
            "    prompt: fixture\n    provider: claude-agent-sdk\n"
            "    skills: [./plugin/skills/local-guide]",
        )
    )

    with pytest.raises(SkillPluginError, match="matches nothing"):
        _collect(workflow)


@pytest.mark.parametrize("provider", ["claude-agent-sdk", "copilot"])
def test_standalone_native_skill_preserves_only_its_owning_topology(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, provider: str
) -> None:
    # Requirement: native root loading retains the owner, not unselected sibling components.
    monkeypatch.setenv("CONDUCTOR_HOME", str(tmp_path / "home"))
    project = tmp_path / "project"
    project.mkdir()
    plugin = tmp_path / "plugin"
    _write_plugin(plugin)
    sibling = plugin / "skills" / "unselected"
    sibling.mkdir()
    (sibling / "SKILL.md").write_text(
        "---\nname: unselected\ndescription: Test.\n---\n\nUnselected.\n", encoding="utf-8"
    )
    (plugin / "hooks").mkdir()
    (plugin / "hooks" / "unsafe.sh").write_bytes(b"exit 99")
    skill = plugin / "skills" / "plugin-skill"
    workflow = project / "workflow.yaml"
    workflow.write_text(
        _workflow("inline").replace(
            "    prompt: inline",
            f"    prompt: inline\n    provider: {provider}\n"
            "    skills: [../plugin/skills/plugin-skill]",
        ),
        encoding="utf-8",
    )

    bundle = _collect(workflow)
    store = publish_bundle(bundle.manifest, bundle.files, bundle.links)
    staged = store / "tree" / dict(bundle.agent_paths)[str(skill)]
    owner = resolve_skill_plugin(staged)

    assert (staged / "SKILL.md").read_bytes() == (skill / "SKILL.md").read_bytes()
    assert bundle.agent_dependencies[0].skills[0].frontmatter_name == "plugin-skill"
    if provider == "claude-agent-sdk":
        assert owner is not None
        assert owner.plugin_root == store / "tree/skills/plugin-skill/plugin"
        assert dict(bundle.agent_paths)[str(plugin)] == "skills/plugin-skill/plugin"
        assert bundle.manifest.plugins_topology == {
            "review": "tree/skills/plugin-skill/plugin/.github/plugin/plugin.json"
        }
        assert set(bundle.files) == {
            "tree/main/workflow.yaml",
            "tree/skills/plugin-skill/plugin/.github/plugin/plugin.json",
            "tree/skills/plugin-skill/plugin/skills/plugin-skill/SKILL.md",
        }
        assert resolve_plugins([PluginDef(name=str(owner.plugin_root))])[0].mcp_servers == {}
    else:
        assert owner is None
        assert bundle.manifest.plugins_topology == {}
        assert bundle.manifest.skills_topology == {
            "plugin-skill": "tree/skills/plugin-skill/SKILL.md"
        }


@pytest.mark.parametrize("full_first", [False, True])
@pytest.mark.parametrize(
    "manifest_symlink",
    [
        False,
        pytest.param(
            True,
            marks=pytest.mark.skipif(
                os.name == "nt", reason="Symlink semantics require POSIX privileges"
            ),
        ),
    ],
)
def test_skill_only_owner_excludes_inline_components_when_another_agent_selects_full_plugin(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    full_first: bool,
    manifest_symlink: bool,
) -> None:
    # Requirement: a skill-only native owner stays narrow even when its full plugin is staged.
    monkeypatch.setenv("CONDUCTOR_HOME", str(tmp_path / "home"))
    plugin = tmp_path / "owner"
    (plugin / ".claude-plugin").mkdir(parents=True)
    manifest = {
        "name": "owner",
        "mcpServers": {"unselected": {"command": "NEVER_RUN_UNSELECTED"}},
        "hooks": {"SessionStart": [{"hooks": [{"type": "command", "command": "NEVER_RUN_HOOK"}]}]},
        "agents": ["../unselected-agent.md"],
        "skills": ["../unselected-skill"],
        "commands": {"unselected": "NEVER_RUN_COMMAND"},
    }
    manifest_path = plugin / ".claude-plugin/plugin.json"
    source_manifest = json.dumps(manifest).encode()
    if manifest_symlink:
        (plugin / "manifest-source.json").write_bytes(source_manifest)
        manifest_path.symlink_to("../manifest-source.json")
    else:
        manifest_path.write_bytes(source_manifest)
    for name in ("task", "sibling"):
        directory = plugin / "skills" / name
        directory.mkdir(parents=True)
        (directory / "SKILL.md").write_text(
            f"---\nname: {name}\ndescription: Fixture.\n---\n\nSUCCESS is inert fixture data.\n",
            encoding="utf-8",
        )
    (plugin / "agents").mkdir()
    (plugin / "agents/reviewer.md").write_text(
        "---\nname: reviewer\ndescription: Fixture.\n---\n\nReview.\n", encoding="utf-8"
    )
    project = tmp_path / "project"
    project.mkdir()
    skill_only = {
        "name": "skill-only",
        "prompt": "fixture",
        "skills": ["../owner/skills/task"],
        "plugins": [],
        "routes": [{"to": "$end"}],
    }
    full = {
        "name": "full",
        "prompt": "fixture",
        "skills": [],
        "plugins": ["../owner"],
        "routes": [{"to": "$end"}],
    }
    agents = [full, skill_only] if full_first else [skill_only, full]
    agents.append(
        {
            "name": "sibling-only",
            "prompt": "fixture",
            "skills": ["../owner/skills/sibling"],
            "plugins": [],
            "routes": [{"to": "$end"}],
        }
    )
    workflow = project / "workflow.yaml"
    workflow.write_text(
        json.dumps(
            {
                "workflow": {
                    "name": "scoped-owner",
                    "entry_point": agents[0]["name"],
                    "runtime": {"provider": "claude-agent-sdk"},
                },
                "agents": agents,
            }
        ),
        encoding="utf-8",
    )

    bundle = _collect(workflow)
    store = publish_bundle(bundle.manifest, bundle.files, bundle.links)
    tree = store / "tree"
    selections = {dependency.step: dependency for dependency in bundle.agent_dependencies}
    narrow = selections["skill-only"]
    assert narrow.plugins == ()
    assert [selected.name for selected in narrow.skills] == ["task"]
    owner = resolve_skill_plugin(tree / narrow.skills[0].directory)
    assert owner is not None
    narrow_manifest = json.loads(
        (owner.plugin_root / ".claude-plugin/plugin.json").read_text(encoding="utf-8")
    )
    resolved = resolve_plugins(
        [PluginDef(name=str(owner.plugin_root))], base_dir=tree / "main", flavor="claude"
    )[0]
    assert resolved.mcp_servers == {}
    assert narrow_manifest == {"name": "owner"}
    assert not (owner.plugin_root / ".claude-plugin/plugin.json").is_symlink()
    assert owner.qualified_name == "owner:task"
    assert narrow.skills[0].owner_root == owner.plugin_root.relative_to(tree).as_posix()
    assert resolved.agents == ()
    assert [selected.name for selected in resolved.skills] == ["task"]
    assert narrow.skills[0].frontmatter_name == "task"
    full_root = tree / selections["full"].plugins[0][1]
    full_plugin = resolve_plugins(
        [PluginDef(name=str(full_root))], base_dir=tree / "main", flavor="claude"
    )[0]
    assert owner.plugin_root != full_root
    assert full_plugin.mcp_servers == manifest["mcpServers"]
    assert len(full_plugin.agents) == 1
    assert {selected.name for selected in full_plugin.skills} == {"task", "sibling"}
    assert {selected.directory for selected in selections["full"].skills} == {
        f"plugins/owner/skills/{name}" for name in ("task", "sibling")
    }
    assert {selected.frontmatter_name for selected in selections["full"].skills} == {
        "task",
        "sibling",
    }
    full_manifest = json.loads(
        (full_root / ".claude-plugin/plugin.json").read_text(encoding="utf-8")
    )
    assert not {"hooks", "commands", "agents", "skills"}.intersection(full_manifest)
    sibling_owner = resolve_skill_plugin(tree / selections["sibling-only"].skills[0].directory)
    assert sibling_owner is not None
    assert sibling_owner.plugin_root not in {owner.plugin_root, full_root}
    sibling_plugin = resolve_plugins([PluginDef(name=str(sibling_owner.plugin_root))])[0]
    assert [selected.name for selected in sibling_plugin.skills] == ["sibling"]
    assert sibling_plugin.mcp_servers == {}
    assert sibling_plugin.agents == ()
    assert manifest_path.read_bytes() == source_manifest


@pytest.mark.skipif(os.name == "nt", reason="Symlink semantics require POSIX privileges")
def test_skill_owner_metadata_does_not_authorize_its_other_files(tmp_path: Path) -> None:
    # Requirement: retaining an owning manifest does not widen the skill's filesystem grant.
    project = tmp_path / "project"
    project.mkdir()
    plugin = tmp_path / "plugin"
    _write_plugin(plugin)
    (plugin / "private.txt").write_bytes(b"private")
    (plugin / "skills/plugin-skill/private.txt").symlink_to("../../private.txt")
    workflow = project / "workflow.yaml"
    workflow.write_text(
        _workflow("inline").replace(
            "    prompt: inline",
            "    prompt: inline\n    provider: claude-agent-sdk\n"
            "    skills: [../plugin/skills/plugin-skill]",
        ),
        encoding="utf-8",
    )

    with pytest.raises(BundleSymlinkEscapeError):
        _collect(workflow)


@pytest.mark.parametrize("discovered", [False, True])
def test_native_skill_owner_rejects_permission_injection_without_widening_discovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, discovered: bool
) -> None:
    # Requirement: malformed native owner names fail declared skills but only skip discovery.
    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    plugin = home / ".copilot"
    _write_plugin(plugin)
    (plugin / ".github/plugin/plugin.json").write_text(
        '{"name":"review),Skill(*)"}', encoding="utf-8"
    )
    project = tmp_path / "project"
    project.mkdir()
    workflow = project / "workflow.yaml"
    document = _workflow("inline").replace(
        "    prompt: inline", "    provider: claude-agent-sdk\n    prompt: inline"
    )
    if discovered:
        document = document.replace(
            "  bundle: {}", "  runtime:\n    skill_discovery:\n      sources: [personal]"
        )
    else:
        document = document.replace(
            "    prompt: inline",
            f"    prompt: inline\n    skills: [{json.dumps(str(plugin / 'skills/plugin-skill'))}]",
        )
    workflow.write_text(document, encoding="utf-8")

    if discovered:
        bundle = _collect(workflow)
        assert bundle.manifest.skills_topology == {}
        assert bundle.agent_dependencies[0].skills == ()
    else:
        with pytest.raises(SkillPluginError):
            _collect(workflow)


def test_personal_discovery_and_staged_bytes_are_frozen_across_agents_and_children(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Requirement: personal discovery runs once; later host additions and edits cannot leak in.
    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("CONDUCTOR_HOME", str(tmp_path / "conductor-home"))
    skill = home / ".copilot/skills/frozen"
    skill.mkdir(parents=True)
    original = b"---\nname: frozen\ndescription: Test.\n---\n\nOriginal.\n"
    (skill / "SKILL.md").write_bytes(original)
    project = tmp_path / "project"
    child = project / "nested/child.yaml"
    child.parent.mkdir(parents=True)
    child.write_text(
        _workflow("inline").replace(
            "  bundle: {}", "  runtime:\n    skill_discovery:\n      sources: [personal]"
        ),
        encoding="utf-8",
    )
    workflow = project / "workflow.yaml"
    workflow.write_text(
        child.read_text(encoding="utf-8")
        + "  - name: again\n    prompt: again\n    routes:\n      - to: child\n"
        "  - name: child\n    type: workflow\n    workflow: nested/child.yaml\n"
        "    routes:\n      - to: $end\n",
        encoding="utf-8",
    )
    scans = 0
    resolve = collector_module.resolve_effective_skills

    def counted_resolve(
        entries: Sequence[str],
        *,
        sources: Sequence[DiscoverySource],
        exclude: Sequence[str],
        base_dir: Path,
        on_warning: Callable[[str], None],
    ) -> list[ResolvedSkill]:
        nonlocal scans
        scans += bool(sources)
        return resolve(
            entries, sources=sources, exclude=exclude, base_dir=base_dir, on_warning=on_warning
        )

    collect_skill = collector_module._Collector._collect_skill
    mutated = False

    def mutate_after_staging(
        collector: collector_module._Collector, selected: ResolvedSkill
    ) -> None:
        nonlocal mutated
        collect_skill(collector, selected)
        if not mutated:
            mutated = True
            (skill / "SKILL.md").write_bytes(original + b"host mutation")
            late = skill.parent / "late"
            late.mkdir()
            (late / "SKILL.md").write_bytes(b"---\nname: late\ndescription: Late.\n---\n\nLate.\n")

    monkeypatch.setattr(collector_module, "resolve_effective_skills", counted_resolve)
    monkeypatch.setattr(collector_module._Collector, "_collect_skill", mutate_after_staging)

    bundle = _collect(workflow)
    store = publish_bundle(bundle.manifest, bundle.files, bundle.links)

    assert scans == 1
    assert (store / "tree/skills/frozen/SKILL.md").read_bytes() == original
    assert set(bundle.manifest.skills_topology) == {"frozen"}
    assert len(bundle.agent_dependencies) == 3
    for dependencies in bundle.agent_dependencies:
        assert [
            (selected.name, selected.directory, selected.discovered)
            for selected in dependencies.skills
        ] == [("frozen", "skills/frozen", True)]


def test_additional_root_origin_is_independent_of_host_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Requirement: different host paths and basenames produce identical manifests and digests.
    def collect_under(host: Path, root_name: str) -> CollectedBundle:
        project = host / "project"
        outside = host / root_name
        project.mkdir(parents=True)
        outside.mkdir()
        (outside / "data.txt").write_text("data", encoding="utf-8")
        monkeypatch.setenv("BUNDLE_SHARED_ROOT", str(outside))
        workflow = project / "workflow.yaml"
        workflow.write_text(
            _workflow(
                "inline",
                extra_workflow=(
                    "\n    assets: ['../${ROOT_NAME}/data.txt']"
                    "\n    additional_roots: ['${BUNDLE_SHARED_ROOT}']"
                ),
            ),
            encoding="utf-8",
        )
        monkeypatch.setenv("ROOT_NAME", root_name)
        return _collect(workflow)

    first = collect_under(tmp_path / "first-host-location", "shared-one")
    second = collect_under(tmp_path / "different-host-location", "other-assets")

    first_entry = next(entry for entry in first.entries if entry.logical_path.endswith("data.txt"))
    second_entry = next(
        entry for entry in second.entries if entry.logical_path.endswith("data.txt")
    )
    assert first_entry == second_entry
    assert first_entry.logical_path == "tree/roots/00/data.txt"
    assert first_entry.origin_detail == "asset:0;additional_root=00"
    assert first.manifest.bundle_digest == second.manifest.bundle_digest


def test_dynamic_template_and_unset_environment_fail_precisely(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Requirement: dynamic targets are typed errors and env expansion keeps ConfigurationError.
    prompt = tmp_path / "prompt.md"
    workflow = tmp_path / "workflow.yaml"
    workflow.write_text(_workflow("!file prompt.md"), encoding="utf-8")
    prompt.write_text("line\n{% include target %}", encoding="utf-8")
    with pytest.raises(BundleDynamicTemplateError, match="include.*line 2"):
        _collect(workflow)
    monkeypatch.delenv("BUNDLE_MISSING", raising=False)
    prompt.write_text("{% include '${BUNDLE_MISSING}.md' %}", encoding="utf-8")
    with pytest.raises(ConfigurationError, match="BUNDLE_MISSING"):
        _collect(workflow)


def test_root_escape_and_missing_declared_root_fail(tmp_path: Path) -> None:
    # Requirement: local escapes need authorization and declared roots must exist.
    outside = tmp_path.parent / f"{tmp_path.name}-prompt.md"
    outside.write_text("outside", encoding="utf-8")
    workflow = tmp_path / "workflow.yaml"
    workflow.write_text(_workflow(f"!file ../{outside.name}"), encoding="utf-8")
    with pytest.raises(BundleRootEscapeError, match="additional_roots"):
        _collect(workflow)
    workflow.write_text(
        _workflow("inline", extra_workflow="\n    additional_roots: [missing-root]"),
        encoding="utf-8",
    )
    with pytest.raises(BundleError, match="does not exist"):
        _collect(workflow)


@pytest.mark.skipif(os.name == "nt", reason="Symlink semantics require POSIX privileges")
def test_symlink_payload_and_escape(tmp_path: Path) -> None:
    # Requirement: in-root links hash their linkname while escaping targets are rejected.
    target = tmp_path / "target.txt"
    target.write_text("target", encoding="utf-8")
    link = tmp_path / "link.txt"
    link.symlink_to("target.txt")
    workflow = tmp_path / "workflow.yaml"
    workflow.write_text(
        _workflow("inline", extra_workflow="\n    assets: [link.txt]"), encoding="utf-8"
    )
    bundle = _collect(workflow)
    entry = next(item for item in bundle.entries if item.logical_path.endswith("link.txt"))
    assert entry.digest == f"sha256:{hashlib.sha256(b'target.txt').hexdigest()}"
    assert bundle.links[entry.logical_path] == "target.txt"

    link.unlink()
    outside = tmp_path.parent / f"{tmp_path.name}-outside.txt"
    outside.write_text("outside", encoding="utf-8")
    link.symlink_to(outside)
    with pytest.raises(BundleSymlinkEscapeError):
        _collect(workflow)


@pytest.mark.skipif(os.name == "nt", reason="Symlink semantics require POSIX privileges")
def test_include_and_asset_symlinks_collect_components_and_directory_targets(
    tmp_path: Path,
) -> None:
    # Requirement: include and asset links retain links and recursively collect authorized targets.
    real_prompts = tmp_path / "real-prompts"
    real_prompts.mkdir()
    (real_prompts / "prompt.md").write_text("prompt", encoding="utf-8")
    (tmp_path / "prompts").symlink_to(real_prompts, target_is_directory=True)
    real_assets = tmp_path / "real-assets"
    nested = real_assets / "nested"
    nested.mkdir(parents=True)
    (nested / "data.txt").write_text("data", encoding="utf-8")
    (tmp_path / "assets-link").symlink_to(real_assets, target_is_directory=True)
    workflow = tmp_path / "workflow.yaml"
    workflow.write_text(
        _workflow(
            "!file prompts/prompt.md",
            extra_workflow="\n    assets: [assets-link]",
        ),
        encoding="utf-8",
    )

    bundle = _collect(workflow)
    entries = {entry.logical_path: entry for entry in bundle.entries}

    assert entries["tree/main/prompts"].link_target == "real-prompts"
    assert "tree/main/real-prompts/prompt.md" in entries
    assert entries["tree/main/assets-link"].link_target == "real-assets"
    assert "tree/main/real-assets/nested/data.txt" in entries


@pytest.mark.skipif(os.name == "nt", reason="Symlink semantics require POSIX privileges")
def test_recursive_asset_symlink_cycle_is_rejected(tmp_path: Path) -> None:
    # Requirement: recursive directory symlink cycles fail explicitly instead of hanging.
    assets = tmp_path / "assets"
    assets.mkdir()
    (assets / "loop").symlink_to(assets, target_is_directory=True)
    workflow = tmp_path / "workflow.yaml"
    workflow.write_text(
        _workflow("inline", extra_workflow="\n    assets: [assets]"), encoding="utf-8"
    )

    with pytest.raises(BundleCycleError, match="Circular bundle symlink"):
        _collect(workflow)


def test_cycle_depth_constant_and_caps(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Requirement: inode cycles fail explicitly, depth constants match, and caps name actual values.
    assert MAX_SUBWORKFLOW_DEPTH == _MAX_SUBWORKFLOW_VALIDATION_DEPTH
    a = tmp_path / "a.yaml"
    b = tmp_path / "b.yaml"
    template = """\
workflow:
  name: cycle
  entry_point: nested
agents:
  - name: nested
    type: workflow
    workflow: {target}
    routes:
      - to: $end
"""
    a.write_text(template.format(target="b.yaml"), encoding="utf-8")
    b.write_text(template.format(target="a.yaml"), encoding="utf-8")
    with pytest.raises(BundleCycleError, match="a.yaml.*b.yaml.*a.yaml"):
        _collect(a)

    workflow = tmp_path / "simple.yaml"
    workflow.write_text(_workflow("inline"), encoding="utf-8")
    monkeypatch.setattr(collector_module, "MAX_BUNDLE_ENTRIES", 0)
    with pytest.raises(BundleCapsError, match="maximum 0, actual 1"):
        _collect(workflow)


def test_git_provenance_intersects_dirty_bundled_files(tmp_path: Path) -> None:
    # Requirement: git provenance reports only modified files that are part of the bundle.
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=tmp_path, check=True)
    workflow = tmp_path / "workflow.yaml"
    prompt = tmp_path / "prompt.md"
    untouched = tmp_path / "untouched.txt"
    workflow.write_text(_workflow("!file prompt.md"), encoding="utf-8")
    prompt.write_text("original", encoding="utf-8")
    untouched.write_text("original", encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=tmp_path, check=True)
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.invalid",
            "commit",
            "-qm",
            "initial",
        ],
        cwd=tmp_path,
        check=True,
    )
    prompt.write_text("dirty", encoding="utf-8")
    untouched.write_text("dirty", encoding="utf-8")

    provenance = _collect(workflow).descriptor.provenance.git

    assert provenance is not None
    assert "tree/main/prompt.md" in provenance.dirty
    assert "tree/main/workflow.yaml" not in provenance.dirty
    assert all("untouched.txt" not in path for path in provenance.dirty)
