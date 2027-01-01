"""Tests for ``conductor gate respond`` CLI command (and its hidden
``gate-respond`` deprecated alias).

Covers:
- Happy path with mock HTTP server
- Unreachable port returns clear error
- Token passed via Authorization header from --token flag
- Token read from CONDUCTOR_GATE_TOKEN env var
- Auto-discovery of agent name via /api/gate-status
- No gate waiting error
- Gate not waiting / agent mismatch (409) error
"""

from __future__ import annotations

import json
import os
from unittest.mock import MagicMock, patch

import httpx
import pytest
from typer.testing import CliRunner

from conductor.cli.app import app

runner = CliRunner()


def _mock_response(status_code: int = 200, json_data: dict | None = None) -> MagicMock:
    """Create a mock httpx.Response."""
    resp = MagicMock(spec=httpx.Response)
    resp.status_code = status_code
    resp.text = json.dumps(json_data or {})
    resp.json.return_value = json_data or {}
    return resp


@pytest.fixture(autouse=True)
def _gate_status_elsewhere():
    """Answer ``/api/gate-status`` without touching the network.

    ``gate respond`` now reads the waiting prompt (to echo its token) even
    with ``--agent``. By default some unrelated gate is waiting, so no token
    is borrowed and each test's mocked POST decides the outcome. Tests that
    exercise discovery patch ``httpx.get`` themselves.
    """
    with patch(
        "httpx.get",
        return_value=_mock_response(
            200, {"waiting": True, "agent_name": "unrelated-gate", "prompt_id": "unrelated:1"}
        ),
    ):
        yield


class TestGateRespondHappyPath:
    """Happy path: gate respond with all required args."""

    @patch("httpx.post")
    def test_basic_resolve(self, mock_post: MagicMock) -> None:
        """gate respond --port 8080 --choice approve --agent review-gate succeeds."""
        mock_post.return_value = _mock_response(200, {"status": "accepted"})

        result = runner.invoke(
            app,
            ["gate", "respond", "--port", "8080", "--choice", "approve", "--agent", "review-gate"],
        )
        assert result.exit_code == 0
        assert "Gate resolved" in result.output

        # Verify the POST was called with correct body
        mock_post.assert_called_once()
        call_kwargs = mock_post.call_args
        body = call_kwargs.kwargs.get("json") or call_kwargs[1].get("json")
        assert body["agent_name"] == "review-gate"
        assert body["selected_value"] == "approve"

    @patch("httpx.post")
    def test_with_input_text(self, mock_post: MagicMock) -> None:
        """--input flag is forwarded as additional_input."""
        mock_post.return_value = _mock_response(200, {"status": "accepted"})

        result = runner.invoke(
            app,
            [
                "gate",
                "respond",
                "--port",
                "8080",
                "--choice",
                "approve",
                "--agent",
                "g1",
                "--input",
                "LGTM",
            ],
        )
        assert result.exit_code == 0

        body = mock_post.call_args.kwargs.get("json") or mock_post.call_args[1]["json"]
        assert body["additional_input"] == "LGTM"

    @patch("httpx.post")
    def test_markup_like_agent_and_choice_do_not_crash_success_message(
        self, mock_post: MagicMock
    ) -> None:
        """A workflow-controlled agent/choice value containing Rich markup
        syntax (e.g. ``[/cyan]``) must not raise ``MarkupError`` when
        printing the success message after an accepted (HTTP 200)
        response -- doing so would make the Fleet Manager TUI's
        ``_resolve_gate_sync`` misreport a successfully accepted response
        as failed (review round 2)."""
        mock_post.return_value = _mock_response(200, {"status": "accepted"})

        result = runner.invoke(
            app,
            [
                "gate",
                "respond",
                "--port",
                "8080",
                "--choice",
                "[/cyan]evil-choice",
                "--agent",
                "[/cyan]evil-agent",
            ],
        )
        assert result.exit_code == 0
        assert "Gate resolved" in result.output
        assert "[/cyan]evil-choice" in result.output
        assert "[/cyan]evil-agent" in result.output


