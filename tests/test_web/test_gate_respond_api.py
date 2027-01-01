"""Tests for POST /api/gate-respond and GET /api/gate-status endpoints.

Covers:
- Valid gate-respond request returns 200 and is claimed by the waiting prompt
- Missing selected_value returns 422
- agent_name not matching the waiting gate returns 409
- no gate waiting returns 409
- Token mismatch when CONDUCTOR_GATE_TOKEN is set returns 403 (Authorization header)
- A token is always required, even when CONDUCTOR_GATE_TOKEN is unset (issue #397)
- Gate-status returns waiting state correctly
"""

from __future__ import annotations

import asyncio
import os
from unittest.mock import patch

import httpx
from starlette.testclient import TestClient

from conductor.events import WorkflowEventEmitter
from conductor.web.server import WebDashboard
from tests.test_web.conftest import TEST_PORT, make_client, park_gate


def _make_dashboard() -> tuple[WorkflowEventEmitter, WebDashboard]:
    """Create an emitter and dashboard pair for testing."""
    emitter = WorkflowEventEmitter()
    dashboard = WebDashboard(emitter, host="127.0.0.1", port=0)
    return emitter, dashboard


class TestGateRespondValidRequest:
    """POST /api/gate-respond with a valid body returns 200 and queues payload."""

    def test_valid_request_accepted(self) -> None:
        _, dashboard = _make_dashboard()
        gate = park_gate(dashboard, "review-gate")
        with make_client(dashboard) as client:
            resp = client.post(
                "/api/gate-respond",
                json={
                    "agent_name": "review-gate",
                    "selected_value": "approve",
                },
            )
            assert resp.status_code == 200
            assert resp.json() == {"status": "accepted"}

            # Verify the waiting prompt claimed it
            msg = gate.messages[0]
            assert msg["type"] == "gate_response"
            assert msg["agent_name"] == "review-gate"
            assert msg["selected_value"] == "approve"

    def test_valid_request_with_additional_input(self) -> None:
        _, dashboard = _make_dashboard()
        gate = park_gate(dashboard, "review-gate")
        with make_client(dashboard) as client:
            resp = client.post(
                "/api/gate-respond",
                json={
                    "agent_name": "review-gate",
                    "selected_value": "approve",
                    "additional_input": "Looks good to me",
                },
            )
            assert resp.status_code == 200

            msg = gate.messages[0]
            assert msg["additional_input"] == "Looks good to me"


class TestGateRespondMissingFields:
    """POST /api/gate-respond with missing required fields returns 422."""

    def test_missing_selected_value(self) -> None:
        _, dashboard = _make_dashboard()
        with make_client(dashboard) as client:
            resp = client.post(
                "/api/gate-respond",
                json={"agent_name": "review-gate"},
            )
            assert resp.status_code == 422
            assert "selected_value" in resp.json()["error"]

    def test_missing_agent_name(self) -> None:
        _, dashboard = _make_dashboard()
        with make_client(dashboard) as client:
            resp = client.post(
                "/api/gate-respond",
                json={"selected_value": "approve"},
            )
            assert resp.status_code == 422
            assert "agent_name" in resp.json()["error"]


class TestGateRespondMalformedBody:
    """POST /api/gate-respond with malformed or non-dict JSON body returns 422."""

    def test_invalid_json_body(self) -> None:
        _, dashboard = _make_dashboard()
        with make_client(dashboard) as client:
            resp = client.post(
                "/api/gate-respond",
                content="not json",
                headers={"content-type": "application/json"},
            )
            assert resp.status_code == 422
            assert "Invalid JSON" in resp.json()["error"]

    def test_non_dict_json_body(self) -> None:
        _, dashboard = _make_dashboard()
        with make_client(dashboard) as client:
            resp = client.post(
                "/api/gate-respond",
                content='["a", "b"]',
                headers={"content-type": "application/json"},
            )
            assert resp.status_code == 422
            assert "JSON object" in resp.json()["error"]

    def test_null_json_body(self) -> None:
        _, dashboard = _make_dashboard()
        with make_client(dashboard) as client:
            resp = client.post(
                "/api/gate-respond",
                content="null",
                headers={"content-type": "application/json"},
            )
            assert resp.status_code == 422
            assert "JSON object" in resp.json()["error"]


