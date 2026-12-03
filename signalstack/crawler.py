"""Monitoring engine: visit approved sources, collect new or changed content, de-duplicate, store with evidence."""
from __future__ import annotations

import difflib
import json
import re
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

from . import db, extract, fetch, search
from .config import settings
from .runs import Run
from .textutil import norm, sha, similarity


class _DupIndex:
    """Near-duplicate detection on titles across the last 30 days (same story from different outlets)."""

    def __init__(self, company_id: int):
        since = (datetime.now(timezone.utc) - timedelta(days=30)).isoformat()
        self.items = [(r["id"], _clean_title(r["title"])) for r in db.q(
            "SELECT id, title FROM records WHERE company_id=? AND discovered_at>=? AND canonical_id IS NULL AND title IS NOT NULL",
            [company_id, since])]
        self.lock = threading.Lock()

    def find(self, title: str) -> int | None:
        t = _clean_title(title)
        if len(t) < 25:
            return None
        with self.lock:
            for rid, other in self.items:
                if other and abs(len(other) - len(t)) < 60 and similarity(t, other) > 0.88:
                    return rid
        return None

    def add(self, rid: int, title: str) -> None:
        with self.lock:
            self.items.append((rid, _clean_title(title)))


def _clean_title(t: str | None) -> str:
    t = t or ""
    return re.sub(r"\s+[-–|]\s+[^-–|]{2,60}$", "", t).strip()   # drop " - Publisher" suffixes


def _since(source: dict, lookback_days: int) -> datetime:
    has_records = db.q1("SELECT 1 FROM records WHERE source_id=? LIMIT 1", [source["id"]])
    if has_records and source.get("last_checked"):
        try:
            return datetime.fromisoformat(source["last_checked"]) - timedelta(days=2)
        except ValueError:
            pass
    return datetime.now(timezone.utc) - timedelta(days=lookback_days)


def _store(source: dict, run_id: int, dup: _DupIndex, *, url: str, title: str, text: str, published: str | None,
           kind: str = "new", publisher: str = "", hash_key: str | None = None,
           publisher_domain: str | None = None) -> int | None:
    h = sha(f"{source['company_id']}|{hash_key or fetch.normalize_url(url)}")
    canonical = dup.find(title) if kind == "new" else None
    rid = db.insert_ignore("records", {
        "company_id": source["company_id"], "source_id": source["id"], "run_id": run_id, "category": source["category"],
        "kind": kind, "url": url, "title": (title or "")[:500], "publisher": publisher[:200] if publisher else None,
        "publisher_domain": publisher_domain or _pub_domain(url),
        "published_at": published, "discovered_at": db.now_iso(), "content_hash": h, "canonical_id": canonical,
        "snippet": (text or title or "")[:600], "text": (text or "")[:20000]})
    if rid and not canonical:
        dup.add(rid, title)
    return rid if rid else None


AGGREGATOR_HOSTS = ("news.google.com", "bing.com")


def _pub_domain(url: str) -> str | None:
    d = fetch.domain_of(url or "")
    return None if (not d or any(d.endswith(h) for h in AGGREGATOR_HOSTS)) else d


def _in_window(published: str | None, since: datetime) -> bool:
    if not published:
        return True
    try:
        return datetime.fromisoformat(published) >= since
    except ValueError:
        return True


