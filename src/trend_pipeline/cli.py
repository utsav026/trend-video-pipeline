"""Typer CLI entrypoint."""

from __future__ import annotations

import logging
from pathlib import Path

import typer
from rich.console import Console
from rich.logging import RichHandler
from rich.table import Table

from trend_pipeline.config import get_settings, load_niche
from trend_pipeline.generation.llm_client import LLMError
from trend_pipeline.pipeline import Pipeline

app = typer.Typer(
    help="Automated trending-topic short-form video pipeline (YouTube Shorts & Instagram Reels).",
    no_args_is_help=True,
)
console = Console()

NICHE_OPT = typer.Option(Path("config/niche.yaml"), "--niche", help="Path to niche YAML config.")


def _setup_logging(verbose: bool) -> None:
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format="%(message)s",
        handlers=[RichHandler(console=console, show_path=False, rich_tracebacks=True)],
    )
    for noisy in ("httpx", "httpcore", "googleapiclient.discovery_cache"):
        logging.getLogger(noisy).setLevel(logging.WARNING)


@app.callback()
def main(verbose: bool = typer.Option(False, "--verbose", "-v", help="Debug logging.")) -> None:
    _setup_logging(verbose)


def _pipeline(niche: Path) -> Pipeline:
    if not niche.exists():
        console.print(f"[red]Niche config not found: {niche}[/red]")
        raise typer.Exit(2)
    settings = get_settings()
    return Pipeline(settings, load_niche(niche), progress=lambda m: console.log(m))


@app.command()
def discover(
    niche: Path = NICHE_OPT,
    top: int = typer.Option(5, "--top", help="How many ranked topics to show."),
) -> None:
    """Discover trending candidates, score them and print the top 5."""
    pipe = _pipeline(niche)
    try:
        result = pipe.discover(score=True)
    except LLMError as exc:
        console.print(f"[yellow]LLM scoring unavailable ({exc}); showing raw ranking.[/yellow]")
        result = pipe.discover(score=False)

    src = Table(title="Sources", show_header=True)
    src.add_column("Source")
    src.add_column("Status")
    for name, status in result.source_status.items():
        src.add_row(name, f"[red]{status}[/red]" if status.startswith("error") else status)
    console.print(src)

    table = Table(title=f"Top {top} topics — {pipe.niche.name}", show_lines=True)
    if result.scored:
        table.add_column("#", justify="right")
        table.add_column("Score", justify="right")
        table.add_column("F/V/N/C", justify="center")
        table.add_column("Topic")
        table.add_column("Angle")
        for i, t in enumerate(result.scored[:top], 1):
            table.add_row(
                str(i),
                f"[bold]{t.total_score:.0f}[/bold]",
                f"{t.freshness_score:.0f}/{t.virality_score:.0f}/"
                f"{t.niche_fit_score:.0f}/{t.fact_check_score:.0f}",
                t.title,
                t.angle,
            )
    else:
        table.add_column("#", justify="right")
        table.add_column("Source")
        table.add_column("Raw", justify="right")
        table.add_column("Topic")
        for i, c in enumerate(result.shortlisted[:top], 1):
            table.add_row(str(i), c.source, f"{c.raw_score:.0f}", c.title)
    console.print(table)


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