class TestGateRespondTokenAuth:
    """Token authentication for POST /api/gate-respond.

    Since issue #397, a token is *always* required -- the per-run minted
    token when ``CONDUCTOR_GATE_TOKEN`` is unset, or the env var's value
    when it is set. These tests build a bare client (host-matched, no
    default Authorization header) so each one controls exactly what
    token is presented.
    """

    def _bare_client(self, dashboard: WebDashboard) -> TestClient:
        """A host-matched client presenting no default Authorization header."""
        dashboard._actual_port = TEST_PORT
        return TestClient(
            dashboard.app,
            base_url=f"http://127.0.0.1:{TEST_PORT}",
            headers={"Content-Type": "application/json"},
        )

    def test_token_mismatch_returns_403(self) -> None:
        _, dashboard = _make_dashboard()
        with (
            patch.dict(os.environ, {"CONDUCTOR_GATE_TOKEN": "correct-token"}),
            self._bare_client(dashboard) as client,
        ):
            resp = client.post(
                "/api/gate-respond",
                json={
                    "agent_name": "review-gate",
                    "selected_value": "approve",
                },
                headers={"Authorization": "Bearer wrong-token"},
            )
            assert resp.status_code == 403
            assert "token" in resp.json()["error"].lower()

    def test_missing_token_returns_403_when_required(self) -> None:
        _, dashboard = _make_dashboard()
        with (
            patch.dict(os.environ, {"CONDUCTOR_GATE_TOKEN": "correct-token"}),
            self._bare_client(dashboard) as client,
        ):
            resp = client.post(
                "/api/gate-respond",
                json={
                    "agent_name": "review-gate",
                    "selected_value": "approve",
                },
            )
            assert resp.status_code == 403

    def test_token_in_body_is_rejected(self) -> None:
        """A token supplied in the JSON body (old behavior) no longer authenticates."""
        _, dashboard = _make_dashboard()
        with (
            patch.dict(os.environ, {"CONDUCTOR_GATE_TOKEN": "correct-token"}),
            self._bare_client(dashboard) as client,
        ):
            resp = client.post(
                "/api/gate-respond",
                json={
                    "agent_name": "review-gate",
                    "selected_value": "approve",
                    "token": "correct-token",
                },
            )
            assert resp.status_code == 403

    def test_correct_token_accepted(self) -> None:
        _, dashboard = _make_dashboard()
        park_gate(dashboard, "review-gate")
        with (
            patch.dict(os.environ, {"CONDUCTOR_GATE_TOKEN": "correct-token"}),
            self._bare_client(dashboard) as client,
        ):
            resp = client.post(
                "/api/gate-respond",
                json={
                    "agent_name": "review-gate",
                    "selected_value": "approve",
                },
                headers={"Authorization": "Bearer correct-token"},
            )
            assert resp.status_code == 200

    def test_minted_token_required_when_env_unset(self) -> None:
        """A token is required even when CONDUCTOR_GATE_TOKEN is unset (issue #397).

        Replaces the pre-#397 ``test_no_token_required_when_env_unset``,
        which encoded the opposite behavior -- "unset env var means no
        auth" -- that this change ends. The per-run minted token
        (``dashboard.token``) must now be presented regardless.
        """
        _, dashboard = _make_dashboard()
        park_gate(dashboard, "review-gate")
        env = {k: v for k, v in os.environ.items() if k != "CONDUCTOR_GATE_TOKEN"}
        with (
            patch.dict(os.environ, env, clear=True),
            self._bare_client(dashboard) as client,
        ):
            resp = client.post(
                "/api/gate-respond",
                json={
                    "agent_name": "review-gate",
                    "selected_value": "approve",
                },
            )
            assert resp.status_code == 403

            resp = client.post(
                "/api/gate-respond",
                json={
                    "agent_name": "review-gate",
                    "selected_value": "approve",
                },
                headers={"Authorization": f"Bearer {dashboard.token}"},
            )
            assert resp.status_code == 200