class TestGateRespondUnreachablePort:
    """Unreachable port produces a clear error."""

    @patch("httpx.post")
    def test_connect_error(self, mock_post: MagicMock) -> None:
        mock_post.side_effect = httpx.ConnectError("connection refused")

        result = runner.invoke(
            app,
            ["gate", "respond", "--port", "9999", "--choice", "approve", "--agent", "g1"],
        )
        assert result.exit_code == 1
        assert "Cannot connect" in result.output


class TestGateRespondTokenHandling:
    """Token auth via --token flag and CONDUCTOR_GATE_TOKEN env var."""

    @patch("httpx.post")
    def test_token_from_flag(self, mock_post: MagicMock) -> None:
        mock_post.return_value = _mock_response(200, {"status": "accepted"})

        result = runner.invoke(
            app,
            [
                "gate",
                "respond",
                "--port",
                "8080",
                "--choice",
                "approve",
                "--agent",
                "g1",
                "--token",
                "my-secret",
            ],
        )
        assert result.exit_code == 0

        headers = mock_post.call_args.kwargs.get("headers") or mock_post.call_args[1]["headers"]
        assert headers["Authorization"] == "Bearer my-secret"
        # Token must NOT be sent in the JSON body.
        body = mock_post.call_args.kwargs.get("json") or mock_post.call_args[1]["json"]
        assert "token" not in body

    @patch("httpx.post")
    def test_token_from_env(self, mock_post: MagicMock) -> None:
        mock_post.return_value = _mock_response(200, {"status": "accepted"})

        with patch.dict(os.environ, {"CONDUCTOR_GATE_TOKEN": "env-token"}):
            result = runner.invoke(
                app,
                ["gate", "respond", "--port", "8080", "--choice", "approve", "--agent", "g1"],
            )
        assert result.exit_code == 0

        headers = mock_post.call_args.kwargs.get("headers") or mock_post.call_args[1]["headers"]
        assert headers["Authorization"] == "Bearer env-token"

    @patch("httpx.post")
    def test_flag_token_overrides_env(self, mock_post: MagicMock) -> None:
        mock_post.return_value = _mock_response(200, {"status": "accepted"})

        with patch.dict(os.environ, {"CONDUCTOR_GATE_TOKEN": "env-token"}):
            result = runner.invoke(
                app,
                [
                    "gate",
                    "respond",
                    "--port",
                    "8080",
                    "--choice",
                    "approve",
                    "--agent",
                    "g1",
                    "--token",
                    "flag-token",
                ],
            )
        assert result.exit_code == 0

        headers = mock_post.call_args.kwargs.get("headers") or mock_post.call_args[1]["headers"]
        assert headers["Authorization"] == "Bearer flag-token"

    @patch("httpx.post")
    def test_no_auth_header_when_no_token_anywhere(self, mock_post: MagicMock) -> None:
        """No flag, no env var, and no token file -> no Authorization header."""
        mock_post.return_value = _mock_response(200, {"status": "accepted"})

        env = {k: v for k, v in os.environ.items() if k != "CONDUCTOR_GATE_TOKEN"}
        with patch.dict(os.environ, env, clear=True):
            result = runner.invoke(
                app,
                ["gate", "respond", "--port", "8080", "--choice", "approve", "--agent", "g1"],
            )
        assert result.exit_code == 0

        headers = mock_post.call_args.kwargs.get("headers") or mock_post.call_args[1]["headers"]
        assert "Authorization" not in headers

    @patch("httpx.post")
    def test_token_file_used_when_no_flag_or_env(self, mock_post: MagicMock) -> None:
        """The token file for the target port is picked up as a last resort (issue #397)."""
        from conductor.web.auth import write_token_file

        write_token_file(8080, "file-token")
        mock_post.return_value = _mock_response(200, {"status": "accepted"})

        env = {k: v for k, v in os.environ.items() if k != "CONDUCTOR_GATE_TOKEN"}
        with patch.dict(os.environ, env, clear=True):
            result = runner.invoke(
                app,
                ["gate", "respond", "--port", "8080", "--choice", "approve", "--agent", "g1"],
            )
        assert result.exit_code == 0

        headers = mock_post.call_args.kwargs.get("headers") or mock_post.call_args[1]["headers"]
        assert headers["Authorization"] == "Bearer file-token"

    @patch("httpx.post")
    def test_flag_token_overrides_token_file(self, mock_post: MagicMock) -> None:
        """--token still wins over a present token file."""
        from conductor.web.auth import write_token_file

        write_token_file(8080, "file-token")
        mock_post.return_value = _mock_response(200, {"status": "accepted"})

        result = runner.invoke(
            app,
            [
                "gate",
                "respond",
                "--port",
                "8080",
                "--choice",
                "approve",
                "--agent",
                "g1",
                "--token",
                "flag-token",
            ],
        )
        assert result.exit_code == 0

        headers = mock_post.call_args.kwargs.get("headers") or mock_post.call_args[1]["headers"]
        assert headers["Authorization"] == "Bearer flag-token"

    @patch("httpx.post")
    def test_env_token_overrides_token_file(self, mock_post: MagicMock) -> None:
        """CONDUCTOR_GATE_TOKEN still wins over a present token file."""
        from conductor.web.auth import write_token_file

        write_token_file(8080, "file-token")
        mock_post.return_value = _mock_response(200, {"status": "accepted"})

        with patch.dict(os.environ, {"CONDUCTOR_GATE_TOKEN": "env-token"}):
            result = runner.invoke(
                app,
                ["gate", "respond", "--port", "8080", "--choice", "approve", "--agent", "g1"],
            )
        assert result.exit_code == 0

        headers = mock_post.call_args.kwargs.get("headers") or mock_post.call_args[1]["headers"]
        assert headers["Authorization"] == "Bearer env-token"

    @patch("httpx.post")
    def test_403_error_message(self, mock_post: MagicMock) -> None:
        mock_post.return_value = _mock_response(403, {"error": "Invalid or missing token"})

        result = runner.invoke(
            app,
            ["gate", "respond", "--port", "8080", "--choice", "approve", "--agent", "g1"],
        )
        assert result.exit_code == 1
        assert "Authentication failed" in result.output

    @patch("httpx.post")
    def test_409_error_message(self, mock_post: MagicMock) -> None:
        mock_post.return_value = _mock_response(
            409, {"error": "No human gate is currently waiting for a response"}
        )

        result = runner.invoke(
            app,
            ["gate", "respond", "--port", "8080", "--choice", "approve", "--agent", "g1"],
        )
        assert result.exit_code == 1
        assert "waiting" in result.output.lower()


