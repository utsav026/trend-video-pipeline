from __future__ import annotations

import json
import shutil
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from tests.conftest import ROOT, make_candidate
from trend_pipeline.discovery.scorer import normalize_title
from trend_pipeline.models import PipelineStatus, RunRecord, ScoredTopic
from trend_pipeline.pipeline import DiscoveryResult
from trend_pipeline.web.api import create_app


def scored(c, total=80.0) -> ScoredTopic:
    return ScoredTopic(candidate_id=c.id, title=c.title, total_score=total, freshness_score=20,
                       virality_score=30, niche_fit_score=20, fact_check_score=10,
                       angle="angle", target_hook="hook", rationale="r")


class FakePipeline:
    """Stands in for Pipeline: writes the same artifacts and DB transitions, instantly."""

    def __init__(self, settings, niche, db):
        self.settings, self.niche, self.db = settings, niche, db

    def discover(self, score=True):
        cands = [make_candidate("Fresh topic about chips"), make_candidate("Robots learn to fold")]
        self.db.upsert_candidates(cands, {c.id: normalize_title(c.title) for c in cands})
        topics = [scored(cands[0], 90), scored(cands[1], 70)]
        self.db.save_scores(topics)
        return DiscoveryResult(cands, cands, topics, {"hackernews": "2 items"}, cands)

    def run(self, candidate_id=None, run_id=None, **_):
        d = self.settings.runs_dir / run_id
        d.mkdir(parents=True, exist_ok=True)
        if self.db.get_run(run_id) is None:
            self.db.create_run(RunRecord(run_id=run_id, topic_hash="x", topic_title="t",
                                         status=PipelineStatus.DISCOVERED))
        self.db.update_run(run_id, topic_hash=candidate_id or "x",
                           topic_title="Fresh topic about chips")
        (d / "video.mp4").write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"0" * 100)
        (d / "cover.jpg").write_bytes(b"\xff\xd8\xff")
        (d / "metadata.json").write_text(json.dumps({
            "youtube_title": "Chips #Shorts", "youtube_description": "d",
            "youtube_tags": ["a"], "instagram_caption": "c #a #b #c #d #e"}))
        (d / "validation.json").write_text(json.dumps({"ok": True, "checks": []}))
        self.db.update_run(run_id, status=PipelineStatus.READY_FOR_REVIEW,
                           video_path=str(d / "video.mp4"), progress="Ready for review")


@pytest.fixture
def niche_file(tmp_path) -> Path:
    p = tmp_path / "niche.yaml"
    shutil.copy(ROOT / "config" / "niche.yaml", p)
    return p


@pytest.fixture
def published():
    calls = []

    def fake_publish(settings, db, run_id, platforms, progress=None):
        calls.append((run_id, platforms))
        progress and progress("publishing")
        db.update_run(run_id, status=PipelineStatus.PUBLISHED, youtube_video_id="yt9")
        return db.get_run(run_id)

    fake_publish.calls = calls
    return fake_publish


@pytest.fixture
def client(settings, niche_file, published):
    app = create_app(settings, niche_file, pipeline_factory=FakePipeline, publisher=published)
    return TestClient(app)


def wait_for(client, run_id, statuses, timeout=5):
    deadline = time.time() + timeout
    while time.time() < deadline:
        d = client.get(f"/api/runs/{run_id}").json()
        if d["run"]["status"] in statuses and not d["busy"]:
            return d
        time.sleep(0.05)
    raise AssertionError(f"run {run_id} never reached {statuses}")


def start_and_finish(client) -> str:
    run_id = client.post("/api/runs", json={}).json()["run_id"]
    wait_for(client, run_id, {"READY_FOR_REVIEW"})
    return run_id


# ------------------------------------------------------------------ tests


def test_index_and_static_served(client):
    r = client.get("/")
    assert r.status_code == 200 and "Trend Pipeline" in r.text
    assert client.get("/static/app.js").status_code == 200


def test_status_never_leaks_secrets(client, settings):
    body = client.get("/api/status").text
    assert "test-key" not in body
    assert json.loads(body)["configured"]["llm"] is True


def test_rejects_non_local_host_header(client):
    assert client.get("/api/status", headers={"host": "evil.example.com"}).status_code == 400


def test_discover_and_list_topics(client):
    r = client.post("/api/discover").json()
    assert r["sources"] == {"hackernews": "2 items"}
    assert [t["total_score"] for t in r["topics"]] == [90, 70]
    assert client.get("/api/topics").json()[0]["title"] == "Fresh topic about chips"