class TestGateRespondAgentMatch:
    """POST /api/gate-respond validates the agent_name against the waiting gate."""

    def test_no_gate_waiting_returns_409(self) -> None:
        _, dashboard = _make_dashboard()
        # No prompt is registered (no gate parked)
        with make_client(dashboard) as client:
            resp = client.post(
                "/api/gate-respond",
                json={"agent_name": "review-gate", "selected_value": "approve"},
            )
            assert resp.status_code == 409
            assert "waiting" in resp.json()["error"].lower()

    def test_mismatched_agent_returns_409(self) -> None:
        _, dashboard = _make_dashboard()
        gate = park_gate(dashboard, "review-gate")
        with make_client(dashboard) as client:
            resp = client.post(
                "/api/gate-respond",
                json={"agent_name": "other-gate", "selected_value": "approve"},
            )
            assert resp.status_code == 409
            error = resp.json()["error"]
            assert "other-gate" in error
            assert "review-gate" in error
            # The mismatched response must NOT be claimed.
            assert gate.messages == []
            assert gate.resolver.winner is None


class TestGateStatus:
    """GET /api/gate-status endpoint."""

    def test_no_gate_waiting(self) -> None:
        _, dashboard = _make_dashboard()
        with make_client(dashboard) as client:
            resp = client.get("/api/gate-status")
            assert resp.status_code == 200
            data = resp.json()
            assert data["waiting"] is False
            assert data["agent_name"] is None
            assert data["gates"] == []

    def test_gate_waiting(self) -> None:
        _, dashboard = _make_dashboard()
        # Simulate the engine registering a waiting prompt
        park_gate(dashboard, "review-gate")
        with make_client(dashboard) as client:
            resp = client.get("/api/gate-status")
            assert resp.status_code == 200
            data = resp.json()
            assert data["waiting"] is True
            assert data["agent_name"] == "review-gate"
            assert [gate["agent_name"] for gate in data["gates"]] == ["review-gate"]
            assert data["gates"][0]["subworkflow_path"] == []

    def test_two_gate_status_uses_newest_at_top_level_and_preserves_order(self) -> None:
        _, dashboard = _make_dashboard()
        park_gate(
            dashboard,
            "old",
            "old:1",
            subworkflow_path=["batch[0]"],
        )
        park_gate(
            dashboard,
            "new",
            "new:1",
            subworkflow_path=["batch[1]"],
        )

        with make_client(dashboard) as client:
            data = client.get("/api/gate-status").json()

        assert data["waiting"] is True
        assert (data["agent_name"], data["prompt_id"]) == ("new", "new:1")
        assert [gate["prompt_id"] for gate in data["gates"]] == ["old:1", "new:1"]
        assert [gate["subworkflow_path"] for gate in data["gates"]] == [
            ["batch[0]"],
            ["batch[1]"],
        ]
        assert "gates" not in data["gates"][0]

    def test_gate_cleared_after_response(self) -> None:
        """wait_for_gate_response unregisters its prompt on return."""
        _, dashboard = _make_dashboard()

        async def _test() -> None:
            task = asyncio.create_task(dashboard.wait_for_gate_response("g1"))
            await asyncio.sleep(0)
            outcome = dashboard.submit_gate_response({"agent_name": "g1", "selected_value": "ok"})
            assert outcome.accepted
            result = await asyncio.wait_for(task, timeout=2.0)
            assert result["selected_value"] == "ok"
            assert dashboard.gate_status_payload()["waiting"] is False

        asyncio.run(_test())


class TestGateRespondAuthOrdering:
    """The token check must take precedence over field validation (security first)."""

    def test_token_check_precedes_field_validation(self) -> None:
        """A request missing both the token and required fields returns 403, not 422.

        Pins the ordering as a security property: an unauthenticated caller must
        not be able to probe field-validation behavior (or learn which fields are
        required) before passing auth.
        """
        _, dashboard = _make_dashboard()
        dashboard._actual_port = TEST_PORT
        with (
            patch.dict(os.environ, {"CONDUCTOR_GATE_TOKEN": "correct-token"}),
            TestClient(
                dashboard.app,
                base_url=f"http://127.0.0.1:{TEST_PORT}",
                headers={"Content-Type": "application/json"},
            ) as client,
        ):
            # Empty body: a valid JSON object but missing agent_name/selected_value
            # and carrying no Authorization header.
            resp = client.post("/api/gate-respond", json={})
            assert resp.status_code == 403
            assert "token" in resp.json()["error"].lower()