class TestGateRespondAutoDiscovery:
    """Auto-discovery of agent name via /api/gate-status."""

    @patch("httpx.post")
    @patch("httpx.get")
    def test_auto_discover_agent(self, mock_get: MagicMock, mock_post: MagicMock) -> None:
        mock_get.return_value = _mock_response(200, {"waiting": True, "agent_name": "auto-gate"})
        mock_post.return_value = _mock_response(200, {"status": "accepted"})

        result = runner.invoke(
            app,
            ["gate", "respond", "--port", "8080", "--choice", "approve"],
        )
        assert result.exit_code == 0
        assert "auto-gate" in result.output

        body = mock_post.call_args.kwargs.get("json") or mock_post.call_args[1]["json"]
        assert body["agent_name"] == "auto-gate"

    @patch("httpx.get")
    def test_no_gate_waiting(self, mock_get: MagicMock) -> None:
        mock_get.return_value = _mock_response(200, {"waiting": False, "agent_name": None})

        result = runner.invoke(
            app,
            ["gate", "respond", "--port", "8080", "--choice", "approve"],
        )
        assert result.exit_code == 1
        assert "No gate is currently waiting" in result.output

    @patch("httpx.get")
    def test_auto_discover_connect_error(self, mock_get: MagicMock) -> None:
        mock_get.side_effect = httpx.ConnectError("refused")

        result = runner.invoke(
            app,
            ["gate", "respond", "--port", "9999", "--choice", "approve"],
        )
        assert result.exit_code == 1
        assert "Cannot connect" in result.output

    @patch("httpx.get")
    def test_auto_discover_http_error(self, mock_get: MagicMock) -> None:
        """A non-connect HTTP error during auto-discovery is reported clearly."""
        mock_get.side_effect = httpx.HTTPError("boom")

        result = runner.invoke(
            app,
            ["gate", "respond", "--port", "8080", "--choice", "approve"],
        )
        assert result.exit_code == 1
        assert "Failed to query gate status" in result.output

    @patch("httpx.post")
    @patch("httpx.get")
    def test_unique_gate_from_new_status_shape(
        self, mock_get: MagicMock, mock_post: MagicMock
    ) -> None:
        mock_get.return_value = _mock_response(
            200,
            {
                "waiting": True,
                "agent_name": "legacy",
                "prompt_id": "legacy:1",
                "gates": [
                    {
                        "agent_name": "review",
                        "prompt_id": "review:1",
                        "subworkflow_path": [],
                    }
                ],
            },
        )
        mock_post.return_value = _mock_response(200, {"status": "accepted"})

        result = runner.invoke(app, ["gate", "respond", "-p", "8080", "-c", "approve"])

        assert result.exit_code == 0
        assert mock_post.call_args.kwargs["json"]["agent_name"] == "review"
        assert mock_post.call_args.kwargs["json"]["prompt_id"] == "review:1"

    @pytest.mark.parametrize("gate_prompt_id", [None, "review:new"])
    @pytest.mark.parametrize("status_shape", ["legacy", "array"])
    @pytest.mark.parametrize("agent_args", [[], ["--agent", "review"]])
    @patch("httpx.post")
    @patch("httpx.get")
    def test_explicit_prompt_id_must_match_the_lone_gate(
        self,
        mock_get: MagicMock,
        mock_post: MagicMock,
        gate_prompt_id: str | None,
        status_shape: str,
        agent_args: list[str],
    ) -> None:
        gate = {"agent_name": "review"}
        if gate_prompt_id is not None:
            gate["prompt_id"] = gate_prompt_id
        status: dict[str, object] = {"waiting": True, **gate}
        if status_shape == "array":
            status = {
                "waiting": True,
                "agent_name": "legacy",
                "prompt_id": "review:old",
                "gates": [gate],
            }
        mock_get.return_value = _mock_response(200, status)

        result = runner.invoke(
            app,
            ["gate", "respond", "-p", "8080", "-c", "approve", "--prompt-id", "review:old"]
            + agent_args,
        )

        assert result.exit_code == 1
        assert "No open gate matches" in " ".join(result.output.split())
        assert "No response was sent" in " ".join(result.output.split())
        mock_post.assert_not_called()

    @patch("httpx.post")
    @patch("httpx.get")
    def test_explicit_prompt_id_matches_the_lone_gate(
        self, mock_get: MagicMock, mock_post: MagicMock
    ) -> None:
        mock_get.return_value = _mock_response(
            200,
            {
                "waiting": True,
                "agent_name": "legacy",
                "prompt_id": "legacy:1",
                "gates": [{"agent_name": "review", "prompt_id": "review:old"}],
            },
        )
        mock_post.return_value = _mock_response(200, {"status": "accepted"})

        result = runner.invoke(
            app,
            ["gate", "respond", "-p", "8080", "-c", "approve", "--prompt-id", "review:old"],
        )

        assert result.exit_code == 0
        assert mock_post.call_args.kwargs["json"] == {
            "agent_name": "review",
            "selected_value": "approve",
            "prompt_id": "review:old",
        }

    @pytest.mark.parametrize("modern", [True, False])
    @patch("httpx.post")
    @patch("httpx.get")
    def test_wrong_agent_with_one_open_gate_only_posts_for_legacy_status(
        self, mock_get: MagicMock, mock_post: MagicMock, modern: bool
    ) -> None:
        gate = {"agent_name": "A", "prompt_id": "A:1"}
        status: dict[str, object] = {"waiting": True, **gate}
        if modern:
            status["gates"] = [gate]
        mock_get.return_value = _mock_response(200, status)
        mock_post.return_value = _mock_response(409, {"error": "wrong agent"})

        result = runner.invoke(
            app, ["gate", "respond", "-p", "8080", "-c", "approve", "--agent", "B"]
        )

        if modern:
            assert result.exit_code == 1
            assert "No response was sent" in " ".join(result.output.split())
            mock_post.assert_not_called()
        else:
            assert result.exit_code == 1
            assert mock_post.call_args.kwargs["json"] == {
                "agent_name": "B",
                "selected_value": "approve",
            }

    @patch("httpx.post")
    @patch("httpx.get")
    def test_ambiguous_status_lists_gates_and_sends_nothing(
        self, mock_get: MagicMock, mock_post: MagicMock
    ) -> None:
        mock_get.return_value = _mock_response(
            200,
            {
                "waiting": True,
                "agent_name": "[/cyan]new",
                "prompt_id": "new:1",
                "gates": [
                    {
                        "agent_name": "review[/cyan]",
                        "prompt_id": "old:1",
                        "subworkflow_path": ["batch[0]"],
                    },
                    {
                        "agent_name": "[/cyan]new",
                        "prompt_id": "new:1",
                        "subworkflow_path": ["batch[1]"],
                    },
                ],
            },
        )

        result = runner.invoke(app, ["gate", "respond", "-p", "8080", "-c", "approve"])

        assert result.exit_code == 1
        assert "No response was sent" in " ".join(result.output.split())
        assert "batch[0]" in result.output
        assert "review[/cyan]" in result.output
        assert "old:1" in result.output
        assert "batch[1]" in result.output
        assert "new:1" in result.output
        mock_post.assert_not_called()

    @patch("httpx.post")
    @patch("httpx.get")
    def test_agent_selects_the_only_matching_gate(
        self, mock_get: MagicMock, mock_post: MagicMock
    ) -> None:
        mock_get.return_value = _mock_response(
            200,
            {
                "waiting": True,
                "agent_name": "newer",
                "prompt_id": "newer:1",
                "gates": [
                    {
                        "agent_name": "review",
                        "prompt_id": "review:1",
                        "subworkflow_path": ["batch[0]"],
                    },
                    {
                        "agent_name": "newer",
                        "prompt_id": "newer:1",
                        "subworkflow_path": ["batch[1]"],
                    },
                ],
            },
        )
        mock_post.return_value = _mock_response(200, {"status": "accepted"})

        result = runner.invoke(
            app,
            ["gate", "respond", "-p", "8080", "-c", "approve", "--agent", "review"],
        )

        assert result.exit_code == 0
        body = mock_post.call_args.kwargs["json"]
        assert body["agent_name"] == "review"
        assert body["prompt_id"] == "review:1"

    @patch("httpx.post")
    @patch("httpx.get")
    def test_prompt_id_selects_the_exact_gate(
        self, mock_get: MagicMock, mock_post: MagicMock
    ) -> None:
        mock_get.return_value = _mock_response(
            200,
            {
                "waiting": True,
                "agent_name": "review",
                "prompt_id": "review:new",
                "gates": [
                    {
                        "agent_name": "review",
                        "prompt_id": "review:old",
                        "subworkflow_path": ["batch[0]"],
                    },
                    {
                        "agent_name": "review",
                        "prompt_id": "review:new",
                        "subworkflow_path": ["batch[1]"],
                    },
                ],
            },
        )
        mock_post.return_value = _mock_response(200, {"status": "accepted"})

        result = runner.invoke(
            app,
            [
                "gate",
                "respond",
                "-p",
                "8080",
                "-c",
                "approve",
                "--prompt-id",
                "review:old",
            ],
        )

        assert result.exit_code == 0
        body = mock_post.call_args.kwargs["json"]
        assert body["agent_name"] == "review"
        assert body["prompt_id"] == "review:old"

    @pytest.mark.parametrize(
        ("args", "missing"),
        [
            (["--agent", "missing"], "agent"),
            (["--prompt-id", "missing:1"], "prompt_id"),
            (["--agent", "missing", "--prompt-id", "missing:1"], "agent or prompt_id"),
        ],
    )
    @patch("httpx.post")
    @patch("httpx.get")
    def test_no_match_among_several_lists_gates_without_sending(
        self,
        mock_get: MagicMock,
        mock_post: MagicMock,
        args: list[str],
        missing: str,
    ) -> None:
        mock_get.return_value = _mock_response(
            200,
            {
                "waiting": True,
                "agent_name": "new",
                "prompt_id": "new:1",
                "gates": [
                    {
                        "agent_name": "old",
                        "prompt_id": "old:1",
                        "subworkflow_path": ["batch[0]"],
                    },
                    {
                        "agent_name": "new",
                        "prompt_id": "new:1",
                        "subworkflow_path": ["batch[1]"],
                    },
                ],
            },
        )

        result = runner.invoke(
            app,
            ["gate", "respond", "-p", "8080", "-c", "approve", *args],
        )

        normalized = " ".join(result.output.split())
        assert result.exit_code == 1
        assert "No open gate matches" in normalized
        assert "ambiguous" not in normalized.lower(), missing
        assert "batch[0]" in result.output
        assert "old:1" in result.output
        assert "batch[1]" in result.output
        assert "new:1" in result.output
        mock_post.assert_not_called()

    @patch("httpx.post")
    @patch("httpx.get")
    def test_duplicate_agent_match_is_still_ambiguous(
        self, mock_get: MagicMock, mock_post: MagicMock
    ) -> None:
        mock_get.return_value = _mock_response(
            200,
            {
                "waiting": True,
                "agent_name": "review",
                "prompt_id": "new:1",
                "gates": [
                    {
                        "agent_name": "review",
                        "prompt_id": "old:1",
                        "subworkflow_path": ["batch[0]"],
                    },
                    {
                        "agent_name": "review",
                        "prompt_id": "new:1",
                        "subworkflow_path": ["batch[1]"],
                    },
                ],
            },
        )

        result = runner.invoke(
            app,
            ["gate", "respond", "-p", "8080", "-c", "approve", "--agent", "review"],
        )

        assert result.exit_code == 1
        assert "ambiguous" in result.output.lower()
        mock_post.assert_not_called()

    @patch("httpx.post")
    @patch("httpx.get")
    def test_older_server_status_without_gates_still_works(
        self, mock_get: MagicMock, mock_post: MagicMock
    ) -> None:
        mock_get.return_value = _mock_response(
            200, {"waiting": True, "agent_name": "legacy", "prompt_id": "legacy:1"}
        )
        mock_post.return_value = _mock_response(200, {"status": "accepted"})

        result = runner.invoke(app, ["gate", "respond", "-p", "8080", "-c", "approve"])

        assert result.exit_code == 0
        assert mock_post.call_args.kwargs["json"] == {
            "agent_name": "legacy",
            "selected_value": "approve",
            "prompt_id": "legacy:1",
        }


