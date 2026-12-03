"""Discovery-time search providers. All free / open:

* Web search: the open-source ``ddgs`` library (default, no key) or a self-hosted SearXNG instance (open source).
  A Brave Search API key is also accepted but Brave is a PAID service and is not needed. Without any web search,
  discovery falls back to model-suggested candidates that are *verified by fetching them live*.
* News: Google News RSS search feeds, GDELT DOC 2.0 API (free, open) or Bing News RSS — chosen per robots.txt.
* Hacker News: official Algolia API. Reddit: official OAuth API (free app credentials) — reddit.com's robots.txt
  disallows generic crawling, so we never scrape it.
* Apple App Store customer-review RSS feeds.
"""
from __future__ import annotations

import base64
import json
import logging
import os
import threading
import time
from dataclasses import dataclass
from urllib.parse import quote_plus

from . import fetch
from .config import settings

log = logging.getLogger(__name__)


@dataclass
class SearchResult:
    title: str
    url: str
    snippet: str
    engine: str


_search_override = None


def set_search_override(fn) -> None:
    """Tests: fn(query, n) -> list[SearchResult]."""
    global _search_override
    _search_override = fn


def web_search_providers() -> list[str]:
    if _search_override:
        return ["fake"]
    out = []
    if settings.brave_api_key:
        out.append("brave")
    if settings.searxng_url:
        out.append("searxng")
    if settings.use_ddgs and _ddgs_class() is not None:
        out.append("ddgs")
    return out


def _ddgs_class():
    try:
        from ddgs import DDGS  # type: ignore
        return DDGS
    except Exception:
        try:
            from duckduckgo_search import DDGS  # type: ignore
            return DDGS
        except Exception:
            return None


_ddgs_lock = threading.Lock()


def web_search(query: str, n: int = 8) -> list[SearchResult]:
    if _search_override:
        return _search_override(query, n)
    for provider in web_search_providers():
        try:
            if provider == "brave":
                r = fetch.fetch(f"https://api.search.brave.com/res/v1/web/search?q={quote_plus(query)}&count={n}",
                                kind="api", headers={"X-Subscription-Token": settings.brave_api_key,
                                                     "Accept": "application/json"})
                if r.ok:
                    data = json.loads(r.text)
                    return [SearchResult(x.get("title", ""), x.get("url", ""), x.get("description", ""), "brave")
                            for x in data.get("web", {}).get("results", [])[:n]]
            elif provider == "searxng":
                r = fetch.fetch(f"{settings.searxng_url.rstrip('/')}/search?q={quote_plus(query)}&format=json",
                                kind="api")
                if r.ok:
                    data = json.loads(r.text)
                    return [SearchResult(x.get("title", ""), x.get("url", ""), x.get("content", ""), "searxng")
                            for x in data.get("results", [])[:n]]
            elif provider == "ddgs":
                with _ddgs_lock:  # be gentle: one query at a time, spaced out
                    time.sleep(1.5)
                    rows = _ddgs_class()().text(query, max_results=n) or []
                return [SearchResult(x.get("title", ""), x.get("href", ""), x.get("body", ""), "ddgs") for x in rows]
        except Exception as e:  # try the next provider
            log.warning("search provider %s failed for %r: %s", provider, query, e)
    return []


# --- news feeds ------------------------------------------------------------------------------------------
def _google_news(query: str, country: str, days: int) -> str:
    lang = settings.news_hl
    cc = (country or "US").upper()
    return (f"https://news.google.com/rss/search?q={quote_plus(query + f' when:{days}d')}"
            f"&hl={lang}-{cc}&gl={cc}&ceid={cc}:{lang}")


def _gdelt(query: str, days: int) -> str:
    q = query if len(query.split()) > 1 else query
    return (f"https://api.gdeltproject.org/api/v2/doc/doc?query={quote_plus(q + ' sourcelang:english')}"
            f"&mode=artlist&format=rss&maxrecords=50&timespan={days}d&sort=datedesc")


def _bing_news(query: str) -> str:
    return f"https://www.bing.com/news/search?q={quote_plus(query)}&format=rss"


_news_provider_cache: dict[str, str] = {}


