"""Parsing, normalization and hashing of ``service.yaml``."""

from __future__ import annotations

import os
import re
import threading
from pathlib import Path

import pytest

from conductor.service.config import (
    DEFAULT_BACKOFF_INITIAL,
    DEFAULT_CHECK_INTERVAL,
    DEFAULT_CONFIG_TEMPLATE,
    ServiceConfigError,
    config_warnings,
    load_config,
    parse_config,
)

from .conftest import FakeAdapter, FakeClock, load


def _one(tmp_path: Path, body: str, defaults: str = ""):
    text = defaults + "monitors:\n  mon:\n" + body
    return load(tmp_path, text).monitors["mon"]


class TestDefaults:
    def test_template_is_valid_and_empty(self, tmp_path: Path) -> None:
        config = load(tmp_path, DEFAULT_CONFIG_TEMPLATE)
        assert config.monitors == {}

    def test_monitor_defaults(self, tmp_path: Path) -> None:
        mon = _one(tmp_path, "    workflow: ./wf.yaml\n")
        assert mon.enabled is True
        assert mon.spec.skip_gates is False
        assert mon.check_interval == DEFAULT_CHECK_INTERVAL
        assert mon.restart.policy == "always"
        assert mon.restart.backoff_initial == DEFAULT_BACKOFF_INITIAL

    def test_partial_restart_inherits_from_defaults(self, tmp_path: Path) -> None:
        mon = _one(
            tmp_path,
            "    workflow: ./wf.yaml\n    restart:\n      policy: on-failure\n",
            defaults=(
                "defaults:\n  check_interval: 5m\n  restart:\n"
                "    backoff_initial: 2s\n    backoff_max: 1h\n"
            ),
        )
        assert mon.restart.policy == "on-failure"
        assert mon.restart.backoff_initial == 2.0
        assert mon.restart.backoff_max == 3600.0
        assert mon.check_interval == 300.0

    def test_backoff_is_capped_exponential(self, tmp_path: Path) -> None:
        mon = _one(
            tmp_path,
            "    workflow: ./wf.yaml\n    restart: {backoff_initial: 1s, backoff_max: 5s}\n",
        )
        assert [mon.restart.backoff(n) for n in range(5)] == [0.0, 1.0, 2.0, 4.0, 5.0]


class TestRejections:
    @pytest.mark.parametrize(
        ("text", "fragment"),
        [
            ("monitors:\n  a:\n    workflow: x.yaml\n  a:\n    workflow: y.yaml\n", "duplicate"),
            ("monitors:\n  a:\n    workflow: x.yaml\n    bogus: 1\n", "unknown field"),
            ("monitors: {}\nextra: 1\n", "unknown field"),
            ("monitors:\n  a:\n    workflow: x.yaml\n    check_interval: 0\n", "positive"),
            ("monitors:\n  a:\n    workflow: x.yaml\n    check_interval: -5\n", "check_interval"),
            ("monitors:\n  a:\n    workflow: x.yaml\n    check_interval: .inf\n", "finite"),
            ("monitors:\n  a:\n    workflow: x.yaml\n    check_interval: 200ms\n", "at least"),
            ("monitors:\n  a:\n    workflow: x.yaml\n    check_interval: true\n", "boolean"),
            (
                "monitors:\n  a:\n    workflow: x.yaml\n    restart: {backoff_initial: 1m, "
                "backoff_max: 10s}\n",
                "must not exceed",
            ),
            (
                "monitors:\n  a:\n    workflow: x.yaml\n    restart: {policy: never, "
                "backoff_initial: 1m}\n",
                "never",
            ),
            ("monitors:\n  a:\n    workflow: x.yaml\n    restart: {policy: sometimes}\n", "policy"),
            ("monitors:\n  a:\n    workflow: x.yaml\n    enabled: 'yes'\n", "enabled"),
            ("monitors:\n  a:\n    workflow: x.yaml\n    metadata: {k: 1}\n", "metadata"),
            ("monitors:\n  a:\n    workflow: x.yaml\n    env: {K: 1}\n", "env"),
            ("monitors:\n  a:\n    workflow: x.yaml\n    inputs: {d: 2024-01-01}\n", "inputs"),
            ("monitors:\n  a:\n    workflow: x.yaml\n    inputs: {n: .nan}\n", "non-finite"),
            (
                "monitors:\n  a:\n    workflow: x.yaml\n    metadata: {conductor_service: x}\n",
                "reserved",
            ),
            (
                "monitors:\n  a:\n    workflow: x.yaml\n"
                "    metadata: {conductor_service_spec: x}\n",
                "reserved",
            ),
            ("monitors:\n  a:\n    workflow: x.yaml\n    env: {conductor_home: /x}\n", "owned"),
            ("monitors:\n  a:\n    workflow: x.yaml\n    env: {CONDUCTOR_RUN_ID: x}\n", "owned"),
            ("monitors:\n  a:\n    workflow: x.yaml\n    env: {'A=B': x}\n", "invalid"),
            ("monitors:\n  a:\n    workflow: x.yaml\n    env: {Path: a, PATH: b}\n", "case"),
            ("monitors:\n  'bad name':\n    workflow: x.yaml\n", "monitor name"),
            ("monitors:\n  a:\n    workflow: '  '\n", "empty"),
            ("monitors:\n  a: {}\n", "workflow"),
            ("version: 2\nmonitors: {}\n", "version"),
            ("- a\n- b\n", "mapping"),
            ("", "empty"),
            ("monitors: [\n", "Invalid"),
        ],
    )
    def test_invalid_configuration(self, tmp_path: Path, text: str, fragment: str) -> None:
        with pytest.raises(ServiceConfigError) as excinfo:
            parse_config(text, tmp_path / "service.yaml")
        assert fragment.lower() in str(excinfo.value).lower()

    def test_missing_file_is_an_error_not_an_empty_list(self, tmp_path: Path) -> None:
        with pytest.raises(ServiceConfigError, match="does not exist"):
            load_config(tmp_path / "service.yaml")

    @pytest.mark.parametrize(
        "invalid",
        [
            pytest.param("inputs: {date: 2024-99-99}", id="invalid-date"),
            pytest.param("inputs: {n: !!int not-an-integer}", id="invalid-explicit-int"),
            pytest.param("check_interval: " + "9" * 400, id="overflowing-duration"),
        ],
    )
    def test_invalid_scalar_reload_keeps_last_valid_configuration(
        self, tmp_path: Path, clock: FakeClock, invalid: str
    ) -> None:
        from conductor.service.daemon import _Daemon

        valid = "monitors:\n  mon:\n    workflow: ./wf.yaml\n"
        path = tmp_path / "service.yaml"
        path.write_text(valid, encoding="utf-8")
        adapter = FakeAdapter(clock=clock)
        daemon = _Daemon(tmp_path, adapter=adapter, clock=clock, stop_event=threading.Event())
        assert daemon.load_initial()
        before = daemon.config
        daemon.iterate()
        path.write_text(valid + f"    {invalid}\n", encoding="utf-8")

        with pytest.raises(ServiceConfigError, match=re.escape(str(path))):
            load_config(path)
        daemon.reload()

        assert daemon.config is before
        assert str(path) in (daemon.config_error or "")
        daemon.iterate()
        assert len(adapter.launches) == 1
        assert adapter.stops == []

        path.write_text(valid, encoding="utf-8")
        daemon.reload()
        assert daemon.config_error is None