def crawl_source(source: dict, run_id: int, dup: _DupIndex, lookback_days: int) -> dict:
    kind, url = source["kind"], source["url"]
    since = _since(source, lookback_days)
    new, seen, http, err = 0, 0, None, ""
    cap = settings.max_items_per_source
    try:
        if kind == "reddit":
            meta = (db.jload(source["probe_json"], {}) or {}).get("meta", {})
            r = search.reddit_get(search.reddit_search_path(meta.get("subreddit", ""), source["query"] or ""))
            http, err = r.status, r.error
            if r.ok:
                for ch in json.loads(r.text).get("data", {}).get("children", [])[:cap]:
                    p = ch["data"]
                    pub = extract.to_iso(datetime.fromtimestamp(p.get("created_utc", 0), timezone.utc))
                    seen += 1
                    if _in_window(pub, since) and _store(source, run_id, dup, url="https://www.reddit.com" + p.get("permalink", ""),
                                                         title=p.get("title", ""), text=(p.get("title", "") + "\n\n" + (p.get("selftext") or ""))[:8000],
                                                         published=pub, publisher=f"r/{p.get('subreddit', '')}"):
                        new += 1
        else:
            fetch_url = url
            if kind == "hn":
                fetch_url = search.hn_search_url(source["query"] or "", int(since.timestamp()))
            elif kind == "stackexchange":
                meta = (db.jload(source["probe_json"], {}) or {}).get("meta", {})
                fetch_url = search.stackexchange_url(meta.get("site", ""), source["query"] or "", int(since.timestamp()))
            r = fetch.fetch(fetch_url, kind=search.fetch_kind_for(fetch_url))
            http, err = r.status, r.error
            if r.ok:
                if kind in ("rss", "news") or (kind == "web" and extract.looks_like_feed(r.text, r.content_type)):
                    for it in extract.parse_feed(r.text)[:cap]:
                        seen += 1
                        if not it.url or not _in_window(it.published, since):
                            continue
                        pub_dom = fetch.domain_of(it.publisher_url) if it.publisher_url else _pub_domain(it.url)
                        if _store(source, run_id, dup, url=it.url, title=it.title, text=(it.title + "\n" + it.summary).strip(),
                                  published=it.published, publisher=it.publisher or fetch.domain_of(it.url),
                                  publisher_domain=pub_dom):
                            new += 1
                elif kind == "stackexchange":
                    for q in json.loads(r.text).get("items", [])[:cap]:
                        seen += 1
                        title = extract.html_to_text(q.get("title", ""))
                        body = extract.html_to_text(q.get("body", ""))
                        pub = extract.to_iso(datetime.fromtimestamp(q.get("creation_date", 0), timezone.utc))
                        if _in_window(pub, since) and _store(source, run_id, dup, url=q.get("link", ""), title=title,
                                                             text=(title + "\n" + body)[:8000], published=pub,
                                                             publisher=fetch.domain_of(q.get("link", ""))):
                            new += 1
                elif kind == "hn":
                    for h in json.loads(r.text).get("hits", [])[:cap]:
                        seen += 1
                        title = h.get("title") or h.get("story_title") or ""
                        body = extract.html_to_text(h.get("comment_text") or h.get("story_text") or "")
                        if _store(source, run_id, dup, url=f"https://news.ycombinator.com/item?id={h.get('objectID')}",
                                  title=title if h.get("title") else f"Comment on: {title}", text=(title + "\n" + body)[:8000],
                                  published=extract.to_iso(h.get("created_at")), publisher="Hacker News"):
                            new += 1
                elif kind == "appstore":
                    entries = [e for e in json.loads(r.text).get("feed", {}).get("entry", []) if "im:rating" in e]
                    for e in entries[:cap]:
                        seen += 1
                        pub = extract.to_iso(e.get("updated", {}).get("label"))
                        if not _in_window(pub, since):
                            continue
                        rating = e.get("im:rating", {}).get("label", "?")
                        title = e.get("title", {}).get("label", "")
                        body = e.get("content", {}).get("label", "")
                        rurl = f"{url}#review-{e.get('id', {}).get('label', '')}"
                        if _store(source, run_id, dup, url=rurl, title=f"[{rating}★ review] {title}",
                                  text=f"{title}\n{body}\nRating: {rating}/5", published=pub,
                                  publisher="App Store review", hash_key=rurl):
                            new += 1
                else:
                    n, s = _crawl_web(source, r, run_id, dup, since)
                    new, seen = n, s
    except Exception as e:
        err = f"{type(e).__name__}: {str(e)[:200]}"
    ok = not err
    now = db.now_iso()
    s = db.q1("SELECT consecutive_failures FROM sources WHERE id=?", [source["id"]])
    fails = 0 if ok else (s["consecutive_failures"] + 1)
    health = "ok" if ok else ("blocked" if "robots" in err else ("dead" if fails >= 3 else "failing"))
    db.ex("UPDATE sources SET last_checked=?, last_http_status=?, last_error=?, consecutive_failures=?, health=?, "
          "items_total=items_total+?, last_new_item_at=CASE WHEN ?>0 THEN ? ELSE last_new_item_at END, updated_at=? WHERE id=?",
          [now, http, err or None, fails, health, new, new, now, now, source["id"]])
    db.insert("source_checks", {"source_id": source["id"], "run_id": run_id, "checked_at": now, "http_status": http,
                                "ok": int(ok), "items_seen": seen, "items_new": new, "note": err or None})
    return {"source_id": source["id"], "new": new, "seen": seen, "ok": ok, "error": err}


