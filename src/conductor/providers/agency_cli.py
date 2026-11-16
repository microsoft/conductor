"""Agency local prompt execution with configurable unattended permissions."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shutil
import subprocess
import tempfile
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager, suppress
from copy import deepcopy
from pathlib import Path
from typing import Any, BinaryIO, ClassVar
from uuid import uuid4

import psutil
from pydantic import ValidationError

from conductor.config.loader import ENV_VAR_PATTERN
from conductor.config.schema import AgencyCLISettings, AgentDef, MCPServerDef
from conductor.exceptions import ProviderError
from conductor.execution.types import ManagedWorkspaceContext
from conductor.providers._agency import (
    AGENCY_CAPABILITIES,
    agency_output,
    agency_prompt,
    checked_timeout,
    reject_unsupported_agent,
    session_timeout,
)
from conductor.providers.base import AgentOutput, AgentProvider, EventCallback
from conductor.providers.capabilities import ProviderCapabilities
from conductor.providers.copilot import copilot_tool_allowlist

logger = logging.getLogger(__name__)


@contextmanager
def _mcp_config_file(servers: dict[str, Any]) -> Iterator[Path | None]:
    """Keep resolved credentials off argv and remove them after process cleanup."""
    if not servers:
        yield None
        return
    path: Path | None = None
    try:
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                prefix="conductor-agency-mcp-",
                suffix=".json",
                delete=False,
            ) as handle:
                path = Path(handle.name).resolve()
                json.dump({"mcpServers": servers}, handle, ensure_ascii=True)
        except (OSError, TypeError, ValueError):
            raise ProviderError(
                "Cannot write Agency CLI MCP configuration", is_retryable=False
            ) from None
        yield path
    finally:
        if path is not None:
            try:
                path.unlink(missing_ok=True)
            except OSError:
                logger.warning("Cannot remove private Agency CLI MCP configuration: %s", path)


class AgencyCLIProvider(AgentProvider):
    """Run one local Agency Copilot call per Conductor agent step."""

    CAPABILITIES: ClassVar[ProviderCapabilities] = AGENCY_CAPABILITIES.model_copy(
        update={
            "mcp_tools": True,
            "workflow_tools_passthrough": True,
            "working_dir": True,
            "concurrent_safe": True,
        }
    )

    def __init__(
        self,
        settings: AgencyCLISettings | None = None,
        *,
        mcp_servers: dict[str, Any] | None = None,
        default_model: str | None = None,
        timeout: float | None = None,
        max_session_seconds: float | None = None,
    ) -> None:
        try:
            self._settings = (
                AgencyCLISettings.model_validate(settings.model_dump())
                if settings is not None
                else AgencyCLISettings()
            )
        except ValidationError:
            raise ProviderError("Invalid Agency CLI startup settings", is_retryable=False) from None
        self._mcp_servers = deepcopy(mcp_servers or {})
        self._model = default_model
        self._timeout = checked_timeout(timeout, 3600.0) if timeout is not None else None
        self._max_session_seconds = checked_timeout(max_session_seconds, 3600.0)
        self._processes: set[asyncio.subprocess.Process] = set()
        self._closed = False

    async def validate_connection(self) -> bool:
        """Check executable availability without starting a paid agent call."""
        return shutil.which(self._settings.command) is not None

    async def execute(
        self,
        agent: AgentDef,
        context: dict[str, Any],
        rendered_prompt: str,
        *,
        tools: list[str] | None = None,
        interrupt_signal: asyncio.Event | None = None,
        event_callback: EventCallback | None = None,
        skill_directories: list[str] | None = None,
        custom_agents: list[dict[str, Any]] | None = None,
        extra_mcp_servers: dict[str, Any] | None = None,
        continuation_state: object | None = None,
        suppress_mcp_servers: bool = False,
        managed_workspace: ManagedWorkspaceContext | None = None,
    ) -> AgentOutput:
        """Execute one local prompt.

        Workflow MCP configuration is invocation-scoped. ``continuation_state`` is ignored.
        Non-None ``managed_workspace`` contexts are refused before process startup.
        """
        if managed_workspace is not None:
            raise ProviderError(
                "agency-cli does not support managed local workspaces",
                provider_name="agency-cli",
                is_retryable=False,
            )
        del continuation_state
        reject_unsupported_agent(
            agent,
            remote=False,
            tools=tools,
            custom_agents=custom_agents,
            extra_mcp_servers=None if suppress_mcp_servers else extra_mcp_servers,
        )
        if self._closed:
            raise ProviderError("Agency CLI provider is closed", is_retryable=False)
        available_tools = tools if tools is not None else (agent.tools or [])
        if any(
            not tool or tool.startswith("-") or any(c in tool for c in "*?")
            for tool in available_tools
        ):
            raise ProviderError(
                "Agency CLI requires exact, nonempty tool names, not wildcard grants",
                is_retryable=False,
            )
        available_tools = (
            copilot_tool_allowlist(available_tools, available_tools, self._mcp_servers) or []
        )
        servers = {} if suppress_mcp_servers else self._servers_for_cwd(agent.working_dir)
        argv = [
            self._settings.command,
            "copilot",
        ]
        for flag, value in (
            ("--agent", self._settings.agent),
            ("--profile", self._settings.profile),
        ):
            if value is not None:
                argv.append(f"{flag}={value}")
        for plugin in self._settings.plugins:
            argv.append(f"--plugin={plugin}")
        if suppress_mcp_servers:
            argv.append("--no-default-mcps")
        # Agency's own --prompt injects autopilot even when the workflow disables it.
        argv.extend(
            [
                "--",
                f"--prompt={agency_prompt(agent, rendered_prompt)}",
                "--output-format=json",
                "--available-tools",
                *available_tools,
                "--stream",
                "off",
            ]
        )
        if self._settings.autopilot is not None:
            argv.append("--autopilot" if self._settings.autopilot else "--mode=interactive")
        if self._settings.allow_all:
            argv.append("--allow-all")
        if self._settings.max_autopilot_continues is not None:
            argv.append(f"--max-autopilot-continues={self._settings.max_autopilot_continues}")
        if self._settings.max_ai_credits is not None:
            argv.append(f"--max-ai-credits={self._settings.max_ai_credits}")
        argv.extend(self._settings.copilot_args)
        if suppress_mcp_servers:
            argv.append("--disable-builtin-mcps")
            for name in sorted(self._mcp_servers.keys() | (extra_mcp_servers or {}).keys()):
                argv.append(f"--disable-mcp-server={name}")
        model = agent.model or self._model
        if model is not None:
            argv.append(f"--model={model}")
        with _mcp_config_file(servers) as config_path:
            if config_path is not None:
                argv.extend(["--additional-mcp-config", f"@{config_path}"])
            return await self._execute_process(agent, argv, model, event_callback)

    def _servers_for_cwd(self, working_dir: str | None) -> dict[str, Any]:
        servers: dict[str, Any] = {}
        for name, config in self._mcp_servers.items():
            if not isinstance(name, str) or not name.strip() or not isinstance(config, dict):
                raise ProviderError(
                    "Invalid Agency CLI MCP server configuration", is_retryable=False
                )
            try:
                server = MCPServerDef.model_validate(config, strict=True)
            except ValidationError:
                raise ProviderError(
                    "Invalid Agency CLI MCP server configuration", is_retryable=False
                ) from None
            fields = {"type", "tools", "timeout"}
            fields |= {"command", "args", "env"} if server.type == "stdio" else {"url", "headers"}
            if config.keys() - fields:
                raise ProviderError(
                    "Agency CLI MCP configuration contains unsupported fields",
                    is_retryable=False,
                )
            servers[name] = server.model_dump(include=fields, exclude_none=True)
            if server.type == "stdio":
                servers[name]["cwd"] = str(
                    Path(working_dir).resolve() if working_dir else Path.cwd()
                )
        return servers

    def _output_captures(self, agent: AgentDef, stack: ExitStack) -> tuple[BinaryIO, BinaryIO]:
        """Open private captures; configured files survive every execution outcome."""
        configured = self._settings.log_dir
        if configured is None:
            try:
                return (
                    stack.enter_context(tempfile.TemporaryFile()),
                    stack.enter_context(tempfile.TemporaryFile()),
                )
            except OSError as exc:
                raise ProviderError(
                    f"Cannot capture Agency CLI output ({type(exc).__name__})",
                    suggestion=(
                        "Check permissions and free space for private temporary output files."
                    ),
                    is_retryable=False,
                ) from None

        def expand(match: re.Match[str]) -> str:
            name, default = match.groups()
            value = os.environ.get(name, default)
            if value is None or not value.strip():
                raise ProviderError(
                    f"Agency CLI log_dir environment variable '{name}' is missing or empty",
                    is_retryable=False,
                )
            return value

        # Checkpoint deserialization bypasses YAML expansion. Resolve on every call,
        # including retries, rather than freezing the execution environment in __init__.
        for _ in range(10):
            if not ENV_VAR_PATTERN.search(configured):
                break
            configured = ENV_VAR_PATTERN.sub(expand, configured)
        if "${" in configured or not configured.strip():
            raise ProviderError(
                "Agency CLI log_dir contains an invalid or recursive environment reference",
                is_retryable=False,
            )
        try:
            directory = Path(configured).resolve()
            directory.mkdir(parents=True, exist_ok=True)
            safe_name = re.sub(r"[^A-Za-z0-9_-]", "_", agent.name)[:64] or "agent"
            stem = f"{safe_name}-{uuid4().hex}"
            stdout_path = directory / f"{stem}.stdout.log"
            stderr_path = directory / f"{stem}.stderr.log"

            def private_opener(path: str, flags: int) -> int:
                return os.open(path, flags, 0o600)

            stdout = stack.enter_context(
                open(stdout_path, "x+b", buffering=0, opener=private_opener)  # noqa: SIM115
            )
            logger.warning("Agency CLI stdout capture: %s", stdout_path)
            stderr = stack.enter_context(
                open(stderr_path, "x+b", buffering=0, opener=private_opener)  # noqa: SIM115
            )
            logger.warning("Agency CLI stderr capture: %s", stderr_path)
            return stdout, stderr
        except (OSError, ValueError) as exc:
            raise ProviderError(
                f"Cannot create Agency CLI log_dir captures ({type(exc).__name__})",
                suggestion=(
                    "Check agency_cli.log_dir is a valid writable directory with free space."
                ),
                is_retryable=False,
            ) from None

    async def _execute_process(
        self,
        agent: AgentDef,
        argv: list[str],
        model: str | None,
        event_callback: EventCallback | None,
    ) -> AgentOutput:
        stdin_prompt: bytes | None = None
        if os.name == "nt" and len(subprocess.list2cmdline(argv).encode("utf-16-le")) >= 65534:
            prompt_args = [arg for arg in argv if arg.startswith("--prompt=")]
            if len(prompt_args) != 1:
                raise ProviderError(
                    "Agency CLI oversized request has no unique prompt", is_retryable=False
                )
            stdin_prompt = prompt_args[0].removeprefix("--prompt=").encode("utf-8")
            argv = [arg for arg in argv if not arg.startswith("--prompt=")]
        if os.name == "nt" and len(subprocess.list2cmdline(argv).encode("utf-16-le")) >= 65534:
            raise ProviderError(
                "Agency CLI startup arguments exceed the Windows command-line limit",
                suggestion="Reduce workflow startup arguments or use agency-api.",
                is_retryable=False,
            )
        limit = session_timeout(agent, self._max_session_seconds)
        if self._timeout is not None:
            limit = min(limit, self._timeout)
        if event_callback:
            event_callback("agent_turn_start", {"turn": "awaiting_model"})
        # Native helpers can inherit pipe writers beyond Agency's exit on Windows.
        with ExitStack() as captures:
            stdout_file, stderr_file = self._output_captures(agent, captures)
            # Agency otherwise resumes the parent session instead of starting a new call.
            child_env = os.environ.copy()
            child_env.pop("AGENCY_SESSION_ID", None)
            try:
                process = await asyncio.create_subprocess_exec(
                    *argv,
                    cwd=agent.working_dir,
                    env=child_env,
                    stdin=asyncio.subprocess.PIPE
                    if stdin_prompt is not None
                    else asyncio.subprocess.DEVNULL,
                    stdout=stdout_file,
                    stderr=stderr_file,
                )
            except OSError as exc:
                raise ProviderError(
                    f"Cannot start Agency CLI ({type(exc).__name__})",
                    suggestion="Check agency_cli.command, working_dir and executable permissions.",
                    is_retryable=False,
                ) from None
            self._processes.add(process)
            try:
                if self._closed:
                    raise ProviderError(
                        "Agency CLI provider closed during launch", is_retryable=False
                    )
                try:
                    async with asyncio.timeout(limit):
                        if stdin_prompt is None:
                            await process.wait()
                        else:
                            await process.communicate(stdin_prompt)
                except TimeoutError:
                    raise ProviderError(
                        "Agency CLI execution exceeded its time limit", is_retryable=False
                    ) from None
                if process.returncode != 0:
                    stderr_file.seek(0)
                    if b"Invalid value for --max-ai-credits:" in stderr_file.read():
                        raise ProviderError(
                            "Agency CLI rejected max_ai_credits",
                            suggestion=(
                                "Check the installed Copilot CLI's minimum AI-credit budget; "
                                "the configured value is never increased automatically."
                            ),
                            is_retryable=False,
                        )
                    raise ProviderError(
                        f"Agency CLI exited with code {process.returncode}",
                        suggestion=(
                            "Check Agency authentication, configuration and permission prompts."
                        ),
                        is_retryable=False,
                    )
                stdout_file.seek(0)
                try:
                    raw_response = stdout_file.read().decode("utf-8-sig", errors="strict")
                except UnicodeDecodeError:
                    raise ProviderError(
                        "Agency CLI returned invalid UTF-8 output", is_retryable=False
                    ) from None
                text = self._final_text(raw_response)
                output = agency_output(agent, text, raw_response=raw_response)
                output.model = model
                if event_callback:
                    event_callback("agent_message", {"content": text})
                return output
            finally:
                await self._stop(process)
                self._processes.discard(process)

    @staticmethod
    def _final_text(raw_response: str) -> str:
        """Read confirmed native output, never reasoning or arbitrary tool results."""
        text = ""
        completed = False
        for line in raw_response.split("\n"):
            if not line.strip():
                continue
            if completed:
                raise ProviderError(
                    "Agency CLI returned output after the final result", is_retryable=False
                )
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                raise ProviderError(
                    "Agency CLI returned invalid JSONL", is_retryable=False
                ) from None
            if not isinstance(event, dict) or not isinstance(event.get("type"), str):
                raise ProviderError(
                    "Agency CLI returned an invalid JSONL event", is_retryable=False
                )
            event_type = event["type"]
            if event_type == "result":
                if type(event.get("exitCode")) is not int or event["exitCode"] != 0:
                    raise ProviderError(
                        "Agency CLI returned an unsuccessful final result", is_retryable=False
                    )
                completed = True
            elif event_type == "assistant.message":
                data = event.get("data")
                if not isinstance(data, dict):
                    raise ProviderError(
                        "Agency CLI returned an invalid assistant event", is_retryable=False
                    )
                content = data.get("content", "")
                if not isinstance(content, str):
                    raise ProviderError(
                        "Agency CLI returned invalid assistant text", is_retryable=False
                    )
                text = content
            elif event_type == "session.task_complete":
                data = event.get("data")
                if not isinstance(data, dict) or data.get("success") is not True:
                    raise ProviderError(
                        "Agency CLI reported unsuccessful task completion", is_retryable=False
                    )
                summary = data.get("summary")
                if not isinstance(summary, str) or not summary.strip():
                    raise ProviderError(
                        "Agency CLI returned an invalid task completion summary", is_retryable=False
                    )
                text = summary
        if not completed:
            raise ProviderError("Agency CLI output is missing final result", is_retryable=False)
        return text

    @staticmethod
    async def _stop(process: asyncio.subprocess.Process) -> None:
        if process.returncode is None:
            denied: list[int] = []
            try:
                parent = psutil.Process(process.pid)
                children = parent.children(recursive=True)
                for child in reversed(children):
                    try:
                        with suppress(psutil.NoSuchProcess):
                            child.kill()
                    except psutil.AccessDenied:
                        denied.append(child.pid)
            except psutil.NoSuchProcess:
                pass
            except psutil.AccessDenied:
                denied.append(process.pid)
            finally:
                try:
                    process.kill()
                except ProcessLookupError:
                    pass
                except OSError:
                    raise ProviderError(
                        f"Cannot terminate owned Agency CLI process {process.pid}",
                        is_retryable=False,
                    ) from None
            await process.wait()
            if denied:
                raise ProviderError(
                    f"Agency CLI process-tree cleanup denied for PIDs: {denied}",
                    suggestion="Inspect the remaining child processes and their permissions.",
                    is_retryable=False,
                )

    async def close(self) -> None:
        self._closed = True
        await asyncio.gather(*(self._stop(process) for process in tuple(self._processes)))
