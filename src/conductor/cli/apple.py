"""Local setup for Apple Foundation Models."""

import typer

from conductor.console import make_console, styled

apple_app = typer.Typer(
    name="apple",
    help="Set up Apple Foundation Models on this Mac.",
    no_args_is_help=True,
)


@apple_app.command("build")
def build() -> None:
    """Compile and install the bundled Swift helper on Apple Silicon with macOS 27+ and SDK 27+."""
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
