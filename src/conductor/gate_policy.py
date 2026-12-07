"""How a run treats a human decision point (gates, questions, dialogs, iteration limits).

Three policies:

- ``wait``: present the prompt and wait for a human (the default for ordinary runs).
- ``skip``: resolve without a human, exactly as ``--skip-gates`` always has (a gate takes its
  first option, questions are honestly skipped, dialogs are declined, an iteration limit stops).
- ``fail``: fail the run at the first decision point, with the rendered prompt in the error.
  The default for scheduled service passes, which must never wait unattended.

A leaf: it imports nothing from ``conductor``, so the service configuration can validate a
policy without importing the gates or engine packages.
"""

from __future__ import annotations

from typing import Literal, cast, get_args

GatePolicy = Literal["fail", "skip", "wait"]

GATE_POLICIES: tuple[GatePolicy, ...] = cast("tuple[GatePolicy, ...]", get_args(GatePolicy))

DEFAULT_GATE_POLICY: GatePolicy = "wait"


def parse_gate_policy(value: object) -> GatePolicy:
    """Return ``value`` as a :data:`GatePolicy`.

    Raises:
        ValueError: If ``value`` is not one of ``fail``, ``skip`` or ``wait``.
    """
    if isinstance(value, str) and value in GATE_POLICIES:
        return cast("GatePolicy", value)
    raise ValueError(f"gate policy must be one of {', '.join(GATE_POLICIES)}; got {value!r}")


def normalize_gate_policy(
    gates: object | None,
    *,
    skip_gates: bool = False,
    default: GatePolicy = DEFAULT_GATE_POLICY,
) -> GatePolicy:
    """Combine an explicit policy with the legacy ``skip_gates`` switch.

    Args:
        gates: The explicit policy, or ``None`` when none was given.
        skip_gates: The legacy switch; on its own it means ``skip``.
        default: The policy when neither is given.

    Returns:
        The effective policy.

    Raises:
        ValueError: For an unknown policy, or ``skip_gates`` combined with a policy other than
            ``skip`` (the combination is ambiguous).
    """
    if gates is None:
        return "skip" if skip_gates else default
    policy = parse_gate_policy(gates)
    if skip_gates and policy != "skip":
        raise ValueError(
            f"skip-gates conflicts with gate policy {policy!r}; use only the gate policy"
        )
    return policy
