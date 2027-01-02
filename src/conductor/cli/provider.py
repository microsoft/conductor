"""Explicit local provider setup."""

import typer

from conductor.console import make_console, styled

provider_app = typer.Typer(
    name="provider",
    help="Manage providers in this Conductor installation.",
    no_args_is_help=True,
)
apple_app = typer.Typer(
    name="apple",
    help="Manage Apple Foundation Models on this Mac.",
    no_args_is_help=True,
)
provider_app.add_typer(apple_app)


@apple_app.command("setup")
def setup_apple() -> None:
    """Compile and install the bundled Swift helper for Apple Foundation Models.

    Requires Apple Silicon with macOS 27+ and SDK 27+.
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
