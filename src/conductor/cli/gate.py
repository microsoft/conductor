"""Typer subcommand group for interacting with human gates."""

from __future__ import annotations

from typing import Annotated, Any

import httpx
import typer
from rich.text import Text

from conductor.console import make_console, styled
from conductor.web.auth import resolve_cli_token

console = make_console(stderr=True)

gate_app = typer.Typer(
    name="gate",
    help="Interact with human gates in running workflows.",
    no_args_is_help=True,
)


@gate_app.command("respond")
def respond(
    port: Annotated[
        int,
        typer.Option(
            "--port",
            "-p",
            help="Dashboard port of the running workflow.",
        ),
    ],
    choice: Annotated[
        str,
        typer.Option(
            "--choice",
            "-c",
            help="Selected gate option value.",
        ),
    ],
    agent: Annotated[
        str | None,
        typer.Option(
            "--agent",
            "-a",
            help="Gate agent name (auto-discovered via /api/gate-status if omitted).",
        ),
    ] = None,
    input_text: Annotated[
        str | None,
        typer.Option(
            "--input",
            help="Additional input text for the gate response.",
        ),
    ] = None,
    prompt_id: Annotated[
        str | None,
        typer.Option(
            "--prompt-id",
            help="Exact presentation token when multiple gates are open.",
        ),
    ] = None,
    token: Annotated[
        str | None,
        typer.Option(
            "--token",
            help="Auth token (also reads from CONDUCTOR_GATE_TOKEN env var).",
        ),
    ] = None,
) -> None:
    """Resolve a parked human gate from the command line.

    Sends a gate response to a running workflow's web dashboard via HTTP.
    Use this when the dashboard UI is unreachable (e.g. SSH session).

    A gate with a timeout accepts only a complete response (choice plus any
    requested --input) received before its deadline; there is no way to
    extend the deadline.

    \b
    Examples:
        conductor gate respond --port 8080 --choice approve
        conductor gate respond -p 8080 -c reject --agent review-gate
        conductor gate respond -p 8080 -c approve --token secret123
        conductor gate respond -p 8080 -c approve --input "Looks good"
    """
    _gate_respond_impl(port, choice, agent, input_text, token, prompt_id=prompt_id)


def _gate_respond_impl(
    port: int,
    choice: str,
    agent: str | None,
    input_text: str | None,
    token: str | None,
    *,
    prompt_id: str | None = None,
    discover: bool = True,
) -> None:
    """Send a gate response to a running dashboard over HTTP.

    Shared implementation behind ``conductor gate respond`` and the
    deprecated ``conductor gate-respond`` alias, so both stay in lockstep.

    Also consumed directly by the Fleet Manager TUI's gate-resolve action
    (D4, Fleet Manager E13-T2) -- see
    ``conductor.fleet.tui.actions.resolve_gate`` -- so this function must
    not be narrowed to assume a CLI-only caller. It is unchanged for that
    reuse: still synchronous, still makes blocking ``httpx`` calls (5s/10s
    timeouts), still writes every message to the module-level ``console``
    below, and still raises ``typer.Exit`` on every failure path. The TUI
    caller is responsible for running it off the UI thread (a Textual
    worker), temporarily redirecting ``console`` to capture its output
    instead of the real terminal, and translating a raised ``typer.Exit``
    into an in-UI result rather than letting it propagate.

    When the server reports multiple prompts, ``agent`` or ``prompt_id`` must
    select exactly one. A caller that showed a prompt earlier (the TUI, after
    the operator composed text) passes the captured ``prompt_id`` and
    ``discover=False``; otherwise a newer prompt could receive that answer.
    """
    base_url = f"http://127.0.0.1:{port}"

    # Resolve token: flag > CONDUCTOR_GATE_TOKEN env var > the per-run token
    # file written by WebDashboard.start() (issue #397).
    resolved_token = resolve_cli_token(port, token)

    # Discover the waiting prompt (and its staleness token) unless the caller
    # already captured the token of the prompt it displayed.
    status: dict[str, Any] = {}
    if discover or agent is None:
        try:
            resp = httpx.get(f"{base_url}/api/gate-status", timeout=5)
            resp.raise_for_status()
            status = resp.json()
        except httpx.ConnectError as exc:
            console.print(
                styled(
                    "[bold red]Error:[/bold red] Cannot connect to dashboard on "
                    "port {}: {}. Check the workflow is running with --web or --web-bg "
                    "and retry; no response was sent.",
                    port,
                    exc,
                )
            )
            raise typer.Exit(code=1) from None
        except (httpx.HTTPError, ValueError) as exc:
            console.print(
                styled("[bold red]Error:[/bold red] Failed to query gate status: {}", exc)
            )
            console.print("Retry when gate status is available; no response was sent.")
            raise typer.Exit(code=1) from None
        if status and not status.get("waiting"):
            console.print(styled("[yellow]No gate is currently waiting on port {}.[/yellow]", port))
            raise typer.Exit(code=1)
        gates = _open_gates_from_status(status)
        selected, match_count = _select_status_gate(
            gates,
            agent=agent,
            prompt_id=prompt_id,
            legacy=not isinstance(status.get("gates"), list),
        )
        if selected is None:
            _print_gate_selection_error(gates, ambiguous=match_count > 1)
            raise typer.Exit(code=1)
        if agent is None:
            agent = selected.get("agent_name")
        if prompt_id is None and selected.get("agent_name") == agent:
            selected_prompt_id = selected.get("prompt_id")
            if isinstance(selected_prompt_id, str):
                prompt_id = selected_prompt_id
        deadline = selected.get("deadline")
        remaining = selected.get("remaining_seconds")
        if isinstance(deadline, (int, float)) and isinstance(remaining, (int, float)):
            console.print(
                styled(
                    "[dim]Gate '{}' times out in {}s; only a complete response "
                    "received before then counts.[/dim]",
                    agent,
                    int(remaining),
                )
            )
    # Build request body
    body: dict[str, Any] = {
        "agent_name": agent,
        "selected_value": choice,
    }
    if prompt_id is not None:
        body["prompt_id"] = prompt_id
    if input_text is not None:
        # Must be a mapping: the engine discards a bare string. The server
        # resolves the field name from the selected choice's `prompt_for`.
        body["additional_input"] = input_text

    # Send the token in the Authorization header (not the body) so it is not
    # captured in request-body logs and is compared in constant time server-side.
    headers: dict[str, str] = {}
    if resolved_token is not None:
        headers["Authorization"] = f"Bearer {resolved_token}"

    # Send gate response
    try:
        resp = httpx.post(f"{base_url}/api/gate-respond", json=body, headers=headers, timeout=10)
    except httpx.ConnectError:
        console.print(
            styled(
                "[bold red]Error:[/bold red] Cannot connect to dashboard on "
                "port {}. Is the workflow running with --web or --web-bg?",
                port,
            )
        )
        raise typer.Exit(code=1) from None
    except httpx.HTTPError as exc:
        console.print(styled("[bold red]Error:[/bold red] Request failed: {}", exc))
        raise typer.Exit(code=1) from None

    if resp.status_code == 403:
        console.print(
            Text.from_markup(
                "[bold red]Error:[/bold red] Authentication failed. "
                "Provide a valid token with --token, CONDUCTOR_GATE_TOKEN env var, "
                "or the auto-discovered token file in ~/.conductor/runs/."
            )
        )
        raise typer.Exit(code=1)
    if resp.status_code == 409:
        detail = resp.json().get("error", "Gate is not waiting for this response")
        console.print(styled("[bold red]Error:[/bold red] {}", detail))
        console.print(
            Text.from_markup(
                "[dim]The response was not applied: the gate already resolved, moved to "
                "another prompt, or passed its deadline. A timed gate counts only a "
                "complete response received before the deadline; it cannot be extended.[/dim]"
            )
        )
        raise typer.Exit(code=1)
    if resp.status_code == 422:
        detail = resp.json().get("error", "Validation error")
        console.print(styled("[bold red]Error:[/bold red] {}", detail))
        raise typer.Exit(code=1)
    if resp.status_code != 200:
        console.print(
            styled(
                "[bold red]Error:[/bold red] Unexpected response ({}): {}",
                resp.status_code,
                resp.text,
            )
        )
        raise typer.Exit(code=1)

    console.print(
        styled(
            "[green]Gate resolved:[/green] agent=[cyan]{}[/cyan] choice=[cyan]{}[/cyan]",
            agent,
            choice,
        )
    )


