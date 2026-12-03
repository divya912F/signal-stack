"""Initial research: company website + public web/news → profile facts marked verified or assumed."""
from __future__ import annotations

import re
from typing import Literal, Optional
from urllib.parse import urlparse

from pydantic import BaseModel, Field

from . import db, extract, fetch, llm, profile, search
from .runs import Run
from .textutil import norm

PAGE_HINTS = {
    "about": 5, "company": 3, "who-we-are": 5, "service": 5, "product": 5, "solution": 4, "pricing": 5, "plan": 3,
    "program": 4, "course": 4, "feature": 4, "how-it-works": 4, "customer": 3, "case-stud": 3, "partner": 3,
    "faq": 3, "blog": 2, "news": 2, "press": 2, "career": 2, "team": 2, "contact": 1, "review": 3, "testimonial": 3,
}
APPSTORE_RE = re.compile(r"apps\.apple\.com/.+/id(\d{6,})")


class Fact(BaseModel):
    field: str = Field(description="one of the profile field keys")
    value: str
    status: Literal["verified", "assumed"]
    doc_id: Optional[str] = Field(default=None, description="e.g. D3 — required when verified")
    quote: Optional[str] = Field(default=None, description="short exact quote from that document supporting the value")


class ProfileOut(BaseModel):
    facts: list[Fact]
    news_country_code: str = Field(default="US", description="ISO-2 country most relevant for news monitoring")
    research_gaps: list[str] = Field(default_factory=list, description="important things the public material does not say")


def _profile_quote_supported(quote: str | None, text: str) -> bool:
    normalized_quote = norm(quote)
    word_count = len(normalized_quote.split())
    return 5 <= word_count <= 20 and normalized_quote in norm(text)


def _score_link(link: dict, domain: str) -> int:
    u = urlparse(link["url"])
    if fetch.domain_of(link["url"]) != domain:
        return -1
    if re.search(r"\.(pdf|jpg|png|zip|mp4)$", u.path, re.I):
        return -1
    s = (u.path + " " + link["text"]).lower()
    score = sum(w for k, w in PAGE_HINTS.items() if k in s)
    depth = len([seg for seg in u.path.split("/") if seg])
    return score - (2 if depth > 2 else 0)     # prefer section pages over individual blog posts


