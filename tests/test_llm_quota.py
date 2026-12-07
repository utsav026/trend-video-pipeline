import httpx
import pytest

from trend_pipeline.generation.llm_client import LLMError, post_with_quota_wait

URL = "https://example.test/gen"


def _429(delay="20s", quota="GenerateRequestsPerMinutePerProjectPerModel-FreeTier"):
    return httpx.Response(429, json={"error": {"code": 429, "status": "RESOURCE_EXHAUSTED",
        "details": [
            {"@type": "type.googleapis.com/google.rpc.QuotaFailure",
             "violations": [{"quotaId": quota}]},
            {"@type": "type.googleapis.com/google.rpc.RetryInfo", "retryDelay": delay},
        ]}})


def _client(responses):
    it = iter(responses)
    return httpx.Client(transport=httpx.MockTransport(lambda req: next(it)))


def test_waits_out_per_minute_limit_then_succeeds():
    slept = []
    with _client([_429("20s"), httpx.Response(200, json={"ok": 1})]) as c:
        resp = post_with_quota_wait(c, URL, {}, "Gemini", sleep=slept.append)
    assert resp.json() == {"ok": 1}
    assert slept == [21.0]


def test_daily_quota_fails_fast_with_clear_message():
    slept = []
    day = _429("3600s", "GenerateRequestsPerDayPerProjectPerModel-FreeTier")
    with _client([day]) as c, pytest.raises(LLMError, match="daily free-tier quota"):
        post_with_quota_wait(c, URL, {}, "Gemini", sleep=slept.append)
    assert slept == []


def test_gives_up_after_repeated_429s():
    slept = []
    with _client([_429()] * 3) as c, pytest.raises(LLMError, match="rate limit exceeded"):
        post_with_quota_wait(c, URL, {}, "Gemini", sleep=slept.append)
    assert len(slept) == 2