def _open_gates_from_status(status: dict[str, Any]) -> list[dict[str, Any]]:
    """Return open gates, accepting the pre-multi-gate status shape."""
    gates = status.get("gates")
    if isinstance(gates, list):
        return [gate for gate in gates if isinstance(gate, dict)]
    if status.get("waiting"):
        return [
            {
                key: status.get(key)
                for key in (
                    "agent_name",
                    "prompt_id",
                    "step_type",
                    "timed",
                    "activation_id",
                    "deadline",
                    "remaining_seconds",
                    "timeout",
                )
                if key in status
            }
        ]
    return []


def _select_status_gate(
    gates: list[dict[str, Any]], *, agent: str | None, prompt_id: str | None, legacy: bool = False
) -> tuple[dict[str, Any] | None, int]:
    """Return an exact status entry and the number of matching open gates."""
    if len(gates) == 1 and legacy:
        # A lone gate can still be discovered without selectors. Preserve
        # legacy wrong-agent reporting, but never retarget an explicit token.
        if prompt_id is None:
            return gates[0], 1
        gate = gates[0]
        if gate.get("prompt_id") == prompt_id and (
            agent is None or gate.get("agent_name") == agent
        ):
            return gate, 1
        return None, 0

    matches = gates
    if prompt_id is not None:
        matches = [gate for gate in matches if gate.get("prompt_id") == prompt_id]
    if agent is not None:
        matches = [gate for gate in matches if gate.get("agent_name") == agent]
    return (matches[0], len(matches)) if len(matches) == 1 else (None, len(matches))


def _print_gate_selection_error(gates: list[dict[str, Any]], *, ambiguous: bool) -> None:
    """List open gates without routing the user's answer to any of them."""
    if ambiguous:
        console.print(
            Text.from_markup(
                "[bold red]Error:[/bold red] Gate selection is ambiguous; "
                "supply --agent or --prompt-id. No response was sent."
            )
        )
    else:
        console.print(
            Text.from_markup(
                "[bold red]Error:[/bold red] No open gate matches the supplied "
                "--agent or --prompt-id. No response was sent."
            )
        )
    for gate in gates:
        raw_path = gate.get("subworkflow_path")
        path = (
            "/".join(str(part) for part in raw_path)
            if isinstance(raw_path, list)
            and all(isinstance(part, str) for part in raw_path)
            and raw_path
            else "<root>"
        )
        console.print(
            styled(
                "path={} agent={} prompt_id={}",
                path,
                gate.get("agent_name"),
                gate.get("prompt_id"),
            )
        )
