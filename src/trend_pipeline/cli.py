"""Typer CLI entrypoint."""

from __future__ import annotations

from pathlib import Path

import typer
from rich.console import Console

app = typer.Typer(
    help="Automated trending-topic short-form video pipeline (YouTube Shorts & Instagram Reels).",
    no_args_is_help=True,
)
console = Console()

NICHE_OPT = typer.Option(Path("config/niche.yaml"), "--niche", help="Path to niche YAML config.")


@app.command()
def discover(niche: Path = NICHE_OPT) -> None:
    """Discover trending candidates, score them and print the top 5."""
    console.print("[yellow]discover: not implemented yet[/yellow]")


@app.command()
def run(
    niche: Path = NICHE_OPT,
    dry_run: bool = typer.Option(False, "--dry-run", help="Stop at READY_FOR_REVIEW."),
    auto_publish: bool = typer.Option(False, "--auto-publish", help="Bypass the staging gate."),
) -> None:
    """Run the pipeline end to end: discover, score, script, render, validate."""
    console.print("[yellow]run: not implemented yet[/yellow]")


@app.command()
def publish(
    run_id: str = typer.Option(..., "--run-id", help="Run to publish."),
    platforms: str = typer.Option("youtube,instagram", "--platforms"),
) -> None:
    """Publish a previously validated run to social platforms."""
    console.print("[yellow]publish: not implemented yet[/yellow]")


@app.command()
def serve(
    host: str = typer.Option("127.0.0.1", "--host"),
    port: int = typer.Option(8000, "--port"),
) -> None:
    """Launch the local review dashboard."""
    console.print("[yellow]serve: not implemented yet[/yellow]")


if __name__ == "__main__":
    app()
