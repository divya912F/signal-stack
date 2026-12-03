"""Polite HTTP fetcher.

* Checks robots.txt (RFC 9309 semantics: 4xx => allowed, 5xx/unreachable => disallowed) for every page.
* Honours Crawl-delay and a default per-host delay; one request at a time per host.
* Identifies itself with a descriptive User-Agent, never sends cookies/credentials, never bypasses logins.
* Caps download size and time.
"""
from __future__ import annotations

import logging
import re
import threading
import time
from dataclasses import dataclass
from typing import Callable
from urllib.parse import urljoin, urlparse, urlunparse, parse_qsl, urlencode
from urllib.robotparser import RobotFileParser

import requests

from .config import settings

log = logging.getLogger(__name__)


@dataclass
class FetchResult:
    url: str
    final_url: str = ""
    status: int = 0
    text: str = ""
    content_type: str = ""
    error: str = ""
    blocked: bool = False      # disallowed by robots.txt

    @property
    def ok(self) -> bool:
        return not self.error and not self.blocked and 200 <= self.status < 300


# A transport returns (status, final_url, content_type, text). Tests replace it.
Transport = Callable[[str, dict, int], tuple[int, str, str, str]]


def _detect_encoding(raw: bytes) -> str:
    m = (re.search(rb"""<\?xml[^>]*encoding=["']([A-Za-z0-9_\-]+)""", raw[:300])
         or re.search(rb"""<meta[^>]+charset=["']?([A-Za-z0-9_\-]+)""", raw[:5000], re.I))
    if m:
        return m.group(1).decode("ascii", "ignore")
    try:
        raw.decode("utf-8")
        return "utf-8"
    except UnicodeDecodeError:
        pass
    try:
        from charset_normalizer import from_bytes
        best = from_bytes(raw[:200000]).best()
        return best.encoding if best else "utf-8"
    except Exception:
        return "utf-8"


def _requests_transport(url: str, headers: dict, timeout: int) -> tuple[int, str, str, str]:
    with requests.get(url, headers=headers, timeout=timeout, stream=True, allow_redirects=True) as r:
        chunks, size = [], 0
        for chunk in r.iter_content(65536):
            chunks.append(chunk)
            size += len(chunk)
            if size > settings.max_page_bytes:
                break
        raw = b"".join(chunks)
        # NB: r.apparent_encoding cannot be used after streaming (the body is consumed), so detect it ourselves.
        enc = r.encoding
        if not enc or enc.lower() == "iso-8859-1":
            enc = _detect_encoding(raw)
        try:
            text = raw.decode(enc, errors="replace")
        except LookupError:
            text = raw.decode("utf-8", errors="replace")
        return r.status_code, r.url, r.headers.get("content-type", ""), text


_transport: Transport = _requests_transport


def set_transport(t: Transport | None) -> None:
    global _transport
    _transport = t or _requests_transport
    _robots.clear()
    _host_last.clear()


_robots: dict[str, tuple[RobotFileParser | None, bool, float]] = {}   # host -> (parser, allow_all|deny_all flag, fetched)
_robots_lock = threading.Lock()
_host_locks: dict[str, threading.Lock] = {}
_host_last: dict[str, float] = {}
_global_lock = threading.Lock()

# documented rate limits of free APIs (seconds between requests)
HOST_MIN_DELAY = {"api.gdeltproject.org": 5.5, "oauth.reddit.com": 1.0, "hn.algolia.com": 1.0, "itunes.apple.com": 3.0,
                  "api.stackexchange.com": 1.0}

_RETRY_WAIT = 8.0   # seconds to wait before retrying a 429/503 once (GDELT asks for >=5 s between requests)

TRACKING_PARAMS = {"utm_source", "utm_medium", "utm_campaign", "utm_term", "utm_content", "gclid", "fbclid",
                   "mc_cid", "mc_eid", "ref", "ref_src"}


def normalize_url(url: str) -> str:
    try:
        p = urlparse(url.strip())
    except ValueError:
        return url.strip()
    query = urlencode([(k, v) for k, v in parse_qsl(p.query) if k.lower() not in TRACKING_PARAMS])
    path = p.path or "/"
    if path != "/" and path.endswith("/"):
        path = path[:-1]
    return urlunparse((p.scheme.lower() or "https", p.netloc.lower(), path, "", query, ""))


def domain_of(url: str) -> str:
    host = urlparse(url if "://" in url else "https://" + url).netloc.lower()
    return host[4:] if host.startswith("www.") else host


def _robots_for(scheme: str, host: str) -> tuple[RobotFileParser | None, str]:
    """Return (parser, mode) where mode is 'parse' | 'allow' | 'deny'."""
    key = f"{scheme}://{host}"
    with _robots_lock:
        cached = _robots.get(key)
        if cached and time.time() - cached[2] < 6 * 3600:
            return cached[0], cached[1]
    mode, parser = "allow", None
    try:
        status, _, _, text = _transport(f"{key}/robots.txt", {"User-Agent": settings.user_agent}, settings.http_timeout)
        if 200 <= status < 300:
            parser = RobotFileParser()
            parser.parse(text.splitlines())
            mode = "parse"
        elif 400 <= status < 500:
            mode = "allow"
        else:
            mode = "deny"
    except Exception as e:  # unreachable => treat as disallowed (RFC 9309 §2.3.1.4)
        log.info("robots.txt unreachable for %s: %s", host, e)
        mode = "deny"
    with _robots_lock:
        _robots[key] = (parser, mode, time.time())
    return parser, mode


