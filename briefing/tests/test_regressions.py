"""Regression tests for issues found in Tess's review (4 Nov 2026)."""
import asyncio
from datetime import datetime, timedelta, timezone

import httpx
import pytest
import respx

import news_agent
import news_core
from news_core import Feed, Query, fetch_feed, fetch_github, fetch_hn, gather_news

NOW = datetime.now(timezone.utc)
RSS_EMPTY = b'<?xml version="1.0"?><rss version="2.0"><channel><title>t</title></channel></rss>'
ATOM_EMPTY = b'<?xml version="1.0"?><feed xmlns="http://www.w3.org/2005/Atom"><title>t</title></feed>'
FEED = Feed("Test Feed", "https://n.test/rss", section="world", region="intl")


async def _feed(content, headers=None):
    with respx.mock:
        respx.get(FEED.url).mock(return_value=httpx.Response(200, content=content, headers=headers or {}))
        src = [(FEED.name, lambda c, q: fetch_feed(c, q, FEED))]
        return await gather_news(Query(sections=["world"]), sources=src)


# --- Medium: HTML block page / empty 200 must not count as a healthy source ---------------

@pytest.mark.parametrize("body,headers,expect", [
    (b"", {}, "empty response"),
    (b"   \n", {}, None),  # already caught as unparseable
    (b"<html><body>Captive portal</body></html>", {"content-type": "text/html; charset=utf-8"},
     "not an RSS/Atom feed (content-type text/html)"),
    (b"<!DOCTYPE html><html><head><title>Just a moment...</title></head><body>challenge</body></html>",
     {"content-type": "text/html"}, "not an RSS/Atom feed"),
    (b'{"error": "blocked"}', {"content-type": "application/json"}, None),  # already unparseable
])
async def test_non_feed_200_is_reported_as_failed(body, headers, expect):
    items, st = await _feed(body, headers)
    assert items == []
    assert st[FEED.name]["ok"] is False
    assert st[FEED.name]["error"]
    if expect:
        assert expect in st[FEED.name]["error"]


@pytest.mark.parametrize("body", [RSS_EMPTY, ATOM_EMPTY])
async def test_valid_empty_feed_is_still_healthy(body):
    items, st = await _feed(body, {"content-type": "application/rss+xml"})
    assert items == [] and st[FEED.name]["ok"] is True and st[FEED.name]["fetched"] == 0


# --- Low: one malformed record must not drop a whole source --------------------------------

@respx.mock
async def test_one_bad_hn_hit_does_not_drop_all_hn_items():
    ts = int(NOW.timestamp())
    hits = {"hits": [
        {"objectID": "1", "title": "Open source release v1.2", "url": "https://a.test/1",
         "created_at_i": ts, "points": 50},
        {"objectID": "2", "title": "Linux kernel 7.0 released", "url": "https://a.test/2", "points": 40},
        {"title": "No objectID open source", "url": "https://a.test/3", "created_at_i": ts},
    ]}
    respx.get("https://hn.algolia.com/api/v1/search").mock(return_value=httpx.Response(200, json=hits))
    async with httpx.AsyncClient() as c:
        items = await fetch_hn(c, Query())
    assert [i.url for i in items] == ["https://a.test/1"]


@respx.mock
async def test_one_bad_github_repo_does_not_drop_all():
    repos = {"items": [
        {"full_name": "a/b", "html_url": "https://github.com/a/b", "created_at": NOW.isoformat()},
        {"html_url": "https://github.com/c/d"},
        {"full_name": "e/f", "html_url": "https://github.com/e/f", "created_at": "not-a-date"},
    ]}
    respx.get("https://api.github.com/search/repositories").mock(return_value=httpx.Response(200, json=repos))
    async with httpx.AsyncClient() as c:
        items = await fetch_github(c, Query())
    assert [i.url for i in items] == ["https://github.com/a/b"]


# --- Low: a failing progress callback must not abort the briefing --------------------------

async def test_progress_callback_failure_does_not_abort_briefing():
    async def ok(c, q):
        return []

    async def bad_progress(name, st):
        raise RuntimeError("queue closed")

    items, st = await gather_news(Query(sections=["world"]), progress=bad_progress,
                                  sources=[("A", ok), ("B", ok)])
    assert set(st) == {"A", "B"} and all(s["ok"] for s in st.values())


# --- Low: timeout error text names the limit -----------------------------------------------

async def test_timeout_error_text_is_informative(monkeypatch):
    monkeypatch.setattr(news_core, "SOURCE_TIMEOUT_S", 0.05)

    async def hang(c, q):
        await asyncio.sleep(5)
        return []

    _, st = await gather_news(Query(sections=["world"]), sources=[("Hang", hang)])
    assert st["Hang"]["ok"] is False
    assert st["Hang"]["error"] == "TimeoutError: timed out after 0.05s"


# --- Low: newsletter boilerplate stripped; agent card has no empty example -----------------

def test_newsletter_boilerplate_stripped():
    s = "Top story today. Want to get this in your inbox every weekday? Sign up here"
    assert news_core.BOILERPLATE_RE.sub("", s).strip() == "Top story today."


def test_agent_card_has_no_empty_example():
    card = news_agent.build_card("127.0.0.1", 9998)
    examples = [ex for s in card.skills for ex in s.examples]
    assert examples and all(ex.strip() for ex in examples)


async def test_inner_timeout_error_is_not_labelled_as_source_timeout():
    async def inner_timeout(client, q):
        raise TimeoutError("upstream read timed out")
    _, status = await gather_news(Query(), sources=[("inner", inner_timeout)])
    err = status["inner"]["error"]
    assert "upstream read timed out" in err and "after" not in err


async def test_bare_timeout_error_has_message():
    """A bare TimeoutError() raised inside a source must render 'timed out', not an empty message."""
    async def inner(c, q):
        raise asyncio.TimeoutError()
    _, st = await gather_news(Query(sections=["world"]), sources=[("In", inner)])
    assert st["In"]["error"] == "TimeoutError: timed out"