def _crawl_web(source: dict, r: fetch.FetchResult, run_id: int, dup: _DupIndex, since: datetime) -> tuple[int, int]:
    page = extract.parse_html(r.text, r.final_url or source["url"])
    text_hash = sha(norm(page.text))
    arts = extract.article_links(page)
    prev = db.q1("SELECT * FROM page_snapshots WHERE source_id=? ORDER BY id DESC LIMIT 1", [source["id"]])
    new = 0
    prev_links = set(db.jload(prev["links_json"], [])) if prev else set()
    candidates = [a for a in arts if a["url"] not in prev_links][: (8 if prev else 5)]
    for a in candidates:
        ar = fetch.fetch(a["url"])
        if not ar.ok:
            continue
        ap = extract.parse_html(ar.text, ar.final_url or a["url"])
        if not _in_window(ap.published, since):
            continue
        if not prev and not ap.published:
            continue  # first crawl: only take dated articles inside the window (no stale backfill)
        if _store(source, run_id, dup, url=ap.url, title=ap.title or a["text"], text=ap.text[:15000],
                  published=ap.published, publisher=fetch.domain_of(ap.url)):
            new += 1
    if prev and prev["content_hash"] != text_hash and not candidates:
        old_lines = [ln for ln in (prev["text"] or "").splitlines() if ln.strip()]
        new_lines = [ln for ln in page.text.splitlines() if ln.strip()]
        diff = list(difflib.unified_diff(old_lines, new_lines, lineterm="", n=0))
        added = [d[1:] for d in diff if d.startswith("+") and not d.startswith("+++")]
        removed = [d[1:] for d in diff if d.startswith("-") and not d.startswith("---")]
        changed_chars = sum(len(x) for x in added + removed)
        ratio = difflib.SequenceMatcher(None, prev["text"] or "", page.text).quick_ratio()
        if changed_chars > 150 and ratio < 0.98:
            body = "ADDED:\n" + "\n".join(added[:60]) + "\n\nREMOVED:\n" + "\n".join(removed[:60])
            if _store(source, run_id, dup, url=page.url, title=f"Page changed: {page.title or source['name']}",
                      text=body[:12000], published=db.now_iso(), kind="changed",
                      publisher=fetch.domain_of(page.url), hash_key=f"{page.url}|{text_hash}"):
                new += 1
    if not prev or prev["content_hash"] != text_hash or candidates:
        db.insert("page_snapshots", {"source_id": source["id"], "url": page.url, "content_hash": text_hash,
                                     "text": page.text[:60000], "links_json": db.jdump(sorted(prev_links | {a["url"] for a in arts})),
                                     "fetched_at": db.now_iso()})
    return new, len(arts)


def crawl_company(company_id: int, run: Run, lookback_days: int | None = None) -> dict:
    from .profile import get_company
    c = get_company(company_id)
    lookback = lookback_days or int(c["settings"].get("lookback_days") or settings.initial_lookback_days)
    sources = db.q("SELECT * FROM sources WHERE company_id=? AND status='approved' AND kind!='upload'", [company_id])
    if not sources:
        run.warn("No approved sources to crawl — approve sources in the Source Manager first")
        return {"sources": 0, "new_records": 0}
    run.log(f"Crawling {len(sources)} approved sources (window: last {lookback} days on first visit)")
    dup = _DupIndex(company_id)
    results = []

    def work(s):
        try:
            return crawl_source(s, run.id, dup, lookback)
        finally:
            db.close()

    with ThreadPoolExecutor(max_workers=settings.crawl_workers) as pool:
        for res in pool.map(work, sources):
            results.append(res)
    failed = [r for r in results if not r["ok"]]
    total_new = sum(r["new"] for r in results)
    dups = db.q1("SELECT COUNT(*) n FROM records WHERE run_id=? AND canonical_id IS NOT NULL", [run.id])["n"]
    run.log(f"Crawl complete: {total_new} new records, {dups} near-duplicates linked, {len(failed)} sources failed")
    for f in failed[:10]:
        s = next(x for x in sources if x["id"] == f["source_id"])
        run.warn(f"Source failed: {s['name']} — {f['error']}")
    return {"sources_checked": len(sources), "new_records": total_new, "duplicates": dups, "failed_sources": len(failed)}
