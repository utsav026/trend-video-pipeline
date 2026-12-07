"""Trend source fetchers: Google Trends RSS, Google News RSS, Reddit, Hacker News.

Every fetcher returns normalized ``TrendCandidate`` objects. A failing source is
logged and skipped so one outage never blocks discovery.
"""

from __future__ import annotations

import asyncio
import hashlib
import html
import logging
import re
from datetime import UTC, datetime
from time import mktime
from urllib.parse import quote_plus

import feedparser
import httpx
from pydantic import ValidationError

from trend_pipeline.config import NicheConfig
from trend_pipeline.http import async_client, with_retry
from trend_pipeline.models import TrendCandidate

log = logging.getLogger(__name__)

GOOGLE_TRENDS_RSS = "https://trends.google.com/trending/rss?geo={geo}"
GOOGLE_NEWS_RSS = "https://news.google.com/rss/search?q={q}&hl={hl}&gl={gl}&ceid={gl}:{lang}"
REDDIT_JSON = "https://www.reddit.com/r/{sub}/hot.json?limit={limit}"
REDDIT_RSS = "https://www.reddit.com/r/{sub}/hot.rss?limit={limit}"
HN_TOP = "https://hacker-news.firebaseio.com/v0/topstories.json"
HN_ITEM = "https://hacker-news.firebaseio.com/v0/item/{id}.json"
HN_DISCUSSION = "https://news.ycombinator.com/item?id={id}"

_TAG_RE = re.compile(r"<[^>]+>")


def candidate_id(source: str, title: str) -> str:
    return hashlib.sha256(f"{source}:{title.strip()}".encode()).hexdigest()


def clean_text(text: str, limit: int) -> str:
    text = html.unescape(_TAG_RE.sub(" ", text or ""))
    return re.sub(r"\s+", " ", text).strip()[:limit]


def make_candidate(
    source: str,
    title: str,
    url: str,
    published_at: datetime | None,
    summary: str = "",
    raw_score: float = 0.0,
) -> TrendCandidate | None:
    title = clean_text(title, 300)
    if len(title) < 5:
        return None
    try:
        return TrendCandidate(
            id=candidate_id(source, title),
            source=source,  # type: ignore[arg-type]
            title=title,
            url=url,
            summary=clean_text(summary, 2000),
            published_at=published_at or datetime.now(UTC),
            raw_score=raw_score,
        )
    except ValidationError as exc:
        log.debug("Skipping invalid %s item %r: %s", source, title, exc)
        return None


def _entry_time(entry) -> datetime | None:
    parsed = entry.get("published_parsed") or entry.get("updated_parsed")
    if not parsed:
        return None
    return datetime.fromtimestamp(mktime(parsed), tz=UTC)


def _parse_traffic(value: str) -> float:
    """Google Trends approx_traffic like '200,000+' or '2K+' -> 200000.0 / 2000.0."""
    m = re.match(r"([\d.,]+)\s*([KMB]?)", (value or "").replace(",", ""), re.IGNORECASE)
    if not m:
        return 0.0
    mult = {"": 1, "K": 1e3, "M": 1e6, "B": 1e9}[m.group(2).upper()]
    try:
        return float(m.group(1)) * mult
    except ValueError:
        return 0.0


@with_retry
async def _get(client: httpx.AsyncClient, url: str) -> httpx.Response:
    resp = await client.get(url)
    resp.raise_for_status()
    return resp


# ---------------------------------------------------------------------------- parsers


def parse_google_trends(xml: str) -> list[TrendCandidate]:
    feed = feedparser.parse(xml)
    out = []
    for e in feed.entries:
        url = e.get("ht_news_item_url") or e.get("link") or ""
        summary = e.get("ht_news_item_title") or e.get("summary", "")
        c = make_candidate(
            "google_trends",
            e.get("title", ""),
            url,
            _entry_time(e),
            summary=summary,
            raw_score=_parse_traffic(e.get("ht_approx_traffic", "")),
        )
        if c:
            out.append(c)
    return out


def parse_google_news(xml: str) -> list[TrendCandidate]:
    feed = feedparser.parse(xml)
    out = []
    n = len(feed.entries)
    for rank, e in enumerate(feed.entries):
        # Google News titles end with " - Publisher"; keep the headline only.
        title = re.sub(r"\s+-\s+[^-]+$", "", e.get("title", ""))
        c = make_candidate(
            "google_news",
            title,
            e.get("link", ""),
            _entry_time(e),
            summary=e.get("summary", ""),
            raw_score=float(n - rank),  # feed order is Google's relevance ranking
        )
        if c:
            out.append(c)
    return out


