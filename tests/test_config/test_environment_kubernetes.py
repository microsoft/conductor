"""Requirements for Kubernetes execution environment documents."""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

import conductor.config.environment as environment
from conductor.config.environment import EnvironmentDocument, _document_digest
from conductor.exceptions import ConfigurationError


def _raw_document() -> dict[str, Any]:
    return {
        "default": "build",
        "kubernetes": {
            "context": "development",
            "namespace": "conductor",
            "runner_image": "registry.example.org/conductor-runner:compatible",
            "workspace": {"size": "10Gi", "storage_class": "standard"},
            "run_as_user": 1000,
            "run_as_group": 1000,
        },
        "profiles": {
            "build": {
                "backend": "kubernetes",
                "kubernetes": {
                    "image": "mcr.microsoft.com/dotnet/sdk:10.0",
                    "resources": {
                        "requests": {"cpu": "1", "memory": "2Gi"},
                        "limits": {"cpu": "4", "memory": "8Gi"},
                    },
                },
            },
            "check": {
                "backend": "kubernetes",
                "kubernetes": {"image": "python:3.13-alpine", "env": {"FORMAT": "json"}},
            },
            "host": {"backend": "local"},
        },
    }


def _document(raw: dict[str, Any]) -> EnvironmentDocument:
    return EnvironmentDocument.model_validate(raw)


def test_two_profiles_parse_with_default_read_write_once() -> None:
    # Requirement: two distinct images and the default storage mode survive real parsing.
    document = _document(_raw_document())

    assert document.default == "build"
    assert document.kubernetes is not None
    assert document.kubernetes.workspace.access_mode == "ReadWriteOnce"
    assert document.profiles["build"].kubernetes is not None
    assert document.profiles["check"].kubernetes is not None
    assert document.profiles["build"].kubernetes.image == "mcr.microsoft.com/dotnet/sdk:10.0"
    assert document.profiles["check"].kubernetes.image == "python:3.13-alpine"
    assert document.profiles["host"].kubernetes is None


def test_explicit_read_write_many_omits_absent_storage_class_and_empty_resources() -> None:
    # Requirement: explicit RWX and absent optional fields have an exact additive dump shape.
    raw = _raw_document()
    raw["kubernetes"]["workspace"] = {"size": "512Mi", "access_mode": "ReadWriteMany"}

    document = _document(raw)
    dumped = document.model_dump(mode="json")
    json_dumped = json.loads(document.model_dump_json())

    assert dumped["kubernetes"]["workspace"] == {
        "size": "512Mi",
        "access_mode": "ReadWriteMany",
    }
    assert "resources" not in dumped["profiles"]["check"]["kubernetes"]
    assert "storage_class" not in json_dumped["kubernetes"]["workspace"]
    assert "resources" not in json_dumped["profiles"]["check"]["kubernetes"]


def test_legacy_local_dump_omits_kubernetes_at_both_levels() -> None:
    # Requirement: an unrelated local document remains byte-compatible in Python and JSON dumps.
    document = EnvironmentDocument.model_validate(
        {"default": "host", "profiles": {"host": {"backend": "local"}}}
    )

    dumped = document.model_dump(mode="json")
    json_dumped = json.loads(document.model_dump_json())
    assert "kubernetes" not in dumped
    assert "kubernetes" not in dumped["profiles"]["host"]
    assert "kubernetes" not in json_dumped
    assert "kubernetes" not in json_dumped["profiles"]["host"]


@pytest.mark.parametrize(("path", "replacement"), [("context", "production"), ("size", "11Gi")])
def test_target_changes_document_digest(path: str, replacement: str) -> None:
    # Requirement: connection context and workspace size participate in semantic identity.
    original = _raw_document()
    changed = copy.deepcopy(original)
    if path == "size":
        changed["kubernetes"]["workspace"]["size"] = replacement
    else:
        changed["kubernetes"][path] = replacement

    assert _document_digest(_document(original)) != _document_digest(_document(changed))


def test_profile_image_changes_document_digest() -> None:
    # Requirement: a step image change is pinned by the environment digest.
    original = _raw_document()
    changed = copy.deepcopy(original)
    changed["profiles"]["check"]["kubernetes"]["image"] = "python:3.12-alpine"

    assert _document_digest(_document(original)) != _document_digest(_document(changed))


@pytest.mark.parametrize("with_kubernetes_profile", [False, True])
def test_root_target_is_required_exactly_when_a_kubernetes_profile_exists(
    with_kubernetes_profile: bool,
) -> None:
    # Requirement: root and per-profile blocks are accepted only in their matching combination.
    raw = _raw_document()
    if with_kubernetes_profile:
        del raw["kubernetes"]
    else:
        raw["default"] = "host"
        del raw["profiles"]["build"]
        del raw["profiles"]["check"]

    with pytest.raises(ValidationError):
        _document(raw)