class TestGateRespondEndToEnd:
    """Full HTTP submit -> engine consumes -> awaiting coroutine continues."""

    async def test_http_gate_round_trip(self) -> None:
        """A POST resolves a parked gate and the awaiting coroutine returns it.

        Exercises the real HTTP endpoint (not a manual queue insert) against a
        gate that is genuinely parked in ``wait_for_gate_response``, and asserts
        the waiting state is set while parked and cleared after resolution.
        """
        _, dashboard = _make_dashboard()

        # Engine side: park a gate. wait_for_gate_response registers the prompt.
        wait_task = asyncio.create_task(dashboard.wait_for_gate_response("review-gate"))
        await asyncio.sleep(0)  # let the task run up to the wait
        assert dashboard.gate_status_payload()["agent_name"] == "review-gate"

        # Client side: resolve it through the real ASGI endpoint in this loop.
        dashboard._actual_port = TEST_PORT
        transport = httpx.ASGITransport(app=dashboard.app)
        async with httpx.AsyncClient(
            transport=transport,
            base_url=f"http://127.0.0.1:{TEST_PORT}",
            headers={
                "Authorization": f"Bearer {dashboard.token}",
                "Content-Type": "application/json",
            },
        ) as client:
            resp = await client.post(
                "/api/gate-respond",
                json={
                    "agent_name": "review-gate",
                    "selected_value": "approve",
                    "additional_input": "lgtm",
                },
            )
        assert resp.status_code == 200

        # Engine side: the awaiting coroutine receives the posted response.
        result = await asyncio.wait_for(wait_task, timeout=1.0)
        assert result["selected_value"] == "approve"
        assert result["additional_input"] == "lgtm"
        # Waiting state is cleared once the gate resolves.
        assert dashboard.gate_status_payload()["waiting"] is False


