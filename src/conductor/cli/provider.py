"""Explicit local provider setup."""

from typing import Annotated, Literal

import typer

from conductor.console import make_console, styled

provider_app = typer.Typer(
    name="provider",
    help="Set up providers in this Conductor installation.",
    no_args_is_help=True,
)


@provider_app.command("setup")
def setup(
    provider: Annotated[Literal["apple"], typer.Argument(help="Provider to set up.")],
) -> None:
    """Set up Apple Foundation Models by compiling the bundled Swift helper.

    Run `conductor provider setup apple` on Apple Silicon with macOS 27+ and SDK 27+.
    """
    import subprocess

    from conductor.exceptions import ProviderError
    from conductor.providers._apple.build import install

    console = make_console(stderr=True)
    try:
        path = install()
    except (ProviderError, OSError, RuntimeError, subprocess.SubprocessError) as exc:
        console.print(styled("[bold red]Apple helper build failed:[/bold red] {}", exc))
        raise typer.Exit(code=1) from None
    console.print(styled("[green]Installed[/green] {}", path))
    console.print("Run conductor doctor --provider apple --check to verify readiness.")