@pytest.mark.parametrize(
    "profile",
    [
        {"backend": "kubernetes"},
        {"backend": "kubernetes", "kubernetes": {"image": ""}},
        {"backend": "kubernetes", "kubernetes": {"image": "bad image"}},
        {"backend": "local", "kubernetes": {"image": "python:3.13-alpine"}},
        {
            "backend": "kubernetes",
            "kubernetes": {"image": "python:3.13-alpine"},
            "docker": {"image": "python:3.13-alpine"},
        },
        {
            "backend": "docker",
            "docker": {"image": "python:3.13-alpine"},
            "kubernetes": {"image": "python:3.13-alpine"},
        },
        {
            "backend": "kubernetes",
            "inherit_control_environment": True,
            "kubernetes": {"image": "python:3.13-alpine"},
        },
    ],
)
def test_incompatible_profile_blocks_are_rejected(profile: dict[str, Any]) -> None:
    # Requirement: backend-specific blocks and host inheritance cannot be mixed into Kubernetes.
    raw = _raw_document()
    raw["profiles"]["build"] = profile

    with pytest.raises(ValidationError):
        _document(raw)


@pytest.mark.parametrize(
    ("path", "value"),
    [
        ("context", ""),
        ("context", "bad context"),
        ("namespace", "Conductor"),
        ("namespace", "bad_namespace"),
        ("namespace", "-conductor"),
        ("namespace", "a" * 64),
        ("runner_image", ""),
        ("runner_image", "bad image"),
        ("workspace.size", "0Gi"),
        ("workspace.size", "1G"),
        ("workspace.size", "1.5Gi"),
        ("workspace.size", "1Ki"),
        ("workspace.size", 10),
        ("workspace.storage_class", ""),
        ("workspace.storage_class", "Standard"),
        ("workspace.storage_class", "bad_class"),
        ("workspace.storage_class", "fast..ssd"),
        ("workspace.storage_class", "a" * 64 + ".ssd"),
        ("workspace.storage_class", ".".join(["a" * 63] * 4)),
        ("workspace.access_mode", "ReadOnlyMany"),
    ],
    ids=lambda value: repr(value) if isinstance(value, int) else "",
)
def test_invalid_target_values_are_rejected(path: str, value: Any) -> None:
    # Requirement: connection names, images and workspace declarations reject malformed values.
    raw = _raw_document()
    target = raw["kubernetes"]
    if path.startswith("workspace."):
        target["workspace"][path.removeprefix("workspace.")] = value
    else:
        target[path] = value

    with pytest.raises(ValidationError):
        _document(raw)


def test_uid_gid_bounds_and_strict_integers() -> None:
    # Requirement: UID/GID accept only strict integers from 1 through signed 32-bit maximum.
    raw = _raw_document()
    raw["kubernetes"]["run_as_user"] = 1
    raw["kubernetes"]["run_as_group"] = 2147483647
    document = _document(raw)
    assert document.kubernetes is not None
    assert document.kubernetes.run_as_user == 1
    assert document.kubernetes.run_as_group == 2147483647

    for field in ("run_as_user", "run_as_group"):
        for value in (0, -1, 2147483648, "1000", 1.0, True):
            raw = _raw_document()
            raw["kubernetes"][field] = value
            with pytest.raises(ValidationError):
                _document(raw)


@pytest.mark.parametrize("missing", ["run_as_user", "run_as_group"])
def test_uid_gid_must_be_supplied_as_a_pair(missing: str) -> None:
    # Requirement: a partial security identity is invalid instead of guessing the other half.
    raw = _raw_document()
    del raw["kubernetes"][missing]

    with pytest.raises(ValidationError):
        _document(raw)


@pytest.mark.parametrize(
    ("requested", "ceiling"),
    [
        ({"cpu": "1", "memory": "1Gi"}, {"cpu": "1000m", "memory": "1024Mi"}),
        ({"cpu": "0.001", "memory": "1Mi"}, {"cpu": "1m", "memory": "1Ti"}),
    ],
)
def test_resource_comparison_uses_exact_common_units(
    requested: dict[str, str], ceiling: dict[str, str]
) -> None:
    # Requirement: equivalent or smaller requests compare exactly across supported units.
    raw = _raw_document()
    raw["profiles"]["build"]["kubernetes"]["resources"] = {
        "requests": requested,
        "limits": ceiling,
    }

    document = _document(raw)
    assert document.profiles["build"].kubernetes is not None
    assert document.profiles["build"].kubernetes.resources is not None


@pytest.mark.parametrize(
    ("resource", "value"),
    [
        ("cpu", "0"),
        ("cpu", "0.000"),
        ("cpu", "0.0001"),
        ("cpu", "1.2345"),
        ("cpu", "1.5m"),
        ("cpu", "0m"),
        ("cpu", "-1"),
        ("cpu", "1e3"),
        ("cpu", 1),
        ("memory", "0Mi"),
        ("memory", "1G"),
        ("memory", "1.5Gi"),
        ("memory", "1Ki"),
        ("memory", "-1Gi"),
        ("memory", 2),
    ],
)
def test_invalid_resource_quantities_are_rejected(resource: str, value: Any) -> None:
    # Requirement: CPU and memory accept only the portable positive quantity subset.
    raw = _raw_document()
    raw["profiles"]["build"]["kubernetes"]["resources"]["requests"][resource] = value

    with pytest.raises(ValidationError):
        _document(raw)