class TestTimedGateResponses:
    """Timed prompts: required token, single winner, deadline and status (#700)."""

    def test_status_reports_deadline_and_fresh_remaining_time(self) -> None:
        import time as _time

        _, dashboard = _make_dashboard()
        deadline = _time.time() + 120
        park_gate(dashboard, "review", "review:1", deadline=deadline)
        with make_client(dashboard) as client:
            data = client.get("/api/gate-status").json()

        assert data["waiting"] is True
        assert data["timed"] is True
        assert data["prompt_id"] == "review:1"
        assert data["deadline"] == deadline
        assert 0 < data["remaining_seconds"] <= 120
        assert data["timeout"]["choose"] == "approve"

    def test_untimed_status_has_no_deadline(self) -> None:
        _, dashboard = _make_dashboard()
        park_gate(dashboard, "review", "review:1")
        with make_client(dashboard) as client:
            data = client.get("/api/gate-status").json()

        assert data["timed"] is False
        assert "deadline" not in data

    def test_timed_gate_requires_prompt_id(self) -> None:
        import time as _time

        _, dashboard = _make_dashboard()
        gate = park_gate(dashboard, "review", "review:1", deadline=_time.time() + 60)
        with make_client(dashboard) as client:
            resp = client.post(
                "/api/gate-respond", json={"agent_name": "review", "selected_value": "approve"}
            )

        assert resp.status_code == 409
        assert "prompt_id" in resp.json()["error"]
        assert gate.messages == []

    def test_duplicate_submission_gets_409(self) -> None:
        import time as _time

        _, dashboard = _make_dashboard()
        gate = park_gate(dashboard, "review", "review:1", deadline=_time.time() + 60)
        body = {"agent_name": "review", "selected_value": "approve", "prompt_id": "review:1"}
        with make_client(dashboard) as client:
            first = client.post("/api/gate-respond", json=body)
            second = client.post("/api/gate-respond", json={**body, "selected_value": "reject"})

        assert first.status_code == 200
        assert second.status_code == 409
        assert [m["selected_value"] for m in gate.messages] == ["approve"]

    def test_stale_prompt_gets_409(self) -> None:
        import time as _time

        _, dashboard = _make_dashboard()
        park_gate(dashboard, "review", "review:2", deadline=_time.time() + 60)
        with make_client(dashboard) as client:
            resp = client.post(
                "/api/gate-respond",
                json={"agent_name": "review", "selected_value": "approve", "prompt_id": "review:1"},
            )

        assert resp.status_code == 409

    def test_late_submission_gets_409_and_timeout_wins(self) -> None:
        now = [1000.0]
        _, dashboard = _make_dashboard()
        gate = park_gate(dashboard, "review", "review:1", deadline=1010.0, clock=lambda: now[0])
        now[0] = 1010.0
        with make_client(dashboard) as client:
            resp = client.post(
                "/api/gate-respond",
                json={"agent_name": "review", "selected_value": "approve", "prompt_id": "review:1"},
            )

        assert resp.status_code == 409
        assert "timed out" in resp.json()["error"]
        winner = gate.resolver.winner
        assert winner is not None and winner.channel == "timeout"

    def test_invalid_choice_is_422_and_gate_stays_open(self) -> None:
        _, dashboard = _make_dashboard()
        gate = park_gate(dashboard, "review", "review:1", choices=("approve",))
        with make_client(dashboard) as client:
            bad = client.post(
                "/api/gate-respond",
                json={"agent_name": "review", "selected_value": "merge", "prompt_id": "review:1"},
            )
            good = client.post(
                "/api/gate-respond",
                json={"agent_name": "review", "selected_value": "approve", "prompt_id": "review:1"},
            )

        assert bad.status_code == 422
        assert good.status_code == 200
        assert len(gate.messages) == 1

    async def test_engine_registration_requires_complete_feedback(self) -> None:
        """Through the engine's own validator: a timed choice needing text needs it."""
        import time as _time

        from conductor.config.schema import (
            GateOption,
            HumanGateStepDef,
            WorkflowConfig,
            WorkflowDef,
        )
        from conductor.engine.workflow import RunContext, WorkflowEngine
        from conductor.providers.copilot import CopilotProvider

        _, dashboard = _make_dashboard()
        config = WorkflowConfig(
            workflow=WorkflowDef(name="timed", entry_point="review"),
            agents=[
                HumanGateStepDef(
                    name="review",
                    prompt="ok?",
                    options=[
                        GateOption(label="Approve", value="approve", route="$end"),
                        GateOption(
                            label="Changes", value="changes", route="$end", prompt_for="feedback"
                        ),
                    ],
                    timeout={"after": "5m", "choose": "approve"},  # type: ignore[arg-type]
                )
            ],
            output={"selected": "{{ review.output.selected }}"},
        )
        engine = WorkflowEngine(
            config,
            CopilotProvider(mock_handler=lambda *a: {}),
            web_dashboard=dashboard,
            run_context=RunContext(bg_mode=True),
        )
        run = asyncio.create_task(engine.run({}))
        for _ in range(100):
            if dashboard.gate_status_payload()["waiting"]:
                break
            await asyncio.sleep(0.01)
        status = dashboard.gate_status_payload()
        assert status["deadline"] > _time.time()

        incomplete = dashboard.submit_gate_response(
            {"agent_name": "review", "selected_value": "changes", "prompt_id": status["prompt_id"]}
        )
        complete = dashboard.submit_gate_response(
            {
                "agent_name": "review",
                "selected_value": "changes",
                "additional_input": "needs tests",
                "prompt_id": status["prompt_id"],
            }
        )
        result = await asyncio.wait_for(run, timeout=5)

        assert (incomplete.accepted, incomplete.status) == (False, 422)
        assert complete.accepted
        assert result["selected"] == "changes"
        assert engine.context.agent_outputs["review"]["additional_input"] == {
            "feedback": "needs tests"
        }
        assert dashboard.gate_status_payload()["waiting"] is False
