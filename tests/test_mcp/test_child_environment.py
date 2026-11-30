"""Controls for the native Docker witness environment comparison."""

import pytest

from tests.test_mcp.fixtures.child_environment import assert_child_environment


@pytest.mark.parametrize(
    ("platform", "expected", "observed", "matches"),
    [
        pytest.param("darwin", {}, {"__CF_USER_TEXT_ENCODING": "0x1F5:0:0"}, True, id="startup"),
        pytest.param("darwin", {"PATH": "/bin"}, {"PATH": "/bin"}, True, id="no-startup-key"),
        pytest.param("darwin", {}, {"UNRELATED": "extra"}, False, id="arbitrary-variable"),
        pytest.param(
            "darwin",
            {"DOCKER_HOST": "ssh://operator.invalid"},
            {"DOCKER_HOST": "ssh://unexpected.invalid"},
            False,
            id="docker-setting",
        ),
        pytest.param(
            "darwin",
            {},
            {"PAYLOAD_TOKEN": "synthetic-secret", "__CF_USER_TEXT_ENCODING": "0x1F5:0:0"},
            False,
            id="secret-leak-alongside-startup-key",
        ),
        pytest.param(
            "darwin",
            {"__CF_USER_TEXT_ENCODING": "explicit"},
            {"__CF_USER_TEXT_ENCODING": "0x1F5:0:0"},
            False,
            id="explicit-encoding-changed",
        ),
        pytest.param(
            "darwin",
            {"__CF_USER_TEXT_ENCODING": "explicit"},
            {},
            False,
            id="explicit-encoding-lost",
        ),
        pytest.param(
            "linux", {}, {"__CF_USER_TEXT_ENCODING": "0x1F5:0:0"}, False, id="linux-extra"
        ),
        pytest.param(
            "win32", {}, {"__CF_USER_TEXT_ENCODING": "0x1F5:0:0"}, False, id="windows-extra"
        ),
        pytest.param("win32", {"Path": "a"}, {"PATH": "a"}, True, id="windows-name-case"),
        pytest.param("win32", {"Path": "a"}, {"PATH": "A"}, False, id="windows-value-case"),
        pytest.param("darwin", {"Path": "a"}, {"PATH": "a"}, False, id="darwin-name-case"),
    ],
)
def test_child_environment_allows_only_platform_startup_drift(
    platform: str, expected: dict[str, str], observed: dict[str, str], matches: bool
) -> None:
    # Requirement: tolerate only implicit Darwin encoding and Windows name spelling, not drift.
    if matches:
        assert_child_environment(observed, expected, platform=platform)
    else:
        with pytest.raises(AssertionError, match="Child environment mismatch"):
            assert_child_environment(observed, expected, platform=platform)