def robots_allowed(url: str) -> tuple[bool, float]:
    p = urlparse(url)
    parser, mode = _robots_for(p.scheme or "https", p.netloc)
    if mode == "allow":
        return True, settings.per_host_delay
    if mode == "deny":
        return False, settings.per_host_delay
    allowed = parser.can_fetch(settings.user_agent, url)
    delay = parser.crawl_delay(settings.user_agent) or settings.per_host_delay
    return allowed, float(min(max(delay, settings.per_host_delay), 30))


def fetch(url: str, kind: str = "page", headers: dict | None = None) -> FetchResult:
    """kind='page' checks robots.txt; kind='api' is for documented public APIs/feeds-by-API."""
    res = FetchResult(url=url)
    p = urlparse(url)
    if p.scheme not in ("http", "https") or not p.netloc:
        res.error = "invalid URL"
        return res
    delay = max(settings.per_host_delay, HOST_MIN_DELAY.get(p.netloc.lower(), 0))
    if kind == "page":
        allowed, rdelay = robots_allowed(url)
        delay = max(delay, rdelay)
        if not allowed:
            res.blocked = True
            res.error = "disallowed by robots.txt"
            return res
    host = p.netloc.lower()
    with _global_lock:
        lock = _host_locks.setdefault(host, threading.Lock())
    with lock:
        gap = delay - (time.time() - _host_last.get(host, 0))
        if gap > 0:
            time.sleep(gap)
        try:
            h = {"User-Agent": settings.user_agent,
                 "Accept": "text/html,application/xhtml+xml,application/xml,application/rss+xml,application/json;q=0.9,*/*;q=0.8",
                 "Accept-Language": "en"}
            h.update(headers or {})
            status, final, ctype, text = _transport(url, h, settings.http_timeout)
            if status in (429, 503):  # rate limited / busy: wait as asked (capped) and try once more
                time.sleep(_RETRY_WAIT)
                status, final, ctype, text = _transport(url, h, settings.http_timeout)
            res.status, res.final_url, res.content_type, res.text = status, final, ctype, text
            if status >= 400:
                res.error = f"HTTP {status}"
        except requests.RequestException as e:
            res.error = f"{type(e).__name__}: {str(e)[:200]}"
        except Exception as e:  # pragma: no cover
            res.error = f"{type(e).__name__}: {str(e)[:200]}"
        finally:
            _host_last[host] = time.time()
    # A redirect to another host must also be allowed by that host's robots.txt.
    if kind == "page" and res.final_url and urlparse(res.final_url).netloc.lower() not in ("", host):
        if not robots_allowed(res.final_url)[0]:
            res.text, res.blocked, res.error = "", True, f"redirected to {urlparse(res.final_url).netloc}, which disallows crawling"
    return res


# --- optional JavaScript rendering (open-source Playwright + Chromium) ----------------------------------------
# Many modern company sites render their content client-side; plain HTTP then returns an almost empty page.
# When enabled and installed, thin pages are re-fetched in headless Chromium, with the same robots.txt and
# per-host politeness rules. Enable: pip install playwright && playwright install chromium (RENDER_JS=auto).
_render_override = None
_render_sem = threading.Semaphore(2)


def set_render_override(fn) -> None:
    """Tests: fn(url) -> html."""
    global _render_override
    _render_override = fn


def render_available() -> bool:
    if settings.render_js == "0":
        return False
    if _render_override:
        return True
    try:
        import playwright.sync_api  # noqa: F401
        return True
    except Exception:
        return False


def render(url: str) -> FetchResult:
    res = FetchResult(url=url)
    allowed, delay = robots_allowed(url)
    if not allowed:
        res.blocked, res.error = True, "disallowed by robots.txt"
        return res
    host = urlparse(url).netloc.lower()
    with _global_lock:
        lock = _host_locks.setdefault(host, threading.Lock())
    with _render_sem, lock:
        gap = delay - (time.time() - _host_last.get(host, 0))
        if gap > 0:
            time.sleep(gap)
        try:
            if _render_override:
                res.status, res.final_url, res.content_type, res.text = 200, url, "text/html", _render_override(url)
            else:
                from playwright.sync_api import sync_playwright
                with sync_playwright() as pw:
                    browser = pw.chromium.launch()
                    try:
                        page = browser.new_page(user_agent=settings.user_agent)
                        resp = page.goto(url, wait_until="networkidle", timeout=30000)
                        res.status = resp.status if resp else 200
                        res.final_url, res.content_type, res.text = page.url, "text/html", page.content()
                    finally:
                        browser.close()
            if res.status >= 400:
                res.error = f"HTTP {res.status}"
        except Exception as e:
            res.error = f"render failed: {type(e).__name__}: {str(e)[:160]}"
        finally:
            _host_last[host] = time.time()
    return res


def sitemap_urls(base_url: str, limit: int = 300) -> list[str]:
    """URLs listed in the site's sitemap(s) (robots.txt Sitemap: lines, else /sitemap.xml)."""
    p = urlparse(base_url)
    parser, _ = _robots_for(p.scheme or "https", p.netloc)
    maps = list((parser.site_maps() if parser else None) or []) or [f"{p.scheme}://{p.netloc}/sitemap.xml"]
    urls: list[str] = []
    seen_maps = 0
    while maps and seen_maps < 4 and len(urls) < limit:
        sm = maps.pop(0)
        seen_maps += 1
        r = fetch(sm)
        if not r.ok:
            continue
        locs = re.findall(r"<loc>\s*([^<\s]+)\s*</loc>", r.text)
        if "<sitemapindex" in r.text[:2000]:
            maps.extend(locs[:3])
        else:
            urls.extend(u for u in locs if domain_of(u) == domain_of(base_url))
    return urls[:limit]


def absolutize(base: str, href: str) -> str:
    return urljoin(base, href)