@pytest.mark.parametrize(
    ("requested", "ceiling"),
    [("2", "1"), ("1001m", "1"), ("9007199254740993m", "9007199254740992m")],
)
def test_cpu_request_cannot_exceed_limit(requested: str, ceiling: str) -> None:
    # Requirement: an excessive CPU request is rejected without floating-point comparison.
    raw = _raw_document()
    raw["profiles"]["build"]["kubernetes"]["resources"]["requests"]["cpu"] = requested
    raw["profiles"]["build"]["kubernetes"]["resources"]["limits"]["cpu"] = ceiling

    with pytest.raises(ValidationError):
        _document(raw)


def test_memory_request_cannot_exceed_limit() -> None:
    # Requirement: an excessive memory request is rejected in exact Mi units.
    raw = _raw_document()
    raw["profiles"]["build"]["kubernetes"]["resources"]["requests"]["memory"] = "1025Mi"
    raw["profiles"]["build"]["kubernetes"]["resources"]["limits"]["memory"] = "1Gi"

    with pytest.raises(ValidationError):
        _document(raw)


def test_unknown_resource_and_nested_keys_are_forbidden() -> None:
    # Requirement: unknown fields cannot silently pass through to a future Pod payload.
    raw = _raw_document()
    raw["profiles"]["build"]["kubernetes"]["resources"]["requests"]["storage"] = "1Gi"
    with pytest.raises(ValidationError):
        _document(raw)

    raw = _raw_document()
    raw["profiles"]["build"]["kubernetes"]["unknown"] = True
    with pytest.raises(ValidationError):
        _document(raw)


def test_env_literals_are_not_rendered_or_expanded() -> None:
    # Requirement: profile environment values remain exact unrendered string literals.
    literals = {
        "FORMAT": "json",
        "http_proxy": "http://proxy",
        "Mixed_key": "ok",
        "EMPTY": "",
        "TEMPLATE": "{{ workflow.input.value }}",
        "DOLLAR": "${NOT_EXPANDED}",
        "COMMAND": "$(printf not-executed)",
    }
    raw = _raw_document()
    raw["profiles"]["check"]["kubernetes"]["env"] = literals

    document = _document(raw)
    assert document.profiles["check"].kubernetes is not None
    assert document.profiles["check"].kubernetes.env == literals


def test_sparse_resources_round_trip_without_invented_limits() -> None:
    # Requirement: optional fields stay absent even inside a serialized document.
    raw = _raw_document()
    raw["kubernetes"]["context"] = "team:dev/cluster"
    raw["kubernetes"]["workspace"]["storage_class"] = "fast.ssd"
    options = raw["profiles"]["build"]["kubernetes"]
    options["resources"] = {"requests": {"cpu": "500m"}}
    document = _document(raw)
    assert json.loads(document.model_dump_json())["profiles"]["build"]["kubernetes"] == options
    assert EnvironmentDocument.model_validate_json(document.model_dump_json()) == document


def test_target_rejects_inline_credentials_without_echo() -> None:
    # Requirement: a token is not a connection setting, even in direct model validation.
    target = _raw_document()["kubernetes"]
    target["token"] = "private-canary"
    with pytest.raises(ValidationError, match="token") as error:
        environment.KubernetesTarget.model_validate(target)
    assert "private-canary" not in str(error.value)


@pytest.mark.parametrize(
    "env",
    [
        {"": "value"},
        {"1NAME": "value"},
        {"BAD-NAME": "value"},
        {"NAME": 1},
        {"NAME": "line\nfeed"},
        {"NAME": "nul\0value"},
    ],
)
def test_invalid_env_names_and_values_are_rejected(env: dict[str, Any]) -> None:
    # Requirement: environment names and literal values obey the portable process boundary.
    raw = _raw_document()
    raw["profiles"]["check"]["kubernetes"]["env"] = env

    with pytest.raises(ValidationError):
        _document(raw)


def test_secret_values_cannot_be_embedded_in_a_binding(tmp_path: Path) -> None:
    # Requirement: a literal credential is rejected without echoing its value in diagnostics.
    raw = _raw_document()
    raw["secrets"] = {"token": {"source": {"env": "SOURCE_TOKEN", "value": "qa-secret-sentinel"}}}
    path = tmp_path / "secret.yaml"
    path.write_text(json.dumps(raw), encoding="utf-8")

    with pytest.raises(ConfigurationError) as failure:
        from conductor.config.environment import load_environment_document

        load_environment_document(path)
    assert "qa-secret-sentinel" not in str(failure.value)