class TestGateRespondErrorResponses:
    """Server error responses surface clear messages."""

    @patch("httpx.post")
    def test_post_http_error(self, mock_post: MagicMock) -> None:
        """A non-connect HTTP error on the POST is reported clearly."""
        mock_post.side_effect = httpx.HTTPError("boom")

        result = runner.invoke(
            app,
            ["gate", "respond", "--port", "8080", "--choice", "approve", "--agent", "g1"],
        )
        assert result.exit_code == 1
        assert "Request failed" in result.output

    @patch("httpx.post")
    def test_422_error_message(self, mock_post: MagicMock) -> None:
        mock_post.return_value = _mock_response(422, {"error": "selected_value is required"})

        result = runner.invoke(
            app,
            ["gate", "respond", "--port", "8080", "--choice", "approve", "--agent", "g1"],
        )
        assert result.exit_code == 1
        assert "selected_value is required" in result.output

    @patch("httpx.post")
    def test_unexpected_status_code(self, mock_post: MagicMock) -> None:
        mock_post.return_value = _mock_response(500, {"error": "internal"})

        result = runner.invoke(
            app,
            ["gate", "respond", "--port", "8080", "--choice", "approve", "--agent", "g1"],
        )
        assert result.exit_code == 1
        assert "Unexpected response" in result.output
        assert "500" in result.output


