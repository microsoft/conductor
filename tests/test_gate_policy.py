"""The shared gate-policy leaf (:mod:`conductor.gate_policy`)."""

from __future__ import annotations

import ast
import subprocess
import sys
from pathlib import Path

import pytest

from conductor import gate_policy
from conductor.gate_policy import GATE_POLICIES, normalize_gate_policy, parse_gate_policy


def test_policies() -> None:
    assert GATE_POLICIES == ("fail", "skip", "wait")


@pytest.mark.parametrize("value", ["fail", "skip", "wait"])
def test_parse_accepts_each_policy(value: str) -> None:
    assert parse_gate_policy(value) == value


@pytest.mark.parametrize("value", ["", "FAIL", "ask", None, 1, True])
def test_parse_rejects_anything_else(value: object) -> None:
    with pytest.raises(ValueError, match="gate policy"):
        parse_gate_policy(value)


@pytest.mark.parametrize(
    ("gates", "skip_gates", "expected"),
    [
        (None, False, "wait"),
        (None, True, "skip"),
        ("fail", False, "fail"),
        ("wait", False, "wait"),
        ("skip", False, "skip"),
        ("skip", True, "skip"),
    ],
)
def test_normalize(gates: str | None, skip_gates: bool, expected: str) -> None:
    assert normalize_gate_policy(gates, skip_gates=skip_gates) == expected


def test_normalize_uses_the_given_default() -> None:
    assert normalize_gate_policy(None, default="fail") == "fail"


@pytest.mark.parametrize("gates", ["fail", "wait"])
def test_skip_gates_conflicts_with_another_policy(gates: str) -> None:
    with pytest.raises(ValueError, match="conflicts"):
        normalize_gate_policy(gates, skip_gates=True)


def test_is_a_leaf_module() -> None:
    tree = ast.parse(Path(gate_policy.__file__).read_text(encoding="utf-8"))
    imported = {
        alias.name
        for node in ast.walk(tree)
        if isinstance(node, ast.Import)
        for alias in node.names
    } | {node.module or "" for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)}
    assert not any(name == "conductor" or name.startswith("conductor.") for name in imported)


def test_service_configuration_does_not_load_the_gates_package() -> None:
    script = (
        "import sys\n"
        "import conductor.service.config\n"
        "bad = [m for m in sys.modules if m.startswith(('conductor.gates', 'conductor.engine',"
        " 'croniter', 'tzlocal'))]\n"
        "assert not bad, bad\n"
        "print('OK')\n"
    )
    result = subprocess.run(  # noqa: S603 - test-owned interpreter
        [sys.executable, "-c", script], capture_output=True, text=True, timeout=60
    )
    assert result.returncode == 0, result.stdout + result.stderr
