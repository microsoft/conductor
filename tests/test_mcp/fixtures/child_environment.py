"""Assertions for environment snapshots taken inside native child processes."""

from collections.abc import Mapping
from typing import Final

_DARWIN_STARTUP_ENCODING: Final = "__CF_USER_TEXT_ENCODING"


def assert_child_environment(
    observed: Mapping[str, str], expected: Mapping[str, str], *, platform: str
) -> None:
    """Require exact child delivery apart from Darwin's implicit startup encoding."""
    actual = dict(observed)
    wanted = dict(expected)
    if platform == "darwin" and _DARWIN_STARTUP_ENCODING not in wanted:
        actual.pop(_DARWIN_STARTUP_ENCODING, None)
    if platform == "win32":
        actual = {key.casefold(): value for key, value in actual.items()}
        wanted = {key.casefold(): value for key, value in wanted.items()}
    changed = sorted(key for key in actual.keys() & wanted.keys() if actual[key] != wanted[key])
    assert actual == wanted, (
        f"Child environment mismatch: extra={sorted(actual.keys() - wanted.keys())}, "
        f"missing={sorted(wanted.keys() - actual.keys())}, changed={changed}"
    )