class TestTypedValues:
    def test_inputs_keep_json_types_and_strings_stay_strings(self, tmp_path: Path) -> None:
        mon = _one(
            tmp_path,
            "    workflow: ./wf.yaml\n    inputs:\n      flag: 'true'\n      n: 42\n"
            "      items: [1, 'two']\n      nested: {a: null}\n",
        )
        assert mon.spec.inputs == {
            "flag": "true",
            "n": 42,
            "items": [1, "two"],
            "nested": {"a": None},
        }

    def test_metadata_and_env_are_strings(self, tmp_path: Path) -> None:
        mon = _one(
            tmp_path,
            "    workflow: ./wf.yaml\n    metadata: {team: core}\n    env: {TOKEN_NAME: abc}\n",
        )
        assert mon.spec.metadata == {"team": "core"}
        assert mon.spec.env == {"TOKEN_NAME": "abc"}


class TestPaths:
    def test_cwd_defaults_to_config_directory(self, tmp_path: Path) -> None:
        mon = _one(tmp_path, "    workflow: ./wf.yaml\n")
        assert mon.spec.cwd == str(tmp_path)
        assert mon.spec.workflow == str(tmp_path / "wf.yaml")
        assert mon.spec.workflow_kind == "file"

    def test_relative_cwd_is_anchored_at_the_config_directory(self, tmp_path: Path) -> None:
        mon = _one(tmp_path, "    workflow: flows/wf.yaml\n    cwd: repo\n")
        assert mon.spec.cwd == str(tmp_path / "repo")
        assert mon.spec.workflow == str(tmp_path / "repo" / "flows" / "wf.yaml")

    def test_home_is_expanded(self, tmp_path: Path, _isolate_user_home: Path) -> None:
        mon = _one(tmp_path, "    workflow: ~/wf.yaml\n    cwd: ~/repo\n")
        assert mon.spec.cwd == str(_isolate_user_home / "repo")
        assert mon.spec.workflow == str(_isolate_user_home / "wf.yaml")

    def test_symlink_alias_is_preserved(self, tmp_path: Path) -> None:
        real = tmp_path / "real"
        real.mkdir()
        alias = tmp_path / "alias"
        try:
            alias.symlink_to(real, target_is_directory=True)
        except OSError:
            pytest.skip("symlinks unavailable")
        mon = _one(tmp_path, "    workflow: wf.yaml\n    cwd: alias\n")
        assert mon.spec.cwd == str(alias)

    def test_registry_and_oci_references_are_kept_verbatim(self, tmp_path: Path) -> None:
        config = load(
            tmp_path,
            "monitors:\n  a:\n    workflow: qa-bot@team#v1\n"
            "  b:\n    workflow: qa@acme/flows\n  c:\n    workflow: oci://r.io/x:1\n"
            "  d:\n    workflow: plain-name\n",
        )
        kinds = {
            name: (m.spec.workflow_kind, m.spec.workflow) for name, m in config.monitors.items()
        }
        assert kinds == {
            "a": ("registry", "qa-bot@team#v1"),
            "b": ("registry", "qa@acme/flows"),
            "c": ("oci", "oci://r.io/x:1"),
            "d": ("registry", "plain-name"),
        }

    def test_bare_name_naming_a_file_in_cwd_is_local(self, tmp_path: Path) -> None:
        (tmp_path / "flow").write_text("workflow: {}\n", encoding="utf-8")
        mon = _one(tmp_path, "    workflow: flow\n")
        assert (mon.spec.workflow_kind, mon.spec.workflow) == ("file", str(tmp_path / "flow"))

    @pytest.mark.parametrize(
        "failure", [PermissionError("access denied"), OSError("filesystem unavailable")]
    )
    def test_bare_name_inspection_failure_does_not_fall_back_to_registry(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: OSError
    ) -> None:
        def fail_probe(path: Path) -> bool:
            assert path == tmp_path / "flow"
            raise failure

        monkeypatch.setattr("conductor.filesystem.is_file_strict", fail_probe)
        with pytest.raises(ServiceConfigError) as excinfo:
            _one(tmp_path, "    workflow: flow\n")
        message = str(excinfo.value)
        assert str(tmp_path / "service.yaml") in message
        assert "monitors.mon" in message
        assert str(tmp_path / "flow") in message
        assert str(failure) in message
        assert "Restore filesystem access" in message
        assert "intended source explicitly" in message

    def test_environment_path_is_resolved_against_cwd_and_names_are_kept(
        self, tmp_path: Path
    ) -> None:
        config = load(
            tmp_path,
            "monitors:\n  a:\n    workflow: w.yaml\n    cwd: r\n    environment: ./env.yaml\n"
            "  b:\n    workflow: w.yaml\n    environment: staging\n",
        )
        assert config.monitors["a"].spec.environment == str(tmp_path / "r" / "env.yaml")
        assert config.monitors["b"].spec.environment == "staging"

    def test_warnings_for_missing_paths(self, tmp_path: Path) -> None:
        config = load(tmp_path, "monitors:\n  a:\n    workflow: w.yaml\n    cwd: nowhere\n")
        warnings = config_warnings(config)
        assert any("working directory" in w for w in warnings)
        assert any("does not exist" in w for w in warnings)


