"""Host path spelling stays separate from Docker workspace spelling."""

from __future__ import annotations

import hashlib
import json
import os
from dataclasses import replace
from pathlib import Path

import pytest

from conductor.exceptions import ConfigurationError
from conductor.execution.docker_paths import map_agent_paths
from conductor.execution.types import AgentSpec, BundleRef, BundleSourcePaths


def _bundle(tmp_path: Path, *, skill: Path | None = None) -> BundleRef:
    store = tmp_path / "bundle"
    (store / "tree/main").mkdir(parents=True)
    logical = "tree/skills/review/SKILL.md"
    entries = []
    if skill is not None:
        entries.append(
            {
                "logical_path": logical,
                "digest": "sha256:" + hashlib.sha256((skill / "SKILL.md").read_bytes()).hexdigest(),
            }
        )
    (store / "bundle.json").write_text(
        json.dumps(
            {
                "entries": entries,
                "skills_topology": {"review": logical} if skill is not None else {},
                "plugins_topology": {},
            }
        ),
        encoding="utf-8",
    )
    return BundleRef("sha256:test", str(store))


def _spec() -> AgentSpec:
    return AgentSpec(
        name="agent",
        execution_id="exec-1",
        model_provider="copilot",
        model=None,
        rendered_prompt="work",
    )


def test_skill_host_case_uses_platform_normcase(tmp_path: Path) -> None:
    # Requirement: Windows case aliases resolve, while POSIX paths remain case-sensitive.
    skill = tmp_path / "SkillReview"
    skill.mkdir()
    (skill / "SKILL.md").write_text("skill", encoding="utf-8")
    bundle = _bundle(tmp_path, skill=skill)
    spec = replace(_spec(), skill_directories=(str(skill),))
    exact = replace(bundle, agent_paths=((str(skill), "skills/review"),))
    assert map_agent_paths(spec, exact).spec.skill_directories == ("/workspace/skills/review",)

    alias = str(skill).swapcase()
    differently_cased = replace(bundle, agent_paths=((alias, "skills/review"),))
    if os.path.normcase(alias) == os.path.normcase(str(skill)):
        assert map_agent_paths(spec, differently_cased).spec.skill_directories == (
            "/workspace/skills/review",
        )
    else:
        with pytest.raises(ConfigurationError, match="not present in the staged bundle"):
            map_agent_paths(spec, differently_cased)


def test_relative_working_dir_uses_host_separators(tmp_path: Path) -> None:
    # Requirement: host separators resolve before the path is emitted as a POSIX workspace path.
    bundle = _bundle(tmp_path)
    for authored in ["src/pkg", r"src\pkg"]:
        parts = Path(os.path.normpath(authored)).parts
        assert map_agent_paths(
            replace(_spec(), working_dir=authored), bundle
        ).working_dir_candidates == ("/workspace/main/" + "/".join(parts),)


@pytest.mark.parametrize("authored", ["/workspace/generated", "/workspace/main/../generated"])
def test_container_cwd_precedes_host_path_parsing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, authored: str
) -> None:
    # Requirement: Windows must not reinterpret a POSIX container path as host-relative.
    bundle = replace(_bundle(tmp_path), root="registry/test")
    host_isabs = os.path.isabs
    monkeypatch.setattr(os.path, "isabs", lambda path: path != authored and host_isabs(path))
    assert map_agent_paths(
        replace(_spec(), working_dir=authored), bundle
    ).working_dir_candidates == ("/workspace/generated",)


@pytest.mark.parametrize(
    ("cwd", "expected"), [(None, "/workspace/main"), ("./generated", "/workspace/main/generated")]
)
def test_composition_uses_root_cwd_and_source_specific_skills(
    tmp_path: Path, cwd: str | None, expected: str
) -> None:
    # Requirement: a shared cwd base does not merge skills from distinct OCI manifests.
    skill = tmp_path / "SkillReview"
    working = tmp_path / "checkout"
    one, two, third = (f"oci/{digit * 64}" for digit in "123")
    logical = "tree/skills/review/SKILL.md"
    paths = BundleSourcePaths(
        str(tmp_path),
        "main",
        ((str(working), "main"),),
        ((str(skill), "skills/review"),),
        {logical: "sha256:" + "4" * 64},
        {"review": logical},
        {},
    )
    bundle = replace(
        _bundle(tmp_path),
        sources={one: paths, two: paths, third: replace(paths, skills_topology={})},
    )
    spec = replace(_spec(), working_dir=cwd, skill_directories=(str(skill),))
    for prefix in (one, two):
        mapped = map_agent_paths(replace(spec, workspace_prefix=prefix), bundle)
        assert mapped.working_dir_candidates == (expected,)
        assert mapped.spec.skill_directories == (f"/workspace/{prefix}/skills/review",)
    with pytest.raises(ConfigurationError, match="staged bundle topology"):
        map_agent_paths(replace(spec, workspace_prefix=third), bundle)
    with pytest.raises(ConfigurationError, match="escapes the staged bundle"):
        map_agent_paths(
            replace(spec, workspace_prefix=one, working_dir="/workspace/../outside"), bundle
        )