def news_provider() -> str:
    pref = os.getenv("NEWS_PROVIDER", "auto").lower()
    if pref in ("google", "gdelt", "bing"):
        return pref
    if "auto" in _news_provider_cache:
        return _news_provider_cache["auto"]
    choice = "gdelt"
    try:
        allowed, _ = fetch.robots_allowed(_google_news("test", "US", 7))
        if allowed:
            choice = "google"
    except Exception:
        pass
    _news_provider_cache["auto"] = choice
    return choice


def news_feed(query: str, country: str = "US", days: int = 30) -> tuple[str, str]:
    """Return (provider, feed_url) for a news search query."""
    p = news_provider()
    return p, _news_feed_url(p, query, country, days)


def news_feed_candidates(query: str, country: str = "US", days: int = 30) -> list[tuple[str, str]]:
    """Return feeds in preferred-provider order, followed by available alternatives."""
    preferred = news_provider()
    providers = [preferred] + [p for p in ("google", "bing", "gdelt") if p != preferred]
    return [(p, _news_feed_url(p, query, country, days)) for p in providers]


def _news_feed_url(provider: str, query: str, country: str, days: int) -> str:
    if provider == "google":
        return _google_news(query, country, days)
    if provider == "bing":
        return _bing_news(query)
    return _gdelt(query, days)


def fetch_kind_for(url: str) -> str:
    """GDELT / Algolia / Reddit OAuth / iTunes RSS are documented APIs; everything else is a page (robots)."""
    api_hosts = ("api.gdeltproject.org", "hn.algolia.com", "oauth.reddit.com", "itunes.apple.com", "api.stackexchange.com")
    return "api" if any(h in url for h in api_hosts) else "page"


# --- Stack Exchange (official API; no key needed for low volume: ~300 requests/day per IP) --------------------
def stackexchange_url(site: str, query: str, fromdate: int | None = None) -> str:
    url = (f"https://api.stackexchange.com/2.3/search/advanced?order=desc&sort=creation&q={quote_plus(query)}"
           f"&site={quote_plus(site)}&filter=withbody&pagesize=30")
    return url + (f"&fromdate={fromdate}" if fromdate else "")


# --- Hacker News -----------------------------------------------------------------------------------------
def hn_search_url(query: str, since_ts: int | None = None) -> str:
    url = f"https://hn.algolia.com/api/v1/search_by_date?query={quote_plus(query)}&tags=(story,comment)&hitsPerPage=40"
    if since_ts:
        url += f"&numericFilters=created_at_i>{since_ts}"
    return url


# --- Reddit (official OAuth API, application-only) ------------------------------------------------------
_reddit_token: dict = {}


def reddit_enabled() -> bool:
    return bool(settings.reddit_client_id and settings.reddit_client_secret)


def reddit_token() -> str | None:
    if not reddit_enabled():
        return None
    if _reddit_token.get("exp", 0) > time.time() + 60:
        return _reddit_token["tok"]
    import requests
    auth = base64.b64encode(f"{settings.reddit_client_id}:{settings.reddit_client_secret}".encode()).decode()
    try:
        r = requests.post("https://www.reddit.com/api/v1/access_token", data={"grant_type": "client_credentials"},
                          headers={"Authorization": f"Basic {auth}", "User-Agent": settings.user_agent}, timeout=20)
        data = r.json()
        _reddit_token.update(tok=data["access_token"], exp=time.time() + int(data.get("expires_in", 3600)))
        return _reddit_token["tok"]
    except Exception as e:
        log.warning("reddit auth failed: %s", e)
        return None


def reddit_get(path: str) -> fetch.FetchResult:
    tok = reddit_token()
    if not tok:
        return fetch.FetchResult(url=path, error="Reddit API credentials not configured")
    return fetch.fetch("https://oauth.reddit.com" + path, kind="api", headers={"Authorization": f"bearer {tok}"})


def reddit_search_path(subreddit: str, query: str) -> str:
    return f"/r/{subreddit}/search?q={quote_plus(query)}&restrict_sr=1&sort=new&t=month&limit=50&raw_json=1"


# --- App Store reviews -------------------------------------------------------------------------------------
def appstore_reviews_url(app_id: str, country: str = "us") -> str:
    return f"https://itunes.apple.com/{country.lower()}/rss/customerreviews/id={app_id}/sortby=mostrecent/json"
