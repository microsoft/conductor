"""Typer subcommand group for workflow checkpoint management."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Annotated

import typer
from rich.table import Table
from rich.text import Text

from conductor.console import make_console, styled
from conductor.run_id import is_valid_run_id

console = make_console(stderr=True)
output_console = make_console()

checkpoint_app = typer.Typer(
    name="checkpoint",
    help="Inspect workflow checkpoints.",
    no_args_is_help=True,
)


def _validate_run_id(value: str | None) -> str | None:
    if value is not None and not is_valid_run_id(value):
        raise typer.BadParameter("Expected a valid, non-empty run ID.")
    return value


CheckpointRunId = Annotated[
    str | None,
    typer.Option(
        "--run-id",
        callback=_validate_run_id,
        help="Only consider checkpoints with this exact run ID.",
    ),
]


@checkpoint_app.command("list")
def list_checkpoints(
    workflow: Annotated[
        Path | None,
        typer.Argument(
            help="Path to a workflow YAML file. Filters checkpoints to this workflow only.",
        ),
    ] = None,
    run_id: CheckpointRunId = None,
    as_json: Annotated[
        bool, typer.Option("--json", help="Print checkpoint metadata as a JSON array.")
    ] = False,
) -> None:
    """List available workflow checkpoints.

    Shows each checkpoint's workflow name, timestamp, trigger (with the
    generation of a continue-as-new run after the first), the agent that
    was running or about to run, the error type (failure checkpoints only),
    and file path. Optionally filter by workflow file.

    A failure checkpoint records an interrupted step that resume re-runs. A
    periodic or continuation checkpoint is a clean boundary: nothing was in
    flight, and resume starts the recorded next step (for continuation, the
    entry point of a new generation of a continue-as-new run).

    \b
    Examples:
        conductor checkpoint list
        conductor checkpoint list workflow.yaml
        conductor checkpoint list workflow.yaml --run-id abc123 --json
    """
    _list_checkpoints_impl(workflow, run_id=run_id, as_json=as_json)


def _list_checkpoints_impl(
    workflow: Path | None, *, run_id: str | None = None, as_json: bool = False
) -> None:
    """Render checkpoint metadata as a table or JSON.

    Shared implementation behind ``conductor checkpoint list`` and the
    deprecated ``conductor checkpoints`` alias, so both stay in lockstep.
    """
    from conductor.engine.checkpoint import CheckpointManager

    # Resolve workflow path for filtering
    resolved_workflow: Path | None = None
    if workflow is not None:
        resolved_workflow = workflow.resolve()
        if not resolved_workflow.exists():
            console.print(
                styled("[bold red]Error:[/bold red] Workflow file not found: {}", workflow)
            )
            raise typer.Exit(code=1)

    checkpoint_list = CheckpointManager.list_checkpoint_metadata(resolved_workflow, run_id=run_id)

    if as_json:
        # Keep workflow state private and paths intact regardless of terminal width.
        rows = [
            {
                "workflow": cp.workflow_source.pinned_ref
                if cp.workflow_source
                else cp.workflow_path,
                "run_id": cp.run_id or None,
                "created_at": cp.created_at,
                "trigger": cp.trigger,
                "generation": cp.generation,
                "current_agent": cp.current_agent,
                "error_type": cp.failure.get("error_type"),
                "file_path": str(cp.file_path),
            }
            for cp in checkpoint_list
        ]
        print(json.dumps(rows))
        return

    if not checkpoint_list:
        if resolved_workflow:
            output_console.print(
                styled("[dim]No checkpoints found for workflow: {}[/dim]", resolved_workflow.name)
            )
        else:
            output_console.print(Text.from_markup("[dim]No checkpoints found.[/dim]"))
        return

    table = Table(title="Workflow Checkpoints", show_lines=True)
    table.add_column("Workflow", style="cyan")
    table.add_column("Timestamp", style="green")
    table.add_column("Trigger", style="magenta")
    table.add_column("Agent", style="yellow")
    table.add_column("Error Type", style="red", no_wrap=True, min_width=13)
    # File path absorbs truncation so the triage columns stay readable.
    table.add_column("File", style="dim", overflow="ellipsis")

    for cp in checkpoint_list:
        workflow_name = (
            cp.workflow_source.pinned_ref
            if cp.workflow_source is not None
            else Path(cp.workflow_path).stem
        )
        timestamp = cp.created_at
        # Generation rides in the Trigger cell so the six columns stay stable.
        trigger = f"{cp.trigger} (gen {cp.generation})" if cp.generation > 1 else cp.trigger
        # For failure checkpoints this is the failed agent; for periodic and
        # continuation checkpoints it is the step that was about to run.
        agent = cp.failure.get("agent") or "unknown"
        # Periodic checkpoints have no error; show an em dash.
        error_type = cp.failure.get("error_type") or "—"
        file_path = str(cp.file_path)

        table.add_row(Text(workflow_name), timestamp, trigger, agent, error_type, file_path)

    output_console.print(table)
    output_console.print(styled("\n[dim]Total: {} checkpoint(s)[/dim]", len(checkpoint_list)))