class TestSpecHash:
    BASE = "monitors:\n  mon:\n    workflow: ./wf.yaml\n    inputs: {a: 1, b: x}\n"

    def _hash(self, tmp_path: Path, text: str) -> str:
        return load(tmp_path, text).monitors["mon"].spec.spec_hash

    def test_hash_is_deterministic_and_order_independent(self, tmp_path: Path) -> None:
        reordered = "monitors:\n  mon:\n    inputs: {b: x, a: 1}\n    workflow: ./wf.yaml\n"
        assert self._hash(tmp_path, self.BASE) == self._hash(tmp_path, reordered)
        assert len(self._hash(tmp_path, self.BASE)) == 16

    @pytest.mark.parametrize(
        "extra",
        [
            "    enabled: false\n",
            "    check_interval: 5m\n",
            "    restart: {policy: on-failure, backoff_initial: 1s}\n",
        ],
    )
    def test_operational_settings_do_not_change_the_hash(self, tmp_path: Path, extra: str) -> None:
        assert self._hash(tmp_path, self.BASE) == self._hash(tmp_path, self.BASE + extra)

    @pytest.mark.parametrize(
        "extra",
        [
            "    skip_gates: true\n",
            "    provider: copilot\n",
            "    env: {X: y}\n",
            "    metadata: {k: v}\n",
            "    cwd: elsewhere\n",
            "    environment: staging\n",
        ],
    )
    def test_launch_settings_change_the_hash(self, tmp_path: Path, extra: str) -> None:
        assert self._hash(tmp_path, self.BASE) != self._hash(tmp_path, self.BASE + extra)

    def test_typed_input_change_changes_the_hash(self, tmp_path: Path) -> None:
        assert self._hash(tmp_path, self.BASE) != self._hash(
            tmp_path, self.BASE.replace("a: 1", "a: '1'")
        )

    def test_digest_tracks_raw_text(self, tmp_path: Path) -> None:
        a = load(tmp_path, self.BASE)
        b = load(tmp_path, self.BASE + "# comment\n")
        assert a.digest != b.digest
        assert os.path.isabs(str(a.path))