class TestGateRespondDeprecatedAlias:
    """The hidden ``gate-respond`` alias still works, warns, and forwards."""

    @patch("httpx.post")
    def test_alias_warns_and_forwards(self, mock_post: MagicMock) -> None:
        """`gate-respond` emits a deprecation notice and forwards to the impl."""
        mock_post.return_value = _mock_response(200, {"status": "accepted"})

        result = runner.invoke(
            app,
            ["gate-respond", "--port", "8080", "--choice", "approve", "--agent", "g1"],
        )
        assert result.exit_code == 0
        # Collapse Rich line-wrapping before matching the message.
        normalized = " ".join(result.output.split())
        assert "deprecated" in normalized
        assert "removed in a future release" in normalized
        assert "conductor gate respond" in normalized
        # Forwarded to the shared impl: the POST still fires and the gate resolves.
        assert "Gate resolved" in normalized
        mock_post.assert_called_once()

    @patch("httpx.post")
    def test_alias_matches_new_command(self, mock_post: MagicMock) -> None:
        """Alias resolves identically to ``gate respond`` — forwarding parity."""
        mock_post.return_value = _mock_response(200, {"status": "accepted"})
        args = ["--port", "8080", "--choice", "approve", "--agent", "g1"]

        alias = runner.invoke(app, ["gate-respond", *args])
        canonical = runner.invoke(app, ["gate", "respond", *args])

        assert alias.exit_code == canonical.exit_code == 0
        assert "Gate resolved" in alias.output
        assert "Gate resolved" in canonical.output
        # The canonical command does not print the deprecation notice.
        assert "deprecated" not in canonical.output

    @patch("httpx.post")
    @patch("httpx.get")
    def test_alias_accepts_prompt_id(self, mock_get: MagicMock, mock_post: MagicMock) -> None:
        mock_get.return_value = _mock_response(
            200, {"waiting": True, "agent_name": "review", "prompt_id": "review:1"}
        )
        mock_post.return_value = _mock_response(200, {"status": "accepted"})

        result = runner.invoke(
            app,
            [
                "gate-respond",
                "--port",
                "8080",
                "--choice",
                "approve",
                "--agent",
                "review",
                "--prompt-id",
                "review:1",
            ],
        )

        assert result.exit_code == 0
        assert mock_post.call_args.kwargs["json"]["prompt_id"] == "review:1"

    @patch("httpx.post")
    def test_alias_forwards_failure_exit_code(self, mock_post: MagicMock) -> None:
        """Alias propagates a non-zero exit from a failure path (403), in parity."""
        mock_post.return_value = _mock_response(403, {"error": "Invalid or missing token"})
        args = ["--port", "8080", "--choice", "approve", "--agent", "g1"]

        alias = runner.invoke(app, ["gate-respond", *args])
        canonical = runner.invoke(app, ["gate", "respond", *args])

        assert alias.exit_code == canonical.exit_code == 1
        assert "Authentication failed" in alias.output
        assert "Authentication failed" in canonical.output

    def test_alias_hidden_from_help(self) -> None:
        """The deprecated alias is registered and invokable, but marked hidden."""
        import click
        import typer

        group = typer.main.get_command(app)
        ctx = click.Context(group)
        alias = group.get_command(ctx, "gate-respond")
        assert alias is not None  # still invokable
        assert alias.hidden is True  # but out of --help
        # The canonical group stays visible.
        assert group.get_command(ctx, "gate").hidden is False


