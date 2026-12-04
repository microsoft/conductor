"""Typer subcommand group for workflow registry management."""

from __future__ import annotations

from typing import Annotated

import httpx
import typer
from rich.table import Table
from rich.text import Text

from conductor.console import make_console, select_console_glyph, styled
from conductor.registry.cache import prune_temp_dirs
from conductor.registry.config import (
    RegistryEntry,
    RegistryType,
    add_registry,
    get_registry,
    load_config,
    remove_registry,
    save_config,
)
from conductor.registry.errors import RegistryError
from conductor.registry.github import list_tags, parse_github_source
from conductor.registry.index import load_index
from conductor.registry.version_resolver import sort_tags

_MAX_DISPLAY_TAGS = 5

registry_app = typer.Typer(
    name="registry",
    help="Manage workflow registries.",
    no_args_is_help=True,
)

console = make_console(stderr=True)
output_console = make_console()


@registry_app.command("list")
def list_registries(
    name: Annotated[
        str | None,
        typer.Argument(help="Registry name to list workflows from."),
    ] = None,
) -> None:
    """List configured registries, or workflows in a specific registry."""
    try:
        if name is None:
            _list_all_registries()
        else:
            _list_registry_workflows(name)
    except RegistryError as e:
        console.print(styled("[bold red]Error:[/bold red] {}", e))
        raise typer.Exit(code=1) from None


def _list_all_registries() -> None:
    """Display a table of all configured registries."""
    config = load_config()

    if not config.registries:
        output_console.print("No registries configured.")
        output_console.print(
            Text.from_markup("Run [bold]conductor registry add <name> <source>[/bold] to add one.")
        )
        return

    table = Table(title="Configured Registries")
    table.add_column("Name", style="cyan")
    table.add_column("Type", style="green")
    table.add_column("Source")
    table.add_column("Default", justify="center")

    default_marker = select_console_glyph(output_console, "✓", "OK")
    for reg_name, entry in config.registries.items():
        is_default = default_marker if config.default == reg_name else ""
        table.add_row(reg_name, entry.type.value, entry.source, is_default)

    output_console.print(table)


def _list_registry_workflows(name: str) -> None:
    """Display a table of workflows in a specific registry."""
    entry = get_registry(name)
    index = load_index(entry)

    if not index.workflows:
        output_console.print(f"No workflows found in registry '{name}'.")
        return

    table = Table(title=f"Workflows in '{name}'")
    table.add_column("Name", style="cyan")
    table.add_column("Description")

    for wf_name, info in index.workflows.items():
        table.add_row(wf_name, info.description or "-")

    output_console.print(table)

    tags_line = _format_latest_tags(entry)
    if tags_line is not None:
        output_console.print(f"\nLatest tags: {tags_line}")

    output_console.print(
        Text.from_markup("\n[dim]Use 'conductor show <workflow>' to see inputs and details.[/dim]")
    )


def _format_latest_tags(entry: RegistryEntry) -> str | None:
    """Return a formatted "Latest tags" string for a registry, or None for path registries.

    For github registries, fetches tags via the API and returns up to
    ``_MAX_DISPLAY_TAGS`` newest tags (semver-sorted). Returns
    ``"(unavailable: <reason>)"`` on a fetch failure (surfacing the
    underlying ``RegistryError`` message or the HTTP exception class name)
    and ``"(no tags)"`` if the repo has none.
    """
    if entry.type != RegistryType.github:
        return None

    try:
        owner, repo = parse_github_source(entry.source)
        tags = list_tags(owner, repo)
    except RegistryError as error:
        return f"(unavailable: {error})"
    except httpx.HTTPError as error:
        return f"(unavailable: {type(error).__name__})"

    if not tags:
        return "(no tags)"

    sorted_tags = sort_tags(tags)
    display = sorted_tags[:_MAX_DISPLAY_TAGS]
    suffix = ", ..." if len(sorted_tags) > _MAX_DISPLAY_TAGS else ""
    return ", ".join(display) + suffix


@registry_app.command()
def add(
    name: Annotated[str, typer.Argument(help="Name for the registry.")],
    source: Annotated[
        str,
        typer.Argument(help="Registry source (owner/repo for GitHub, path for local)."),
    ],
    type: Annotated[
        str | None,
        typer.Option("--type", "-t", help="Registry type: github or path."),
    ] = None,
    default: Annotated[
        bool,
        typer.Option("--default", "-d", help="Set as the default registry."),
    ] = False,
) -> None:
    """Add a new workflow registry."""
    try:
        reg_type = RegistryType(type) if type is not None else None
        add_registry(name, source, registry_type=reg_type, set_default=default)
        output_console.print(f"Registry '{name}' added ({source}).")
        if default:
            output_console.print(f"Set '{name}' as the default registry.")
    except RegistryError as e:
        console.print(styled("[bold red]Error:[/bold red] {}", e))
        raise typer.Exit(code=1) from None


