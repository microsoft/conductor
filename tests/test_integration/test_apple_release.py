"""Run the candidate builder with an inert executable and fake Apple utilities."""

from __future__ import annotations

import hashlib
import importlib.util
import os
import plistlib
import zipfile
from pathlib import Path
from types import ModuleType
from unittest.mock import AsyncMock, Mock

import pytest

from conductor.providers._apple import installation

SCRIPT = Path(__file__).resolve().parents[2] / ".github/scripts/apple-release.py"


@pytest.fixture
def builder(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    spec = importlib.util.spec_from_file_location("apple_release", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(module, "run", Mock(side_effect=AssertionError("unexpected command")))
    monkeypatch.setattr(module, "check_build", AsyncMock())
    monkeypatch.setattr(installation, "install_archive", Mock(return_value=tmp_path / "a/b/c"))
    monkeypatch.setattr(installation, "resolve_helper", Mock(return_value=tmp_path / "verified"))
    monkeypatch.setenv("GITHUB_OUTPUT", str(tmp_path / "outputs"))
    monkeypatch.setenv("APPLE_TEAM_ID", installation.TEAM_ID)
    monkeypatch.setenv("APPLE_SIGNING_IDENTITY", "a" * 40)
    return module


@pytest.mark.parametrize("key", ["APPLE_TEAM_ID", "APPLE_SIGNING_IDENTITY"])
def test_unconfigured_signing_never_runs_a_tool(
    builder: ModuleType, monkeypatch: pytest.MonkeyPatch, key: str
) -> None:
    monkeypatch.delenv(key)
    with pytest.raises(SystemExit, match="approved Apple team"):
        builder.sign(Path("unsigned"), "v1.0.0", Path("out"))
    builder.run.assert_not_called()


@pytest.mark.parametrize("failure", ["rejected", "invalid-ticket", "untrusted", ""])
def test_only_verified_stapled_bytes_can_be_exported(
    builder: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    app = tmp_path / installation.APP
    executable = app / installation.EXECUTABLE
    executable.parent.mkdir(parents=True)
    executable.write_bytes(b"harmless fixture")
    (app / "Contents/Info.plist").write_bytes(plistlib.dumps({}))
    destination = tmp_path / "out"
    ticket = app / "Contents/CodeResources"

    def fake(*args: str | Path) -> str:
        if "notarytool" in args:
            with zipfile.ZipFile(tmp_path / "submit.zip") as submission:
                assert f"{app.name}/Contents/CodeResources" not in submission.namelist()
            return '{"status":"Invalid"}' if failure == "rejected" else '{"status":"Accepted"}'
        if "staple" in args:
            ticket.write_bytes(b"ticket")
        if "validate" in args and failure == "invalid-ticket":
            raise ValueError("invalid-ticket")
        return ""

    monkeypatch.setattr(builder, "run", fake)
    if failure == "untrusted":
        monkeypatch.setattr(installation, "install_archive", Mock(side_effect=ValueError(failure)))
    if failure:
        with pytest.raises((SystemExit, ValueError), match="Accepted|invalid-ticket|untrusted"):
            builder.sign(app, "v1.2.3-beta.2", destination)
        assert not destination.exists()
        assert not Path(os.environ["GITHUB_OUTPUT"]).exists()
        builder.check_build.assert_not_called()
        return

    builder.sign(app, "v1.2.3-beta.2", destination)
    archive = destination / installation.ASSET
    with zipfile.ZipFile(archive) as bundle:
        assert bundle.read(f"{app.name}/Contents/CodeResources") == b"ticket"
    digest = hashlib.sha256(archive.read_bytes()).hexdigest()
    assert archive.with_suffix(".zip.sha256").read_bytes() == f"{digest}  {archive.name}\n".encode()
    assert Path(os.environ["GITHUB_OUTPUT"]).read_text() == f"sha256={digest}\n"
    builder.check_build.assert_awaited_once_with(tmp_path / "verified", "1.2.3b2")