def parse_reddit_json(payload: dict) -> list[TrendCandidate]:
    out = []
    for child in payload.get("data", {}).get("children", []):
        d = child.get("data", {})
        if d.get("stickied") or d.get("over_18"):
            continue
        url = d.get("url_overridden_by_dest") or f"https://www.reddit.com{d.get('permalink', '')}"
        created = d.get("created_utc")
        c = make_candidate(
            "reddit",
            d.get("title", ""),
            url,
            datetime.fromtimestamp(created, tz=UTC) if created else None,
            summary=d.get("selftext", ""),
            raw_score=float(d.get("score", 0)),
        )
        if c:
            out.append(c)
    return out


def parse_reddit_rss(xml: str) -> list[TrendCandidate]:
    feed = feedparser.parse(xml)
    out = []
    n = len(feed.entries)
    for rank, e in enumerate(feed.entries):
        c = make_candidate(
            "reddit",
            e.get("title", ""),
            e.get("link", ""),
            _entry_time(e),
            raw_score=float(n - rank),  # RSS has no score; use hot ranking
        )
        if c:
            out.append(c)
    return out


def parse_hn_item(item: dict) -> TrendCandidate | None:
    if not item or item.get("type") != "story" or item.get("dead") or item.get("deleted"):
        return None
    return make_candidate(
        "hackernews",
        item.get("title", ""),
        item.get("url") or HN_DISCUSSION.format(id=item["id"]),
        datetime.fromtimestamp(item["time"], tz=UTC) if item.get("time") else None,
        summary=item.get("text", ""),
        raw_score=float(item.get("score", 0)),
    )


# ---------------------------------------------------------------------------- fetchers


async def fetch_google_trends(client: httpx.AsyncClient, niche: NicheConfig) -> list:
    resp = await _get(client, GOOGLE_TRENDS_RSS.format(geo=niche.sources.google_trends.geo))
    return parse_google_trends(resp.text)


async def fetch_google_news(client: httpx.AsyncClient, niche: NicheConfig) -> list:
    cfg = niche.sources.google_news
    lang = cfg.hl.split("-")[0]
    out: list[TrendCandidate] = []
    for topic in cfg.topics:
        url = GOOGLE_NEWS_RSS.format(q=quote_plus(topic), hl=cfg.hl, gl=cfg.gl, lang=lang)
        out += parse_google_news((await _get(client, url)).text)
    return out


async def fetch_reddit(client: httpx.AsyncClient, niche: NicheConfig) -> list:
    cfg = niche.sources.reddit
    out: list[TrendCandidate] = []
    for sub in cfg.subreddits:
        try:
            resp = await client.get(REDDIT_JSON.format(sub=sub, limit=cfg.limit))
            if resp.status_code in (403, 429):
                raise httpx.HTTPStatusError("blocked", request=resp.request, response=resp)
            resp.raise_for_status()
            out += parse_reddit_json(resp.json())
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code not in (403, 429):
                raise
            log.info("Reddit JSON returned %s for r/%s; falling back to RSS",
                     exc.response.status_code, sub)
            resp = await _get(client, REDDIT_RSS.format(sub=sub, limit=cfg.limit))
            out += parse_reddit_rss(resp.text)
    return out


async def fetch_hackernews(client: httpx.AsyncClient, niche: NicheConfig) -> list:
    ids = (await _get(client, HN_TOP)).json()[: niche.sources.hackernews.limit]
    sem = asyncio.Semaphore(10)

    async def one(item_id: int):
        async with sem:
            try:
                return parse_hn_item((await _get(client, HN_ITEM.format(id=item_id))).json())
            except httpx.HTTPError as exc:
                log.debug("HN item %s failed: %s", item_id, exc)
                return None

    return [c for c in await asyncio.gather(*(one(i) for i in ids)) if c]


FETCHERS = {
    "google_trends": fetch_google_trends,
    "google_news": fetch_google_news,
    "reddit": fetch_reddit,
    "hackernews": fetch_hackernews,
}


async def fetch_all_async(niche: NicheConfig) -> tuple[list[TrendCandidate], dict[str, str]]:
    """Fetch every enabled source concurrently. Returns (candidates, per-source status)."""
    enabled = [name for name in FETCHERS if getattr(niche.sources, name).enabled]
    status: dict[str, str] = {}
    async with async_client() as client:
        results = await asyncio.gather(
            *(FETCHERS[name](client, niche) for name in enabled), return_exceptions=True
        )
    candidates: list[TrendCandidate] = []
    for name, result in zip(enabled, results, strict=True):
        if isinstance(result, BaseException):
            msg = f"{type(result).__name__}: {result}".rstrip(": ")
            log.warning("Source %s failed: %s", name, msg)
            status[name] = f"error: {msg}"
        else:
            status[name] = f"{len(result)} items"
            candidates += result
    return candidates, status


def fetch_all(niche: NicheConfig) -> tuple[list[TrendCandidate], dict[str, str]]:
    return asyncio.run(fetch_all_async(niche))
