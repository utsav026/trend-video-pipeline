"""Typer CLI entrypoint."""

from __future__ import annotations

import logging
from pathlib import Path

import typer
from rich.console import Console
from rich.logging import RichHandler
from rich.table import Table

from trend_pipeline.config import LANGUAGES, get_settings, load_niche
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


def _platforms(value: str) -> list[str]:
    items = [p.strip().lower() for p in value.split(",") if p.strip()]
    bad = set(items) - {"youtube", "instagram"}
    if bad:
        console.print(f"[red]Unknown platform(s): {', '.join(sorted(bad))}[/red]")
        raise typer.Exit(2)
    return items


def _print_run(record) -> None:
    table = Table(show_header=False, title=f"Run {record.run_id}")
    table.add_row("Status", f"[bold]{record.status.value}[/bold]")
    table.add_row("Topic", record.topic_title)
    if record.video_path:
        table.add_row("Video", record.video_path)
    if record.youtube_video_id:
        table.add_row("YouTube", f"https://youtube.com/shorts/{record.youtube_video_id}")
    if record.instagram_media_id:
        table.add_row("Instagram media", record.instagram_media_id)
    if record.error_message:
        table.add_row("Error", f"[red]{record.error_message}[/red]")
    console.print(table)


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
    topic_id: str | None = typer.Option(
        None, "--topic-id", help="Use an already-scored candidate instead of discovering."
    ),
    platforms: str = typer.Option("youtube,instagram", "--platforms",
                                  help="Used with --auto-publish."),
    language: str | None = typer.Option(
        None, "--language", help="Narration language: en | hinglish (default: niche config)."
    ),
) -> None:
    """Run the pipeline end to end: discover, score, script, render, validate."""
    if dry_run and auto_publish:
        console.print("[red]--dry-run and --auto-publish are mutually exclusive.[/red]")
        raise typer.Exit(2)
    if language and language not in LANGUAGES:
        console.print(f"[red]--language must be one of: {', '.join(LANGUAGES)}[/red]")
        raise typer.Exit(2)
    pipe = _pipeline(niche)
    if language:
        pipe.niche = pipe.niche.model_copy(update={"language": language})
    try:
        record = pipe.run(candidate_id=topic_id, auto_publish=auto_publish,
                          platforms=_platforms(platforms))
    except Exception as exc:
        console.print(f"[red]Run failed:[/red] {exc}")
        raise typer.Exit(1) from exc
    _print_run(record)


@app.command()
def publish(
    run_id: str = typer.Option(..., "--run-id", help="Run to publish."),
    platforms: str = typer.Option("youtube,instagram", "--platforms"),
) -> None:
    """Publish a previously validated run to social platforms."""
    from trend_pipeline.db import Database
    from trend_pipeline.publish.service import PublishError, publish_run

    settings = get_settings()
    try:
        record = publish_run(settings, Database(settings.db_path), run_id,
                             _platforms(platforms), progress=lambda m: console.log(m))
    except PublishError as exc:
        console.print(f"[red]{exc}[/red]")
        raise typer.Exit(1) from exc
    _print_run(record)
    if record.status.value != "PUBLISHED":
        raise typer.Exit(1)


@app.command("youtube-auth")
def youtube_auth() -> None:
    """Run the one-time YouTube OAuth browser flow and cache the token."""
    from trend_pipeline.publish.youtube import load_credentials

    s = get_settings()
    load_credentials(s.youtube_client_secrets_path, s.youtube_token_path, interactive=True)
    console.print(f"[green]YouTube token saved to {s.youtube_token_path}[/green]")


@app.command()
def serve(
    host: str = typer.Option("127.0.0.1", "--host"),
    port: int = typer.Option(8000, "--port"),
    niche: Path = NICHE_OPT,
) -> None:
    """Launch the local review dashboard (localhost only)."""
    import uvicorn

    from trend_pipeline.web.api import create_app

    if host not in ("127.0.0.1", "localhost", "::1"):
        console.print("[red]The dashboard has no authentication and only binds to localhost.[/red]")
        raise typer.Exit(2)
    if not niche.exists():
        console.print(f"[red]Niche config not found: {niche}[/red]")
        raise typer.Exit(2)
    app_ = create_app(get_settings(), niche.resolve())
    console.print(f"Dashboard: [bold]http://{host}:{port}[/bold]  (Ctrl+C to stop)")
    uvicorn.run(app_, host=host, port=port, log_level="warning")


if __name__ == "__main__":
    app()
