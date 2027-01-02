"""Optional Claude Agent SDK model handshake tests."""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest

pytest.importorskip("claude_agent_sdk")

from conductor.providers.claude_agent_sdk import (
    ClaudeAgentSdkProvider,
    ClaudeAuthStatus,
    SettingSource,
)


class TestClaudeAgentSdkModelHandshake:
    def _client(self, monkeypatch: pytest.MonkeyPatch, info: Any = None) -> Mock:
        client = Mock()
        client._query = None
        client.connect = AsyncMock()
        client.disconnect = AsyncMock()
        client.get_server_info = AsyncMock(return_value=info)
        monkeypatch.setattr(
            "conductor.providers.claude_agent_sdk.ClaudeSDKClient", Mock(return_value=client)
        )
        return client

    @pytest.mark.parametrize("failures", [1, 2])
    async def test_fleet_model_listing_shutdown_logs_type_without_exception_text(
        self, failures: int, caplog: pytest.LogCaptureFixture
    ) -> None:
        from conductor.providers import diagnostics
        from tests.test_providers.claude_sdk_harness import (
            FakeTransport,
            gated_scope,
            patch_sdk_entry,
        )

        sentinel = "private-close-response-never-print"
        transport = FakeTransport(
            models=[{"value": "claude-sonnet-5-6"}],
            close_failures=[RuntimeError(sentinel) for _ in range(failures)],
        )
        with patch_sdk_entry(transport), caplog.at_level(logging.WARNING):
            async with gated_scope() as scope:
                scope.watch(transport)
                diag = await diagnostics.gather_provider(
                    "claude-agent-sdk", check=True, list_models=True
                )
        assert diag.connection_ok is True
        assert sentinel not in str(diag)
        assert sentinel not in caplog.text
        records = [
            record
            for record in caplog.records
            if "could not confirm SDK shutdown" in record.message
        ]
        assert len(records) == failures
        assert records[0].levelno == logging.WARNING
        assert "RuntimeError" in records[0].message
        assert all(record.exc_info is None for record in records)
        if failures == 1:
            assert diag.models is not None and [model.id for model in diag.models] == [
                "claude-sonnet-5-6"
            ]
            assert diag.models_error is None
            assert transport.close_completed == 1
        else:
            assert diag.models is None
            assert diag.models_error == "Claude CLI model listing cleanup failed"
            assert records[1].levelno == logging.ERROR
            assert "RuntimeError" in records[1].message
            assert transport.close_completed == 0
            await transport.close()
        assert transport.alive is False

    async def test_resolved_ids_capabilities_and_no_tools_or_project_settings(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            "conductor.providers.claude_agent_sdk._find_claude_cli", lambda: Path("fake-cli")
        )
        monkeypatch.setenv("ANTHROPIC_API_KEY", "fake-secret")
        monkeypatch.setenv("FAKE_SETTING", "forwarded")
        client = Mock()
        client.connect = AsyncMock()
        client.disconnect = AsyncMock()
        client.get_server_info = AsyncMock(
            return_value={
                "models": [
                    {
                        "value": "default",
                        "resolvedModel": "claude-opus-5-6",
                        "supportedEffortLevels": ["low", "high", "max"],
                    },
                    {"value": "claude-opus-5-6", "displayName": "duplicate"},
                    {"value": "sonnet", "displayName": "not an id"},
                    {"value": "claude-haiku-4-5", "supportsEffort": False},
                    {"displayName": "no id"},
                    {"value": ""},
                    {"value": "claude-sonnet-5-6", "supportsEffort": True},
                ]
            }
        )
        factory = Mock(return_value=client)
        monkeypatch.setattr("conductor.providers.claude_agent_sdk.ClaudeSDKClient", factory)
        provider = ClaudeAgentSdkProvider(auth_mode="subscription", setting_sources=[])
        assert await provider.list_models() == [
            "claude-opus-5-6",
            "claude-haiku-4-5",
            "claude-sonnet-5-6",
        ]
        caps = await provider.get_model_capabilities("claude-opus-5-6")
        assert caps is not None and caps.supported_reasoning_efforts == ["low", "high", "max"]
        caps = await provider.get_model_capabilities("claude-haiku-4-5")
        assert caps is not None and caps.supported_reasoning_efforts == []
        assert await provider.get_model_capabilities("claude-sonnet-5-6") is None
        assert await provider.get_model_capabilities("missing") is None
        client.connect.assert_awaited_once_with()
        client.disconnect.assert_awaited_once()
        client.query.assert_not_called()
        options = factory.call_args.args[0]
        assert options.tools == [] and options.permission_mode == "dontAsk"
        assert options.setting_sources == [] and options.skills == []
        assert options.strict_mcp_config is True and options.mcp_servers == {}
        assert options.env["ANTHROPIC_API_KEY"] == ""
        assert options.env["FAKE_SETTING"] == "forwarded"

    async def test_cancelled_auth_can_be_retried(self, monkeypatch: pytest.MonkeyPatch) -> None:
        client = self._client(monkeypatch, {"models": [{"value": "claude-sonnet-5-6"}]})
        provider = ClaudeAgentSdkProvider()
        entered = asyncio.Event()

        async def auth(**_kwargs: object) -> ClaudeAuthStatus:
            entered.set()
            await asyncio.Event().wait()
            raise AssertionError("unreachable")

        monkeypatch.setattr(provider, "_check_auth_readiness", auth)
        attempt = asyncio.create_task(provider.list_models())
        await entered.wait()
        attempt.cancel()
        with pytest.raises(asyncio.CancelledError):
            await attempt
        assert provider.model_listing_error_hint is None
        monkeypatch.setattr(
            provider,
            "_check_auth_readiness",
            AsyncMock(return_value=ClaudeAuthStatus("auto", "subscription", True)),
        )
        assert await provider.list_models() == ["claude-sonnet-5-6"]
        client.connect.assert_awaited_once_with()

    async def test_cancelled_handshake_can_be_retried(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        client = self._client(monkeypatch, {"models": [{"value": "claude-sonnet-5-6"}]})
        provider = ClaudeAgentSdkProvider()
        entered = asyncio.Event()
        release = asyncio.Event()

        async def connect() -> None:
            entered.set()
            await release.wait()

        client.connect.side_effect = connect
        attempt = asyncio.create_task(provider.list_models())
        await entered.wait()
        attempt.cancel()
        await asyncio.sleep(0)
        assert not attempt.done()
        client.disconnect.assert_not_called()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await attempt
        client.disconnect.assert_awaited_once()
        client.connect.side_effect = None
        assert await provider.list_models() == ["claude-sonnet-5-6"]
        assert provider.model_listing_error_hint is None
        assert client.connect.await_count == 2

    @pytest.mark.parametrize("phase", ["connect", "write"])
    @pytest.mark.parametrize("cancel", [False, True], ids=["timeout", "cancel"])
    async def test_real_sdk_gates_release_transport_and_preserve_outcome(
        self, monkeypatch: pytest.MonkeyPatch, phase: str, cancel: bool
    ) -> None:
        from tests.test_providers.claude_sdk_harness import (
            FakeTransport,
            gated_scope,
            patch_sdk_entry,
        )

        monkeypatch.setattr("conductor.providers.claude_agent_sdk._MODEL_LISTING_TIMEOUT", 0.05)
        transport = FakeTransport()
        gate = transport.connect_gate if phase == "connect" else transport.write_gate
        gate.clear()
        started = transport.connect_started if phase == "connect" else transport.write_started
        with patch_sdk_entry(transport):
            async with gated_scope() as scope:
                scope.watch(transport)
                provider = ClaudeAgentSdkProvider()
                task = scope.track(asyncio.create_task(provider.list_models()))
                await started.wait()
                if cancel:
                    task.cancel()
                await asyncio.sleep(0.1)
                if phase == "connect":
                    assert not task.done()
                    assert transport.close_calls == 0
                else:
                    assert transport.close_completed == 1
                gate.set()
                if cancel:
                    with pytest.raises(asyncio.CancelledError):
                        await task
                    assert provider.model_listing_error_hint is None
                else:
                    assert await task is None
                    assert "timed out" in (provider.model_listing_error_hint or "")
                assert transport.connect_cancelled == 0
                assert transport.close_completed == 1
                assert transport.alive is False
                assert transport.user_messages == []
        if cancel:
            gate.set()
            retry_transport = FakeTransport(models=[{"value": "claude-sonnet-5-6"}])
            with patch_sdk_entry(retry_transport):
                assert await provider.list_models() == ["claude-sonnet-5-6"]
                assert retry_transport.connect_calls == 1
                assert retry_transport.close_completed == 1
                assert retry_transport.alive is False

    async def test_real_sdk_caller_cancellation_during_close_is_shielded(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from tests.test_providers.claude_sdk_harness import (
            FakeTransport,
            gated_scope,
            patch_sdk_entry,
        )

        transport = FakeTransport()
        transport.close_gate.clear()
        with patch_sdk_entry(transport):
            async with gated_scope() as scope:
                scope.watch(transport)
                provider = ClaudeAgentSdkProvider()
                task = scope.track(asyncio.create_task(provider.list_models()))
                await transport.close_started.wait()
                task.cancel()
                await asyncio.sleep(0)
                assert not task.done()
                assert transport.close_cancelled == 0
                transport.close_gate.set()
                with pytest.raises(asyncio.CancelledError):
                    await task
                assert transport.close_completed == 1
                assert transport.alive is False

    @pytest.mark.parametrize("fails", [False, True], ids=["close-succeeds", "close-fails"])
    async def test_real_sdk_second_callers_wait_for_cleanup_before_publication(
        self, monkeypatch: pytest.MonkeyPatch, fails: bool
    ) -> None:
        from tests.test_providers.claude_sdk_harness import (
            FakeTransport,
            gated_scope,
            patch_sdk_entry,
        )

        transport = FakeTransport(
            models=[{"value": "claude-sonnet-5-6", "supportedEffortLevels": ["low", "high"]}],
            close_failures=[RuntimeError("first"), RuntimeError("second")] if fails else [],
        )
        transport.close_gate.clear()
        with patch_sdk_entry(transport):
            async with gated_scope() as scope:
                scope.watch(transport)
                provider = ClaudeAgentSdkProvider()
                first = scope.track(asyncio.create_task(provider.list_models()))
                await transport.close_started.wait()
                second = scope.track(asyncio.create_task(provider.list_models()))
                capabilities = scope.track(
                    asyncio.create_task(provider.get_model_capabilities("claude-sonnet-5-6"))
                )
                await asyncio.sleep(0.02)
                assert not second.done()
                assert not capabilities.done()
                assert provider._model_info is None
                transport.close_gate.set()
                models = await first
                assert await second == models
                caps = await capabilities
                if fails:
                    assert models is None and caps is None
                    assert provider._model_info is None
                    assert "cleanup failed" in (provider.model_listing_error_hint or "")
                    assert transport.close_calls == 2
                    assert transport.close_completed == 0
                    await transport.close()
                else:
                    assert models == ["claude-sonnet-5-6"]
                    assert caps is not None and caps.supported_reasoning_efforts == ["low", "high"]
                    assert provider._model_info is not None
                    assert transport.close_calls == 1
                assert transport.alive is False
                assert transport.close_completed == 1

    async def test_real_sdk_cancellation_during_fallback_close_is_retryable(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from tests.test_providers.claude_sdk_harness import (
            FakeTransport,
            gated_scope,
            patch_sdk_entry,
        )

        transport = FakeTransport()
        transport.close_gate.clear()
        process = Mock(pid=123, returncode=None)
        monkeypatch.setattr(transport, "_process", process, raising=False)
        failure = asyncio.Event()
        spawned = asyncio.Event()
        original_connect = transport.connect
        original_close = transport.close

        async def fail_before_query() -> None:
            await original_connect()
            spawned.set()
            await failure.wait()
            raise RuntimeError("failed before publishing Query")

        async def close_and_reap() -> None:
            await original_close()
            process.returncode = 0

        monkeypatch.setattr(transport, "connect", fail_before_query)
        monkeypatch.setattr(transport, "close", close_and_reap)
        provider = ClaudeAgentSdkProvider()
        with patch_sdk_entry(transport):
            async with gated_scope() as scope:
                scope.watch(transport)
                scope.gate(failure)
                task = scope.track(asyncio.create_task(provider.list_models()))
                await spawned.wait()
                await asyncio.sleep(0.02)
                failure.set()
                await transport.close_started.wait()
                task.cancel("first")
                await asyncio.sleep(0)
                assert not task.done()
                assert transport.close_cancelled == 0
                task.cancel("second")
                transport.close_gate.set()
                with pytest.raises(asyncio.CancelledError) as exc:
                    await task
                assert exc.value.args == ("first",)
                assert process.returncode == 0
                assert transport.connect_cancelled == 0
                assert transport.close_completed == 1
                assert transport.alive is False
                assert provider.model_listing_error_hint is None
        retry_transport = FakeTransport(models=[{"value": "claude-sonnet-5-6"}])
        with patch_sdk_entry(retry_transport):
            assert await provider.list_models() == ["claude-sonnet-5-6"]
            assert retry_transport.connect_calls == 1
            assert retry_transport.close_completed == 1
            assert retry_transport.alive is False

    @pytest.mark.parametrize("cancel", [False, True], ids=["timeout", "cancel"])
    async def test_real_sdk_silent_initialize_finishes_promptly(
        self, monkeypatch: pytest.MonkeyPatch, cancel: bool
    ) -> None:
        from tests.test_providers.claude_sdk_harness import (
            FakeTransport,
            gated_scope,
            patch_sdk_entry,
        )

        monkeypatch.setattr("conductor.providers.claude_agent_sdk._MODEL_LISTING_TIMEOUT", 1)
        transport = FakeTransport(silent_initialize=True)
        with patch_sdk_entry(transport):
            async with gated_scope() as scope:
                scope.watch(transport)
                provider = ClaudeAgentSdkProvider()
                task = scope.track(asyncio.create_task(provider.list_models()))
                await transport.write_started.wait()
                assert transport.control_requests == ["initialize"]
                if cancel:
                    task.cancel()
                loop = asyncio.get_running_loop()
                started = loop.time()
                if cancel:
                    with pytest.raises(asyncio.CancelledError):
                        await asyncio.wait_for(asyncio.shield(task), 2)
                    assert provider.model_listing_error_hint is None
                else:
                    assert await asyncio.wait_for(asyncio.shield(task), 2) is None
                    assert "timed out" in (provider.model_listing_error_hint or "")
                assert loop.time() - started < 2
                assert transport.close_completed == 1
                assert transport.alive is False
                assert transport.user_messages == []

    async def test_real_sdk_cancellation_during_spawn_exits_at_query_publication(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from tests.test_providers.claude_sdk_harness import (
            FakeTransport,
            gated_scope,
            patch_sdk_entry,
        )

        monkeypatch.setattr("conductor.providers.claude_agent_sdk._MODEL_LISTING_TIMEOUT", 2)
        transport = FakeTransport(silent_initialize=True)
        transport.connect_gate.clear()
        with patch_sdk_entry(transport):
            async with gated_scope() as scope:
                scope.watch(transport)
                provider = ClaudeAgentSdkProvider()
                task = scope.track(asyncio.create_task(provider.list_models()))
                await transport.connect_started.wait()
                task.cancel()
                await asyncio.sleep(0)
                assert not task.done()
                assert transport.connect_cancelled == 0
                assert transport.close_calls == 0
                transport.connect_gate.set()
                with pytest.raises(asyncio.CancelledError):
                    await asyncio.wait_for(asyncio.shield(task), 1)
                assert transport.control_requests in ([], ["initialize"])
                assert transport.connect_cancelled == 0
                assert transport.close_completed == 1
                assert transport.alive is False
                assert provider.model_listing_error_hint is None
                assert transport.user_messages == []

    async def test_real_sdk_failed_shutdown_keeps_silent_connect_uncancellable(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import claude_agent_sdk

        from tests.test_providers.claude_sdk_harness import FakeTransport, gated_scope

        monkeypatch.setattr("conductor.providers.claude_agent_sdk._MODEL_LISTING_TIMEOUT", 0.05)
        transport = FakeTransport(
            silent_initialize=True, close_failures=[RuntimeError("first"), RuntimeError("second")]
        )
        clients: list[Any] = []

        def factory(options: Any) -> Any:
            client = claude_agent_sdk.ClaudeSDKClient(options, transport=transport)
            clients.append(client)
            return client

        monkeypatch.setattr("conductor.providers.claude_agent_sdk.ClaudeSDKClient", factory)
        async with gated_scope() as scope:
            scope.watch(transport)
            provider = ClaudeAgentSdkProvider()
            task = scope.track(asyncio.create_task(provider.list_models()))
            await transport.write_started.wait()
            await asyncio.sleep(0.15)
            assert transport.close_calls == 2
            assert transport.close_completed == 0
            assert not task.done()
            assert transport.alive is True
            assert transport.initialize_request_id is not None
            query = clients[0]._query
            query.pending_control_results[transport.initialize_request_id] = {"response": {}}
            query.pending_control_responses[transport.initialize_request_id].set()
            assert await asyncio.wait_for(asyncio.shield(task), 1) is None
            assert "cleanup failed" in (provider.model_listing_error_hint or "")
            assert transport.connect_cancelled == 0
            await transport.close()
            assert transport.close_completed == 1
            assert transport.alive is False

    async def test_auth_timeout_is_reported(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr("conductor.providers.claude_agent_sdk._MODEL_LISTING_TIMEOUT", 0.02)
        client = self._client(monkeypatch)
        provider = ClaudeAgentSdkProvider()

        async def hang(**_kwargs: object) -> ClaudeAuthStatus:
            await asyncio.Event().wait()
            raise AssertionError("unreachable")

        monkeypatch.setattr(provider, "_check_auth_readiness", hang)
        assert await provider.list_models() is None
        assert "timed out" in (provider.model_listing_error_hint or "")
        client.connect.assert_not_called()

    async def test_aliases_in_any_field_are_filtered(self, monkeypatch: pytest.MonkeyPatch) -> None:
        client = self._client(
            monkeypatch,
            {
                "models": [
                    {"id": "opusplan", "value": "opusplan"},
                    {"id": "default", "value": "default"},
                    {"id": "sonnet", "value": "claude-sonnet-5-6"},
                    {"id": "claude-not-a-model", "value": "haiku"},
                    {"id": "claude-not-a-model-5"},
                    {"resolvedModel": "opusplan", "id": "claude-opus-5-6", "value": "opus"},
                    {"resolvedModel": "claude-opus-5-6", "id": "opusplan"},
                ]
            },
        )
        provider = ClaudeAgentSdkProvider()
        assert await provider.list_models() == ["claude-sonnet-5-6", "claude-opus-5-6"]
        client.connect.assert_awaited_once_with()

    @pytest.mark.claude_auth_readiness_mocked
    async def test_auto_mode_retains_only_configured_user_tier(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            "conductor.providers.claude_agent_sdk._find_claude_cli", lambda: Path("fake-cli")
        )
        monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
        probe = AsyncMock(return_value=(b'{"loggedIn": true}', b"", 0))
        monkeypatch.setattr(
            "conductor.providers.claude_agent_sdk._run_auth_status_subprocess", probe
        )
        configurations: list[tuple[list[SettingSource], list[SettingSource]]] = [
            (["project"], []),
            (["project", "user"], ["user"]),
        ]
        for configured, expected in configurations:
            client = Mock()
            client.connect = AsyncMock()
            client.disconnect = AsyncMock()
            client.get_server_info = AsyncMock(
                return_value={"models": [{"value": "claude-sonnet-5-6"}]}
            )
            factory = Mock(return_value=client)
            monkeypatch.setattr("conductor.providers.claude_agent_sdk.ClaudeSDKClient", factory)
            provider = ClaudeAgentSdkProvider(setting_sources=configured)
            assert await provider.list_models() == ["claude-sonnet-5-6"]
            assert factory.call_args.args[0].setting_sources == expected
            client.query.assert_not_called()
        assert [call.args[3] for call in probe.await_args_list] == [(), ("user",)]

    @pytest.mark.parametrize("phase", ["connect", "info"])
    async def test_handshake_failure_and_hang_close_client(
        self, monkeypatch: pytest.MonkeyPatch, phase: str
    ) -> None:
        monkeypatch.setattr("conductor.providers.claude_agent_sdk._MODEL_LISTING_TIMEOUT", 0.02)
        for hang in (False, True):
            client = Mock()
            client._query = None

            async def fail(should_hang: bool = hang, target: Mock = client) -> None:
                if should_hang:
                    target._query = object()
                    await asyncio.Event().wait()
                else:
                    raise RuntimeError("fake-key-raw-response")

            client.connect = AsyncMock(side_effect=fail if phase == "connect" else None)
            client.get_server_info = AsyncMock(
                side_effect=fail if phase == "info" else None,
                return_value={"models": []},
            )
            client.disconnect = AsyncMock()
            if phase == "connect" and hang:
                # A fake connect without the SDK's auto-unwind needs a gate
                # released after the provider has handed ownership to disconnect.
                gate = asyncio.Event()

                async def held(target: Mock = client, release: asyncio.Event = gate) -> None:
                    target._query = object()
                    await release.wait()

                client.connect = AsyncMock(side_effect=held)
                client.disconnect = AsyncMock(side_effect=gate.set)
            monkeypatch.setattr(
                "conductor.providers.claude_agent_sdk.ClaudeSDKClient", Mock(return_value=client)
            )
            provider = ClaudeAgentSdkProvider()
            assert await provider.list_models() is None
            assert provider.model_listing_error_hint
            assert ("timed out" if hang else "failed") in provider.model_listing_error_hint
            assert "fake-key-raw-response" not in provider.model_listing_error_hint
            client.disconnect.assert_awaited_once()
            client.query.assert_not_called()

    async def test_missing_ids_and_empty_handshake_are_explained(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        for info in (None, {}, {"models": []}, {"models": [{"displayName": "missing"}]}):
            client = Mock()
            client.connect = AsyncMock()
            client.disconnect = AsyncMock()
            client.get_server_info = AsyncMock(return_value=info)
            monkeypatch.setattr(
                "conductor.providers.claude_agent_sdk.ClaudeSDKClient", Mock(return_value=client)
            )
            provider = ClaudeAgentSdkProvider()
            assert await provider.list_models() is None
            assert "model" in (provider.model_listing_error_hint or "")
            client.disconnect.assert_awaited_once()

    async def test_disconnect_without_query_cannot_discard_a_spawned_process(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        client = self._client(monkeypatch)
        transport = Mock()
        process = Mock(pid=123, returncode=None)
        transport._process = process

        async def fail() -> None:
            client._transport = transport
            raise RuntimeError("failed before publishing Query")

        async def close() -> None:
            process.returncode = 0

        client.connect.side_effect = fail
        transport.close = AsyncMock(side_effect=close)
        provider = ClaudeAgentSdkProvider()
        assert await provider.list_models() is None
        assert "handshake failed" in (provider.model_listing_error_hint or "")
        client.disconnect.assert_awaited_once()
        transport.close.assert_awaited_once()
        assert process.returncode == 0
