"""SQLite schema and CRUD helpers.

Each helper opens its own short-lived connection so the CLI, the background run
threads and the FastAPI dashboard can share one database file safely (WAL mode).
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from trend_pipeline.models import (
    PipelineStatus,
    RunRecord,
    ScoredTopic,
    TrendCandidate,
    VideoScript,
)

SCHEMA = """
CREATE TABLE IF NOT EXISTS candidates (
    id            TEXT PRIMARY KEY,
    source        TEXT NOT NULL,
    title         TEXT NOT NULL,
    norm_title    TEXT NOT NULL,
    url           TEXT NOT NULL,
    summary       TEXT NOT NULL DEFAULT '',
    published_at  TEXT NOT NULL,
    raw_score     REAL NOT NULL DEFAULT 0,
    discovered_at TEXT NOT NULL,
    total_score   REAL,
    score_json    TEXT,
    scored_at     TEXT,
    selected_at   TEXT              -- set when the topic becomes "active" (chosen for a run)
);
CREATE INDEX IF NOT EXISTS idx_candidates_discovered ON candidates(discovered_at);
CREATE INDEX IF NOT EXISTS idx_candidates_selected ON candidates(selected_at);

CREATE TABLE IF NOT EXISTS runs (
    run_id             TEXT PRIMARY KEY,
    topic_hash         TEXT NOT NULL,
    topic_title        TEXT NOT NULL,
    status             TEXT NOT NULL,
    video_path         TEXT,
    youtube_video_id   TEXT,
    instagram_media_id TEXT,
    error_message      TEXT,
    progress           TEXT NOT NULL DEFAULT '',
    created_at         TEXT NOT NULL,
    updated_at         TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_runs_created ON runs(created_at);
"""

DEDUP_WINDOW = timedelta(days=14)


def _now() -> str:
    return datetime.now(UTC).isoformat()


class Database:
    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.init()

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.path, timeout=30)
        conn.row_factory = sqlite3.Row
        try:
            yield conn
            conn.commit()
        finally:
            conn.close()

    def init(self) -> None:
        with self.connect() as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.executescript(SCHEMA)

    # ------------------------------------------------------------------ candidates

    def upsert_candidates(self, candidates: list[TrendCandidate], norm: dict[str, str]) -> int:
        """Insert new candidates (existing ids are kept untouched). Returns rows inserted."""
        rows = [
            (
                c.id,
                c.source,
                c.title,
                norm[c.id],
                str(c.url),
                c.summary,
                c.published_at.isoformat(),
                c.raw_score,
                _now(),
            )
            for c in candidates
        ]
        with self.connect() as conn:
            before = conn.total_changes
            conn.executemany(
                """INSERT OR IGNORE INTO candidates
                   (id, source, title, norm_title, url, summary, published_at, raw_score,
                    discovered_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                rows,
            )
            return conn.total_changes - before

    def save_scores(self, scores: list[ScoredTopic]) -> None:
        with self.connect() as conn:
            conn.executemany(
                "UPDATE candidates SET total_score=?, score_json=?, scored_at=? WHERE id=?",
                [(s.total_score, s.model_dump_json(), _now(), s.candidate_id) for s in scores],
            )

    def mark_selected(self, candidate_id: str) -> None:
        with self.connect() as conn:
            conn.execute("UPDATE candidates SET selected_at=? WHERE id=?", (_now(), candidate_id))

    def get_candidate(self, candidate_id: str) -> TrendCandidate | None:
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM candidates WHERE id=?", (candidate_id,)).fetchone()
        return _row_to_candidate(row) if row else None

    def get_score(self, candidate_id: str) -> ScoredTopic | None:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT score_json FROM candidates WHERE id=?", (candidate_id,)
            ).fetchone()
        if not row or not row["score_json"]:
            return None
        return ScoredTopic.model_validate_json(row["score_json"])

    def list_scored(self, limit: int = 50, since: timedelta = timedelta(days=2)) -> list[dict]:
        """Recent scored candidates, best first, for the dashboard/CLI."""
        cutoff = (datetime.now(UTC) - since).isoformat()
        with self.connect() as conn:
            rows = conn.execute(
                """SELECT id, source, title, url, total_score, score_json, selected_at,
                          discovered_at
                   FROM candidates
                   WHERE total_score IS NOT NULL AND discovered_at >= ?
                   ORDER BY total_score DESC LIMIT ?""",
                (cutoff, limit),
            ).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["score"] = json.loads(d.pop("score_json")) if d.get("score_json") else None
            out.append(d)
        return out

    def recent_processed_titles(self, window: timedelta = DEDUP_WINDOW) -> list[tuple[str, str]]:
        """(id/hash, norm_title) of topics selected or run in the rolling dedup window."""
        cutoff = (datetime.now(UTC) - window).isoformat()
        with self.connect() as conn:
            cand = conn.execute(
                "SELECT id, norm_title FROM candidates WHERE selected_at >= ?", (cutoff,)
            ).fetchall()
            runs = conn.execute(
                """SELECT r.topic_hash AS id, COALESCE(c.norm_title, '') AS norm_title,
                          r.topic_title
                   FROM runs r LEFT JOIN candidates c ON c.id = r.topic_hash
                   WHERE r.created_at >= ? AND r.status != ?""",
                (cutoff, PipelineStatus.FAILED.value),
            ).fetchall()
        out = [(r["id"], r["norm_title"]) for r in cand]
        out += [(r["id"], r["norm_title"]) for r in runs if r["norm_title"]]
        return out

    # ------------------------------------------------------------------ runs

    def create_run(self, record: RunRecord) -> None:
        with self.connect() as conn:
            conn.execute(
                """INSERT INTO runs (run_id, topic_hash, topic_title, status, video_path,
                   youtube_video_id, instagram_media_id, error_message, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    record.run_id,
                    record.topic_hash,
                    record.topic_title,
                    record.status.value,
                    record.video_path,
                    record.youtube_video_id,
                    record.instagram_media_id,
                    record.error_message,
                    record.created_at.isoformat(),
                    record.updated_at.isoformat(),
                ),
            )

    _RUN_FIELDS = {
        "topic_hash",
        "topic_title",
        "status",
        "video_path",
        "youtube_video_id",
        "instagram_media_id",
        "error_message",
        "progress",
    }

    def update_run(self, run_id: str, **fields: Any) -> None:
        unknown = set(fields) - self._RUN_FIELDS
        if unknown:
            raise ValueError(f"Unknown run fields: {unknown}")
        if "status" in fields and isinstance(fields["status"], PipelineStatus):
            fields["status"] = fields["status"].value
        fields["updated_at"] = _now()
        cols = ", ".join(f"{k}=?" for k in fields)
        with self.connect() as conn:
            conn.execute(f"UPDATE runs SET {cols} WHERE run_id=?", (*fields.values(), run_id))

    def get_run(self, run_id: str) -> RunRecord | None:
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM runs WHERE run_id=?", (run_id,)).fetchone()
        return _row_to_run(row) if row else None

    def get_run_progress(self, run_id: str) -> str:
        with self.connect() as conn:
            row = conn.execute("SELECT progress FROM runs WHERE run_id=?", (run_id,)).fetchone()
        return row["progress"] if row else ""

    def list_runs(self, limit: int = 100) -> list[RunRecord]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM runs ORDER BY created_at DESC LIMIT ?", (limit,)
            ).fetchall()
        return [_row_to_run(r) for r in rows]


def _row_to_candidate(row: sqlite3.Row) -> TrendCandidate:
    return TrendCandidate(
        id=row["id"],
        source=row["source"],
        title=row["title"],
        url=row["url"],
        summary=row["summary"],
        published_at=datetime.fromisoformat(row["published_at"]),
        raw_score=row["raw_score"],
    )


def _row_to_run(row: sqlite3.Row) -> RunRecord:
    return RunRecord(
        run_id=row["run_id"],
        topic_hash=row["topic_hash"],
        topic_title=row["topic_title"],
        status=PipelineStatus(row["status"]),
        video_path=row["video_path"],
        youtube_video_id=row["youtube_video_id"],
        instagram_media_id=row["instagram_media_id"],
        error_message=row["error_message"],
        created_at=datetime.fromisoformat(row["created_at"]),
        updated_at=datetime.fromisoformat(row["updated_at"]),
    )


def save_script(run_dir: Path, script: VideoScript) -> Path:
    path = run_dir / "script.json"
    path.write_text(script.model_dump_json(indent=2), encoding="utf-8")
    return path