@registry_app.command()
def remove(
    name: Annotated[str, typer.Argument(help="Name of the registry to remove.")],
) -> None:
    """Remove a workflow registry."""
    try:
        remove_registry(name)
        output_console.print(f"Registry '{name}' removed.")
    except RegistryError as e:
        console.print(styled("[bold red]Error:[/bold red] {}", e))
        raise typer.Exit(code=1) from None


@registry_app.command("set-default")
def set_default(
    name: Annotated[str, typer.Argument(help="Name of the registry to set as default.")],
) -> None:
    """Set the default workflow registry."""
    try:
        config = load_config()
        if name not in config.registries:
            raise RegistryError(
                f"Registry '{name}' not found",
                suggestion="Run 'conductor registry list' to see available registries.",
            )
        config.default = name
        save_config(config)
        output_console.print(f"Default registry set to '{name}'.")
    except RegistryError as e:
        console.print(styled("[bold red]Error:[/bold red] {}", e))
        raise typer.Exit(code=1) from None


@registry_app.command(
    help=(
        "Validate upstream registry indexes without removing cached workflows.\n\n"
        "Re-fetches and parses each configured registry's index without persisting "
        "it or advancing cached ref pointers; this does not prime offline resolution. "
        "For GitHub, resolves the default branch through the GitHub API and fetches "
        "a commit-SHA URL to avoid stale mutable-ref responses. Cached "
        "workflow snapshots are kept, so runs already using them are unaffected; "
        "the next online run of a branch or 'latest' reference resolves the "
        "newest commit and caches it alongside the older snapshots. Also removes "
        "'.tmp-*' staging directories left behind by interrupted fetches."
    ),
)
def update(
    name: Annotated[
        str | None,
        typer.Argument(help="Registry to update (all if omitted)."),
    ] = None,
) -> None:
    """Re-fetch and validate indexes without persisting them or advancing ref pointers.

    Cached snapshots are immutable per commit SHA and may belong to active
    or resumable runs, so they are retained; later online fetches resolve
    floating refs to the current commit on their own. Only orphaned
    staging directories are pruned (see
    :func:`~conductor.registry.cache.prune_temp_dirs`).
    """
    try:
        config = load_config()

        if name is not None:
            if name not in config.registries:
                raise RegistryError(
                    f"Registry '{name}' not found",
                    suggestion="Run 'conductor registry list' to see available registries.",
                )
            entries = {name: config.registries[name]}
        else:
            if not config.registries:
                output_console.print("No registries configured.")
                return
            entries = config.registries
        pruned = prune_temp_dirs(name)
        if pruned > 0:
            output_console.print(f"Pruned {pruned} stale .tmp-* directories.")
        for reg_name, entry in entries.items():
            load_index(entry)
            output_console.print(
                f"Registry '{reg_name}' index re-fetched and validated "
                "(not persisted; cached ref pointers unchanged)."
            )
    except RegistryError as e:
        console.print(styled("[bold red]Error:[/bold red] {}", e))
        raise typer.Exit(code=1) from None


@registry_app.command()
def show(
    name: Annotated[
        str,
        typer.Argument(help="Registry name."),
    ],
) -> None:
    """Show details and workflows for a configured registry."""
    try:
        entry = get_registry(name)
        _show_registry(name, entry)
    except RegistryError as e:
        console.print(styled("[bold red]Error:[/bold red] {}", e))
        raise typer.Exit(code=1) from None


def _show_registry(name: str, entry: RegistryEntry) -> None:
    """Show a registry's details and its workflows."""
    output_console.print(styled("[bold]Registry:[/bold]  {}", name))
    output_console.print(styled("[bold]Type:[/bold]      {}", entry.type.value))
    output_console.print(styled("[bold]Source:[/bold]    {}", entry.source))
    output_console.print()

    index = load_index(entry)
    if not index.workflows:
        output_console.print("No workflows found.")
        return

    table = Table(title="Workflows")
    table.add_column("Name", style="cyan")
    table.add_column("Description")

    for wf_name, info in index.workflows.items():
        table.add_row(wf_name, info.description or "-")

    output_console.print(table)

    tags_line = _format_latest_tags(entry)
    if tags_line is not None:
        output_console.print(f"\nLatest tags: {tags_line}")

    output_console.print(
        Text.from_markup("\n[dim]Use 'conductor show <workflow>' to see inputs and details.[/dim]")
    )
