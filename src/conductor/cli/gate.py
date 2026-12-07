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
    _gate_respond_impl(port, choice, agent, input_text, token)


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

    The current prompt's ``prompt_id`` is discovered from ``/api/gate-status``
    and echoed back even when ``agent`` is given, so the answer can only land
    on the prompt that was open. A caller that showed the prompt earlier (the
    TUI, after the operator composed text) passes the token it captured as
    ``prompt_id`` instead: re-discovering would retarget the composed answer
    to whatever prompt is open by then, and ``discover=False`` so a legacy
    prompt without a token is not rediscovered either.
    """
    base_url = f"http://127.0.0.1:{port}"

    # Resolve token: flag > CONDUCTOR_GATE_TOKEN env var > the per-run token
    # file written by WebDashboard.start() (issue #397).
    resolved_token = resolve_cli_token(port, token)

    # Discover the waiting prompt (and its staleness token) unless the caller
    # already captured the token of the prompt it displayed.
    status: dict[str, Any] = {}
    if prompt_id is None and (discover or agent is None):
        try:
            resp = httpx.get(f"{base_url}/api/gate-status", timeout=5)
            resp.raise_for_status()
            status = resp.json()
        except httpx.ConnectError:
            console.print(
                styled(
                    "[bold red]Error:[/bold red] Cannot connect to dashboard on "
                    "port {}. Is the workflow running with --web or --web-bg?",
                    port,
                )
            )
            raise typer.Exit(code=1) from None
        except (httpx.HTTPError, ValueError) as exc:
            if agent is None:
                console.print(
                    styled("[bold red]Error:[/bold red] Failed to query gate status: {}", exc)
                )
                raise typer.Exit(code=1) from None
            # An explicit --agent can still be answered without a token
            # (an untimed gate accepts that); the server decides.
            status = {}
        if status and not status.get("waiting"):
            console.print(styled("[yellow]No gate is currently waiting on port {}.[/yellow]", port))
            raise typer.Exit(code=1)
        if agent is None:
            agent = status["agent_name"]
        # Echo the staleness token back, also with --agent. A questions node
        # presents every question under one name and a loop-back reopens a
        # gate under its old name, so between this GET and the POST below the
        # run can advance -- without the token the answer would land on
        # whichever prompt is open by then. A different gate's token is not
        # borrowed; the server then refuses the mismatched agent.
        if status.get("agent_name") == agent:
            prompt_id = status.get("prompt_id")
        deadline = status.get("deadline")
        remaining = status.get("remaining_seconds")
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