def test_run_lifecycle_review_edit_and_approve(client, published):
    run_id = start_and_finish(client)

    detail = client.get(f"/api/runs/{run_id}").json()
    assert detail["validation"]["ok"] and detail["has_video"]
    assert client.get(f"/api/runs/{run_id}/video").headers["content-type"] == "video/mp4"
    assert client.get(f"/api/runs/{run_id}/cover").status_code == 200

    meta = {"youtube_title": "Edited #Shorts", "youtube_description": "new",
            "youtube_tags": ["x", "y"], "instagram_caption": "cap"}
    assert client.put(f"/api/runs/{run_id}/metadata", json=meta).status_code == 200
    assert client.get(f"/api/runs/{run_id}").json()["metadata"]["youtube_title"] == "Edited #Shorts"

    r = client.post(f"/api/runs/{run_id}/approve", json={"platforms": ["youtube"]})
    assert r.status_code == 202
    d = wait_for(client, run_id, {"PUBLISHED"})
    assert d["run"]["youtube_video_id"] == "yt9"
    assert published.calls == [(run_id, ["youtube"])]

    # Published runs are locked.
    assert client.put(f"/api/runs/{run_id}/metadata", json=meta).status_code == 409
    assert client.post(f"/api/runs/{run_id}/approve", json={}).status_code == 409


def test_metadata_validation(client):
    run_id = start_and_finish(client)
    bad = {"youtube_title": "No hashtag here", "youtube_description": "", "youtube_tags": [],
           "instagram_caption": ""}
    assert client.put(f"/api/runs/{run_id}/metadata", json=bad).status_code == 422
    too_long = {**bad, "youtube_title": "x" * 65 + " #Shorts"}
    assert client.put(f"/api/runs/{run_id}/metadata", json=too_long).status_code == 422


def test_reject(client):
    run_id = start_and_finish(client)
    r = client.post(f"/api/runs/{run_id}/reject", json={"reason": "off-brand"})
    assert r.json()["status"] == "FAILED" and r.json()["error_message"] == "off-brand"
    assert client.post(f"/api/runs/{run_id}/reject", json={}).status_code == 409


def test_unknown_platform_rejected(client):
    run_id = start_and_finish(client)
    assert client.post(f"/api/runs/{run_id}/approve",
                       json={"platforms": ["tiktok"]}).status_code == 422


def test_history_and_404s(client):
    run_id = start_and_finish(client)
    assert [r["run_id"] for r in client.get("/api/runs").json()] == [run_id]
    assert client.get("/api/runs/nope").status_code == 404
    assert client.get("/api/runs/..%2Fsecrets/video").status_code in (400, 404)


def test_events_stream_reports_terminal_state(client):
    run_id = start_and_finish(client)
    with client.stream("GET", f"/api/runs/{run_id}/events") as r:
        text = "".join(r.iter_text())
    first = json.loads(text.split("data: ", 1)[1].split("\n", 1)[0])
    assert first["status"] == "READY_FOR_REVIEW"
    assert "event: done" in text


def test_niche_settings_roundtrip(client, niche_file):
    got = client.get("/api/settings/niche").json()
    assert got["config"]["name"] == "tech"
    new_yaml = got["yaml"].replace("name: tech", "name: gadgets")
    assert client.put("/api/settings/niche", json={"yaml": new_yaml}).status_code == 200
    assert "name: gadgets" in niche_file.read_text()
    assert "# Niche configuration" in niche_file.read_text()  # comments preserved

    bad = client.put("/api/settings/niche", json={"yaml": "scoring: {batch_size: 999}"})
    assert bad.status_code == 422
    assert client.put("/api/settings/niche", json={"yaml": "a: [unclosed"}).status_code == 422
    assert "name: gadgets" in niche_file.read_text()  # unchanged after bad writes


def test_run_language_override_reaches_pipeline(settings, niche_file, published):
    seen = []

    def factory(s, niche, db):
        seen.append(niche.language)
        return FakePipeline(s, niche, db)

    c = TestClient(create_app(settings, niche_file, pipeline_factory=factory, publisher=published))
    assert c.get("/api/status").json()["languages"] == ["en", "hinglish"]
    run_id = c.post("/api/runs", json={"language": "hinglish"}).json()["run_id"]
    wait_for(c, run_id, {"READY_FOR_REVIEW"})
    assert seen == ["hinglish"]
    assert c.post("/api/runs", json={"language": "klingon"}).status_code == 422