def run_research(company_id: int, run: Run) -> dict:
    c = profile.get_company(company_id)
    db.ex("DELETE FROM research_docs WHERE company_id=?", [company_id])
    docs: list[dict] = []

    def add_doc(kind: str, url: str, title: str, text: str) -> None:
        if not text and not title:
            return
        db.insert("research_docs", {"company_id": company_id, "kind": kind, "url": url, "title": title,
                                    "text": text[:20000], "fetched_at": db.now_iso()})
        docs.append({"kind": kind, "url": url, "title": title, "text": text})

    run.log(f"Fetching {c['url']}")
    home, page, rendered = extract.load_page(c["url"])
    app_ids: set[str] = set()
    if home.ok and page is not None:
        if rendered:
            run.log("Homepage is rendered client-side — used headless rendering to read it")
        add_doc("site", page.url, page.title, (page.description + "\n" + page.text).strip())
        for link in page.links:
            m = APPSTORE_RE.search(link["url"])
            if m:
                app_ids.add(m.group(1))
        candidates = {l["url"].split("#")[0]: l for l in page.links}
        if sum(1 for l in candidates.values() if _score_link(l, c["domain"]) > 0) < 5:
            sm = fetch.sitemap_urls(page.url)
            for u in sm:
                candidates.setdefault(u, {"url": u, "text": ""})
            if sm:
                run.log(f"Few navigable links on the homepage; read {len(sm)} URLs from the sitemap")
        ranked = sorted(candidates.values(), key=lambda l: -_score_link(l, c["domain"]))
        picked = [l for l in ranked if _score_link(l, c["domain"]) > 0 and l["url"].rstrip("/") != page.url.rstrip("/")][:10]
        for link in picked:
            r, p, _ = extract.load_page(link["url"])
            if r.ok and p is not None and "html" in (r.content_type or "html"):
                add_doc("site", p.url, p.title, p.text)
                run.stat("site_pages")
            elif r.blocked:
                run.log(f"Skipped {link['url']} (robots.txt)")
        run.log(f"Read {1 + run.stats.get('site_pages', 0)} pages from the company website")
    else:
        run.warn(f"Could not fetch the company website ({home.error or home.status}); continuing with public sources")

    news_query = f'"{c["name"]}" news'
    queries = [f'"{c["name"]}"', f'"{c["name"]}" reviews', news_query, f'{c["name"]} {c["domain"]}']
    providers = search.web_search_providers()
    news_search_results = []
    if providers:
        for qy in queries:
            results = search.web_search(qy, 6)
            if qy == news_query:
                news_search_results = [r for r in results if r.url and fetch.domain_of(r.url) != c["domain"]]
            for r in results:
                if r.url and fetch.domain_of(r.url) != c["domain"]:
                    add_doc("search", r.url, r.title, r.snippet)
        run.log(f"Web search via {', '.join(providers)}: {sum(1 for d in docs if d['kind']=='search')} external results")
    else:
        run.warn("No web-search provider configured (install ddgs or set SEARXNG_URL); external research limited to news feeds")

    news_errors = []
    for provider, feed_url in search.news_feed_candidates(
            f'"{c["name"]}"', c["settings"].get("news_country", "US"), 365):
        nr = fetch.fetch(feed_url, kind=search.fetch_kind_for(feed_url))
        if not nr.ok:
            news_errors.append(f"{provider}: {nr.error}")
            continue
        items = extract.parse_feed(nr.text)[:10]
        if not items:
            news_errors.append(f"{provider}: no items")
            continue
        for it in items:
            add_doc("news", it.url, it.title, it.summary)
        run.log(f"News search ({provider}): {len(items)} items")
        break
    else:
        feed_error = f"News feeds returned no usable articles ({'; '.join(news_errors)})"
        if news_search_results:
            engines = ", ".join(sorted({r.engine for r in news_search_results if r.engine}))
            run.log(f"{feed_error}; using {len(news_search_results)} results from the "
                    f"{engines or 'web-search'} news query")
        else:
            run.warn(feed_error)

    if not docs:
        raise RuntimeError("No research material could be collected (website and public sources unreachable).")

    # Build the prompt with numbered documents.
    budget, parts = 32000, []
    for i, d in enumerate(docs, 1):
        d["id"] = f"D{i}"
        chunk = llm.clip(d["text"], 3500 if d["kind"] == "site" else 600)
        part = f"[{d['id']}] ({d['kind']}) {d['title']}\nURL: {d['url']}\n{chunk}\n"
        if sum(len(p) for p in parts) + len(part) > budget:
            break
        parts.append(part)
    fields = "\n".join(f"- {k}: {v}" for k, v in profile.PROFILE_FIELDS.items()
                       if k not in ("high_value_segments", "growth_priorities", "internal_data", "decisions_to_support"))
    prompt = f"""Build an initial company intelligence profile for {c['name']} ({c['url']}).

Profile fields:
{fields}

Rules:
- status "verified" ONLY when a document explicitly states it; give doc_id and a quote of 5-20 CONSECUTIVE words copied
  character-for-character from that document (no paraphrase, no ellipsis "…", no joining of separate sentences).
  The quote is machine-checked against the document; if you cannot copy an exact phrase, use status "assumed".
- status "assumed" for reasonable inferences (e.g. likely competitors, likely pain points, likely regulations); no quote needed.
- Several facts per field are allowed (one value per fact). Keep values concise and specific.
- For "keywords" give 8-15 short monitoring keywords/phrases specific to this business's problem space.
- For "known_competitors" only list companies named in the documents as verified; inferred ones as assumed.
- List research_gaps: what a founder interview must clarify.

Documents:
{''.join(parts)}"""
    out = llm.ask_json("profile_extract", prompt, ProfileOut, tier="smart")
    by_id = {d["id"]: d for d in docs}
    verified = assumed = downgraded = 0
    db.ex("DELETE FROM profile_facts WHERE company_id=? AND status!='founder'", [company_id])
    for f in out.facts:
        if f.field not in profile.PROFILE_FIELDS:
            continue
        status, src, ev = f.status, None, None
        if status == "verified":
            d = by_id.get((f.doc_id or "").strip("[] "))
            if d and _profile_quote_supported(f.quote, d["title"] + "\n" + d["text"]):
                src, ev = d["url"], f.quote
                verified += 1
            else:
                status = "assumed"
                downgraded += 1
        if status == "assumed":
            assumed += 1
        profile.upsert_fact(company_id, f.field, f.value, status, src, ev)
    settings_update = {"research_gaps": out.research_gaps[:10], "app_ids": sorted(app_ids)}
    if re.fullmatch(r"[A-Za-z]{2}", out.news_country_code or ""):
        settings_update["news_country"] = out.news_country_code.upper()
    profile.update_settings(company_id, settings_update)
    profile.set_stage(company_id, "researched")
    run.log(f"Profile: {verified} verified facts, {assumed} assumptions ({downgraded} claims downgraded because the quote "
            f"failed verification)")
    return {"verified_facts": verified, "assumed_facts": assumed, "downgraded": downgraded, "documents": len(docs)}