class TestGateRespondPromptToken:
    """The presentation token is echoed so an answer cannot be retargeted."""

    @pytest.mark.parametrize(
        "error",
        [
            httpx.ConnectError("connection refused [detail]"),
            httpx.ReadTimeout("status request timed out [detail]"),
            httpx.HTTPStatusError(
                "status unavailable [detail]",
                request=httpx.Request("GET", "http://127.0.0.1:8080/api/gate-status"),
                response=httpx.Response(503),
            ),
            ValueError("invalid JSON [detail]"),
        ],
    )
    @patch("httpx.post")
    @patch("httpx.get")
    def test_explicit_agent_discovery_error_never_posts(
        self, mock_get: MagicMock, mock_post: MagicMock, error: Exception
    ) -> None:
        mock_get.side_effect = error

        result = runner.invoke(
            app, ["gate", "respond", "-p", "8080", "-c", "approve", "-a", "review"]
        )

        assert result.exit_code == 1
        assert str(error) in result.output
        assert "retry" in result.output.lower()
        mock_post.assert_not_called()

    @patch("httpx.post")
    @patch("httpx.get")
    def test_token_forwarded_with_explicit_agent(
        self, mock_get: MagicMock, mock_post: MagicMock
    ) -> None:
        mock_get.return_value = _mock_response(
            200, {"waiting": True, "agent_name": "review", "prompt_id": "review:abc"}
        )
        mock_post.return_value = _mock_response(200, {"status": "accepted"})

        result = runner.invoke(
            app, ["gate", "respond", "-p", "8080", "-c", "approve", "--agent", "review"]
        )

        assert result.exit_code == 0
        assert mock_post.call_args.kwargs["json"]["prompt_id"] == "review:abc"

    @patch("httpx.post")
    @patch("httpx.get")
    def test_token_of_another_gate_is_not_borrowed(
        self, mock_get: MagicMock, mock_post: MagicMock
    ) -> None:
        mock_get.return_value = _mock_response(
            200, {"waiting": True, "agent_name": "other", "prompt_id": "other:1"}
        )
        mock_post.return_value = _mock_response(200, {"status": "accepted"})

        runner.invoke(app, ["gate", "respond", "-p", "8080", "-c", "approve", "-a", "review"])

        assert "prompt_id" not in mock_post.call_args.kwargs["json"]

    @patch("httpx.post")
    @patch("httpx.get")
    def test_captured_token_is_used_without_rediscovery(
        self, mock_get: MagicMock, mock_post: MagicMock
    ) -> None:
        from conductor.cli.gate import _gate_respond_impl

        mock_post.return_value = _mock_response(200, {"status": "accepted"})

        _gate_respond_impl(
            8080,
            "approve",
            "review",
            "text",
            None,
            prompt_id="review:old",
            discover=False,
        )

        mock_get.assert_not_called()
        body = mock_post.call_args.kwargs["json"]
        assert body["prompt_id"] == "review:old"
        assert body["additional_input"] == "text"

    @patch("httpx.post")
    @patch("httpx.get")
    def test_deadline_is_announced(self, mock_get: MagicMock, mock_post: MagicMock) -> None:
        mock_get.return_value = _mock_response(
            200,
            {
                "waiting": True,
                "agent_name": "review",
                "prompt_id": "review:1",
                "deadline": 2_000_000_000.0,
                "remaining_seconds": 42.4,
            },
        )
        mock_post.return_value = _mock_response(200, {"status": "accepted"})

        result = runner.invoke(app, ["gate", "respond", "-p", "8080", "-c", "approve"])

        assert result.exit_code == 0
        assert "42s" in result.output

    @patch("httpx.post")
    @patch("httpx.get")
    def test_expired_gate_fails_with_explanation(
        self, mock_get: MagicMock, mock_post: MagicMock
    ) -> None:
        mock_get.return_value = _mock_response(
            200, {"waiting": True, "agent_name": "review", "prompt_id": "review:1"}
        )
        mock_post.return_value = _mock_response(
            409, {"error": "The gate timed out before the response arrived."}
        )

        result = runner.invoke(app, ["gate", "respond", "-p", "8080", "-c", "approve"])

        assert result.exit_code == 1
        assert "timed out" in result.output
        assert "deadline" in result.output
