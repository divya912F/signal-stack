"""Signal Stack construction: competitor discovery + source discovery, live probing and justification.

Nothing here is hard-coded per company. Candidates come from (a) web search results, (b) the founder's answers and
(c) model suggestions — and *every* candidate is fetched live and scored before it can be recommended.
"""
from __future__ import annotations

import json
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from typing import Literal, Optional
from urllib.parse import urlparse

from pydantic import BaseModel, Field

from . import db, extract, fetch, llm, profile, search
from .config import settings
from .runs import Run

AGGREGATOR_DOMAINS = {
    "wikipedia.org", "linkedin.com", "facebook.com", "twitter.com", "x.com", "instagram.com", "youtube.com",
    "medium.com", "quora.com", "reddit.com", "crunchbase.com", "g2.com", "capterra.com", "trustpilot.com",
    "glassdoor.com", "indeed.com", "ambitionbox.com", "tracxn.com", "zoominfo.com", "owler.com", "pitchbook.com",
    "similarweb.com", "getapp.com", "softwareadvice.com", "producthunt.com", "play.google.com", "apps.apple.com",
    "justdial.com", "yelp.com", "news.google.com", "bing.com", "duckduckgo.com", "google.com",
}

CATEGORIES = ("customers", "competitors", "market", "internal")


# ---------------------------------------------------------------- schemas
class Suggestion(BaseModel):
    name: str
    url: Optional[str] = None
    why: str = ""


class CompetitorPlan(BaseModel):
    queries: list[str] = Field(description="4-6 web search queries that would surface competitors/substitutes")
    suggestions: list[Suggestion] = Field(default_factory=list, description="up to 8 likely competitors from general knowledge (will be verified live)")


class Candidate(BaseModel):
    name: str
    url: Optional[str] = Field(default=None, description="official homepage if known")
    kind: Literal["direct", "substitute", "adjacent"] = "direct"
    evidence: list[str] = Field(default_factory=list, description="R-ids of search results naming it")
    origin: Literal["search", "founder", "suggested"] = "search"


class CandidateList(BaseModel):
    candidates: list[Candidate]


class CompetitorVerdict(BaseModel):
    id: str
    relevant: bool
    overlap: int = Field(ge=1, le=5, description="5 = same customers & same offer")
    kind: Literal["direct", "substitute", "adjacent"] = "direct"
    description: str = Field(description="what the competitor does, from its homepage excerpt")
    why_it_matters: str = Field(description="why monitoring it matters to the company — specific")
    news_query: str = Field(description="news search query that finds THIS company unambiguously, e.g. '\"Acme\" payroll'")


class CompetitorVerdicts(BaseModel):
    verdicts: list[CompetitorVerdict]


class CustomerPlan(BaseModel):
    pain_queries: list[str] = Field(description="3-6 short phrases customers would use describing their problem")
    subreddits: list[str] = Field(default_factory=list, description="up to 6 subreddit names (no r/) where these customers talk")
    forum_queries: list[str] = Field(default_factory=list, description="2-3 web queries to find forums/communities")
    stackexchange_sites: list[str] = Field(default_factory=list, description="up to 3 Stack Exchange site API names where these customers ask questions (e.g. 'travel', 'expatriates', 'academia', 'money', 'webapps'), only if genuinely relevant")
    hn_relevant: bool = False
    hn_queries: list[str] = Field(default_factory=list)


class Topic(BaseModel):
    topic: str
    type: Literal["regulatory", "industry", "economic", "technology", "market"]
    query: str = Field(description="news search query, 2-6 words, specific")
    why: str


class Authority(BaseModel):
    name: str
    url: str
    why: str


class MarketPlan(BaseModel):
    topics: list[Topic] = Field(description="5-8 market/regulatory topics that could materially affect the business")
    authorities: list[Authority] = Field(default_factory=list, description="4-8 official regulators, agencies, industry bodies or trade publications (homepage or news page URL)")


class SourceVerdict(BaseModel):
    id: str
    specific: int = Field(ge=1, le=5, description="relevance to the company's actual problem space")
    credible: int = Field(ge=1, le=5, description="reliability for the information being collected")
    keep: bool
    reason: str = Field(description="one sentence: why monitor this source for THIS company (or why not)")


class SourceVerdicts(BaseModel):
    verdicts: list[SourceVerdict]


# ---------------------------------------------------------------- probing
def recency_score(latest_iso: str | None, kind: str) -> float:
    if not latest_iso:
        return 3.0 if kind == "web" else 1.5
    try:
        age = (datetime.now(timezone.utc) - datetime.fromisoformat(latest_iso)).days
    except ValueError:
        return 2.0
    if age <= 7:
        return 5.0
    if age <= 30:
        return 4.0
    if age <= 90:
        return 3.0
    if age <= 365:
        return 2.0
    return 1.0


def probe(c: dict) -> dict:
    """Fetch a candidate live. Returns probe info: ok, blocked, http, items, latest, samples, feeds, note."""
    kind, url = c["kind"], c["url"]
    info = {"ok": False, "blocked": False, "http": None, "items": 0, "latest": None, "samples": [], "note": ""}
    try:
        if kind == "reddit":
            r = search.reddit_get(search.reddit_search_path(c["meta"]["subreddit"], c.get("query") or ""))
            info["http"] = r.status
            if r.ok:
                posts = [p["data"] for p in json.loads(r.text).get("data", {}).get("children", [])]
                info.update(ok=True, items=len(posts), samples=[p.get("title", "") for p in posts[:5]])
                if posts:
                    info["latest"] = extract.to_iso(datetime.fromtimestamp(posts[0].get("created_utc", 0), timezone.utc))
            else:
                info["note"] = r.error
            return info
        r = fetch.fetch(url, kind=search.fetch_kind_for(url))
        info["http"] = r.status
        if r.blocked:
            info.update(blocked=True, note="robots.txt disallows crawling")
            return info
        if not r.ok:
            info["note"] = r.error or f"HTTP {r.status}"
            return info
        if kind in ("rss", "news"):
            items = extract.parse_feed(r.text)
            dates = sorted([i.published for i in items if i.published], reverse=True)
            info.update(ok=True, items=len(items), latest=dates[0] if dates else None,
                        samples=[i.title for i in items[:6]])
            if not items:
                info["note"] = "feed returned no items"
        elif kind == "stackexchange":
            data = json.loads(r.text)
            qs = data.get("items", [])
            info.update(ok=True, items=len(qs), samples=[extract.html_to_text(q.get("title", "")) for q in qs[:5]],
                        latest=extract.to_iso(datetime.fromtimestamp(qs[0]["creation_date"], timezone.utc)) if qs else None)
            if data.get("quota_remaining") is not None and data["quota_remaining"] < 20:
                info["note"] = f"Stack Exchange API quota low ({data['quota_remaining']} left today)"
        elif kind == "hn":
            hits = json.loads(r.text).get("hits", [])
            info.update(ok=True, items=len(hits), latest=hits[0].get("created_at") if hits else None,
                        samples=[h.get("title") or (h.get("comment_text") or "")[:100] for h in hits[:5]])
        elif kind == "appstore":
            entries = json.loads(r.text).get("feed", {}).get("entry", [])
            entries = [e for e in entries if "im:rating" in e]
            info.update(ok=True, items=len(entries),
                        latest=extract.to_iso(entries[0].get("updated", {}).get("label")) if entries else None,
                        samples=[e.get("title", {}).get("label", "") for e in entries[:5]])
        else:  # web page
            if extract.looks_like_feed(r.text, r.content_type):
                items = extract.parse_feed(r.text)
                dates = sorted([i.published for i in items if i.published], reverse=True)
                info.update(ok=True, items=len(items), latest=dates[0] if dates else None,
                            samples=[i.title for i in items[:6]], became="rss")
                return info
            page = extract.parse_html(r.text, r.final_url or url)
            arts = extract.article_links(page)
            info.update(ok=True, items=len(arts), latest=page.published, samples=[a["text"] for a in arts[:6]] or [page.title],
                        feeds=page.feeds[:3], title=page.title, chars=len(page.text))
    except Exception as e:  # a bad candidate must never break discovery
        info["note"] = f"{type(e).__name__}: {str(e)[:150]}"
    return info


def _probe_all(cands: list[dict], run: Run) -> None:
    with ThreadPoolExecutor(max_workers=settings.crawl_workers) as pool:
        for c, info in zip(cands, pool.map(probe, cands)):
            c["probe"] = info
            if info.get("became") == "rss":
                c["kind"] = "rss"
    run.log(f"Probed {len(cands)} candidate sources live "
            f"({sum(1 for c in cands if c['probe']['ok'])} reachable, "
            f"{sum(1 for c in cands if c['probe']['blocked'])} blocked by robots.txt)")


# ---------------------------------------------------------------- evaluation + storage
def _existing_urls(company_id: int) -> set[str]:
    return {fetch.normalize_url(r["url"]) + "|" + (r["query"] or "")
            for r in db.q("SELECT url, query FROM sources WHERE company_id=? AND status!='removed'", [company_id])}


def evaluate_and_store(company_id: int, cands: list[dict], run: Run, origin: str = "discovered",
                       auto_approve: bool = False) -> list[int]:
    """Probe, score and store candidate sources. Returns new source ids."""
    seen = _existing_urls(company_id)
    uniq, keys = [], set()
    for c in cands:
        k = fetch.normalize_url(c["url"]) + "|" + (c.get("query") or "")
        if k in seen or k in keys:
            continue
        keys.add(k)
        uniq.append(c)
    if not uniq:
        return []
    _probe_all(uniq, run)
    ptext = profile.profile_text(company_id, 3500)
    live = [c for c in uniq if c["probe"]["ok"]]
    verdicts: dict[str, SourceVerdict] = {}
    for i in range(0, len(live), 10):
        batch = live[i:i + 10]
        lines = []
        for j, c in enumerate(batch):
            c["cid"] = f"C{i + j + 1}"
            p = c["probe"]
            lines.append(f"[{c['cid']}] category={c['category']} type={c['kind']} name={c['name']}\n  url={c['url']}"
                         f"{'  query=' + c['query'] if c.get('query') else ''}\n  proposed because: {c.get('hint', '')}\n"
                         f"  live check: {p['items']} items, latest={p['latest'] or 'unknown'}; sample titles: "
                         f"{' | '.join(s for s in p['samples'][:5] if s)[:500]}")
        prompt = f"""Evaluate candidate intelligence sources for this company. Judge from the LIVE sample titles, not the name alone.
{ptext}

Criteria: SPECIFIC (about this company's actual problem space/competitors/market), CREDIBLE (reliable for the type of
information — official/primary > established media > forums for customer voice), and useful for weekly monitoring.
Customer-community sources are valuable for authentic customer language even if not "authoritative".
Reject generic or off-topic sources (keep=false). The reason must mention the specific business problem or decision it informs.

Candidates:
{chr(10).join(lines)}"""
        out = llm.ask_json("source_evaluate", prompt, SourceVerdicts, tier="smart")
        for v in out.verdicts:
            verdicts[v.id.strip("[] ")] = v
    new_ids = []
    now = db.now_iso()
    for c in uniq:
        p = c["probe"]
        v = verdicts.get(c.get("cid", ""))
        rec = recency_score(p.get("latest"), c["kind"])
        if v:
            score = round(0.45 * v.specific + 0.30 * v.credible + 0.25 * rec, 2)
            recommended = int(v.keep and score >= 3.0)
            status = "approved" if (auto_approve and recommended) else "proposed"
            reason, spec, cred, why = v.reason, v.specific, v.credible, None
        elif p["ok"]:  # reachable, but the evaluator returned no verdict for it: leave for the founder to judge
            score, recommended, spec, cred = round(0.25 * rec, 2), 0, None, None
            status, reason = "proposed", c.get("hint", "")
            why = "not scored by the evaluator — review manually"
        else:
            score, recommended, spec, cred = 0, 0, None, None
            status = "rejected"
            reason = c.get("hint", "")
            why = "robots.txt disallows crawling" if p["blocked"] else f"unreachable: {p.get('note') or p.get('http')}"
        sid = db.insert("sources", {
            "company_id": company_id, "category": c["category"], "competitor_id": c.get("competitor_id"),
            "name": c["name"][:200], "url": c["url"], "kind": c["kind"], "query": c.get("query"),
            "reason": reason, "specific_score": spec, "credible_score": cred, "recent_score": rec, "score": score,
            "recommended": recommended, "status": status, "origin": origin,
            "probe_json": db.jdump({**p, "meta": c.get("meta", {})}),
            "health": "ok" if p["ok"] else ("blocked" if p["blocked"] else "failing"),
            "last_checked": now, "last_http_status": p.get("http"), "last_new_item_at": p.get("latest"),
            "status_reason": why, "created_at": now, "updated_at": now})
        new_ids.append(sid)
    run.log(f"Stored {len(new_ids)} sources: {sum(1 for c in uniq if verdicts.get(c.get('cid','')) and verdicts[c['cid']].keep)} recommended by evaluation")
    return new_ids


# ---------------------------------------------------------------- competitors
def _is_aggregator(url: str) -> bool:
    d = fetch.domain_of(url)
    return any(d == a or d.endswith("." + a) for a in AGGREGATOR_DOMAINS)


def discover_competitors(company_id: int, run: Run, status: str = "approved") -> list[int]:
    """status='proposed' is used when reassessing: new competitors then wait for the founder's approval."""
    c = profile.get_company(company_id)
    ptext = profile.profile_text(company_id, 5000)
    plan = llm.ask_json("competitor_plan", f"""Plan competitor discovery for this company.
{ptext}

Give 4-6 web search queries likely to surface direct competitors AND substitutes (e.g. "alternatives to X",
"best <category> for <segment> in <geography>", "X vs"). Suggestions from general knowledge are allowed but will be
verified by fetching their websites; include an official URL only if you are confident.""", CompetitorPlan)
    results: list[search.SearchResult] = []
    if search.web_search_providers():
        for qy in plan.queries[:6]:
            results += [r for r in search.web_search(qy, 8) if r.url and fetch.domain_of(r.url) != c["domain"]]
        run.log(f"Competitor search: {len(plan.queries[:6])} queries → {len(results)} results")
    else:
        run.warn("No web-search provider configured: competitor candidates come from founder answers and model "
                 "suggestions, each verified live")
    rlines = "\n".join(f"[R{i}] {r.title} — {r.url}\n     {r.snippet[:220]}" for i, r in enumerate(results[:45], 1))
    founder_named = [f["value"] for f in db.q("SELECT value FROM profile_facts WHERE company_id=? AND field='known_competitors'",
                                              [company_id])]
    sugg = "\n".join(f"- {s.name} ({s.url or 'url unknown'}): {s.why}" for s in plan.suggestions[:8])
    cands = llm.ask_json("competitor_candidates", f"""Identify competitor / substitute companies for {c['name']} ({c['domain']}).
{ptext}

Search results:
{rlines or '(none)'}

Named by the founder or our research: {', '.join(founder_named) or 'none'}
Model suggestions (unverified):
{sugg or 'none'}

Return up to 14 candidates. Each must be a real company/product (not a listicle site or directory). Set origin=search
with evidence R-ids when a search result names it, origin=founder when named by the founder, else origin=suggested.
Prefer the official homepage URL; leave url null if unknown. Exclude {c['name']} itself.""", CandidateList)
    found: list[dict] = []
    seen_domains = {c["domain"]}
    seen_domains |= {r["domain"] for r in db.q("SELECT domain FROM competitors WHERE company_id=? AND domain IS NOT NULL",
                                                [company_id])}
    for cand in cands.candidates[:14]:
        url = cand.url
        if (not url or _is_aggregator(url)) and search.web_search_providers():
            for r in search.web_search(f"{cand.name} official website", 5):
                if r.url and not _is_aggregator(r.url):
                    url = r.url
                    break
        if not url or _is_aggregator(url):
            run.log(f"Skipped candidate {cand.name}: no official website found")
            continue
        if not url.startswith("http"):
            url = "https://" + url
        home = f"{urlparse(url).scheme}://{urlparse(url).netloc}/"
        dom = fetch.domain_of(home)
        if dom in seen_domains:
            continue
        seen_domains.add(dom)
        ev_urls = [results[int(e.strip('R[] ')) - 1].url for e in cand.evidence
                   if e.strip('R[] ').isdigit() and 0 < int(e.strip('R[] ')) <= len(results)]
        found.append({"name": cand.name, "url": home, "domain": dom, "kind": cand.kind, "origin": cand.origin,
                      "evidence_url": ev_urls[0] if ev_urls else None})

    def _home(f: dict) -> dict:
        try:
            r, page, _ = extract.load_page(f["url"])
        finally:
            db.close()
        f["fetch_ok"], f["blocked"] = r.ok, r.blocked
        if r.ok and page is not None:
            f["page"] = page
            f["positioning"] = (page.title + (" — " + page.description if page.description else "")).strip()[:400]
            f["excerpt"] = (page.title + " — " + page.description + "\n" + page.text[:1500]).strip()
        else:
            f["excerpt"] = ""
        return f

    with ThreadPoolExecutor(max_workers=settings.crawl_workers) as pool:
        found = list(pool.map(_home, found))
    verifiable = [f for f in found if f["fetch_ok"] or (f["blocked"] and f["origin"] in ("search", "founder"))]
    run.log(f"Verifying {len(verifiable)} competitor candidates against their live websites")
    if not verifiable:
        run.warn("No competitor candidates could be verified")
        return []
    lines = []
    for i, f in enumerate(verifiable, 1):
        f["vid"] = f"K{i}"
        lines.append(f"[{f['vid']}] {f['name']} — {f['url']} (origin={f['origin']})\n"
                     f"{llm.clip(f['excerpt'], 1200) or '(homepage not crawlable — robots.txt; judge from search evidence)'}")
    verdicts = llm.ask_json("competitor_verify", f"""Decide which candidates are genuinely relevant competitors or substitutes.
{ptext}

Candidates with live homepage excerpts:
{chr(10).join(lines)}

overlap: 5 = same customers and same offer, 3 = partial overlap, 1 = barely related. relevant=false for unrelated
companies, directories, media sites or the company itself. why_it_matters must be specific to {c['name']}.""",
                            CompetitorVerdicts)
    vmap = {v.id.strip("[] "): v for v in verdicts.verdicts}
    keep = [(f, vmap[f["vid"]]) for f in verifiable if f["vid"] in vmap and vmap[f["vid"]].relevant]
    keep.sort(key=lambda fv: (-(fv[1].overlap), fv[0]["origin"] != "founder"))
    keep = keep[:10]
    ids = []
    for f, v in keep:
        cid = db.insert("competitors", {
            "company_id": company_id, "name": f["name"], "url": f["url"], "domain": f["domain"], "kind": v.kind,
            "description": v.description, "positioning": f.get("positioning"), "reason": v.why_it_matters,
            "overlap": v.overlap, "origin": {"search": "search", "founder": "founder"}.get(f["origin"], "llm_suggested_verified"),
            "evidence_url": f.get("evidence_url"), "status": status, "created_at": db.now_iso()})
        f["competitor_id"], f["verdict"] = cid, v
        ids.append(cid)
    run.log(f"Competitors identified: {', '.join(f['name'] for f, _ in keep)}")
    if len(keep) < 5:
        run.warn(f"Only {len(keep)} competitors could be verified (target 5–10)")
    _competitor_sources(company_id, [f for f, _ in keep], run)
    return ids


def _competitor_sources(company_id: int, comps: list[dict], run: Run, origin: str = "discovered") -> None:
    c = profile.get_company(company_id)
    country = c["settings"].get("news_country", "US")
    cands = []
    for f in comps:
        v = f.get("verdict")
        q = v.news_query if v else f'"{f["name"]}"'
        prov, nurl = search.news_feed(q, country, 30)
        base = {"category": "competitors", "competitor_id": f["competitor_id"]}
        cands.append({**base, "name": f"{f['name']} — news ({prov})", "url": nurl, "kind": "news", "query": q,
                      "hint": f"News coverage of competitor {f['name']}: launches, pricing, partnerships, funding, expansion"})
        page = f.get("page")
        cands.append({**base, "name": f"{f['name']} — website (change monitor)", "url": f["url"], "kind": "web",
                      "hint": f"Positioning and offer changes on {f['name']}'s homepage"})
        if page:
            feeds = list(page.feeds)
            for link in page.links:
                lt = (link["url"] + " " + link["text"]).lower()
                if fetch.domain_of(link["url"]) != f["domain"]:
                    m = re.search(r"apps\.apple\.com/.+/id(\d{6,})", link["url"])
                    if m:
                        cands.append({**base, "name": f"{f['name']} — App Store reviews",
                                      "url": search.appstore_reviews_url(m.group(1), country), "kind": "appstore",
                                      "hint": f"Customer reviews/complaints about {f['name']}'s app"})
                    continue
                if re.search(r"pricing|/plans|fees|price", lt):
                    cands.append({**base, "name": f"{f['name']} — pricing page", "url": link["url"], "kind": "web",
                                  "hint": f"Pricing/plan changes at {f['name']}"})
                elif re.search(r"career|jobs|hiring|join-us", lt):
                    cands.append({**base, "name": f"{f['name']} — careers page", "url": link["url"], "kind": "web",
                                  "hint": f"Hiring signals (new teams, markets, capabilities) at {f['name']}"})
                elif not feeds and re.search(r"/blog|/news|/press|newsroom", link["url"].lower()):
                    cands.append({**base, "name": f"{f['name']} — blog/news page", "url": link["url"], "kind": "web",
                                  "hint": f"Announcements and product updates published by {f['name']}"})
            for fu in feeds[:1]:
                cands.append({**base, "name": f"{f['name']} — blog/news feed", "url": fu, "kind": "rss",
                              "hint": f"Announcements and product updates published by {f['name']}"})
    # keep at most one page of each type per competitor
    dedup, seen = [], set()
    for cd in cands:
        key = (cd["competitor_id"], cd["name"].split(" — ")[-1])
        if key in seen:
            continue
        seen.add(key)
        dedup.append(cd)
    evaluate_and_store(company_id, dedup, run, origin=origin)


# ---------------------------------------------------------------- customers & market
def customer_candidates(company_id: int, run: Run) -> list[dict]:
    c = profile.get_company(company_id)
    country = c["settings"].get("news_country", "US")
    plan = llm.ask_json("customer_plan", f"""Plan where to listen to this company's CUSTOMERS discussing the problems it solves
(not mentions of the company). Think about who the customer is and where they ask questions, complain and compare options.
{profile.profile_text(company_id, 5000)}

Return pain_queries in customers' own words, real subreddit names that exist and are active, web queries to find
forums/communities, and whether Hacker News is relevant (only for tech/developer/startup audiences).""", CustomerPlan)
    cands: list[dict] = []
    if search.reddit_enabled():
        q = " OR ".join(f'"{p}"' if " " in p else p for p in plan.pain_queries[:4])
        for sub in plan.subreddits[:6]:
            sub = sub.strip().removeprefix("r/").strip("/ ")
            if re.fullmatch(r"[A-Za-z0-9_]{2,21}", sub):
                cands.append({"category": "customers", "name": f"r/{sub} — customer discussions", "kind": "reddit",
                              "url": f"https://www.reddit.com/r/{sub}/", "query": q, "meta": {"subreddit": sub},
                              "hint": f"Customers discussing: {', '.join(plan.pain_queries[:3])}"})
    else:
        run.warn("Reddit API credentials not set (REDDIT_CLIENT_ID/SECRET): Reddit communities skipped — reddit.com "
                 "disallows crawling without the API")
    for site in plan.stackexchange_sites[:3]:
        site = site.strip().lower().replace(".stackexchange.com", "").replace("https://", "")
        if re.fullmatch(r"[a-z0-9.\-]{2,40}", site):
            for pq in plan.pain_queries[:2]:
                cands.append({"category": "customers", "name": f"Stack Exchange {site} — \"{pq}\"", "kind": "stackexchange",
                              "url": search.stackexchange_url(site, pq), "query": pq, "meta": {"site": site},
                              "hint": f"Questions customers ask about '{pq}' on {site}.stackexchange (official API)"})
    if plan.hn_relevant:
        for hq in (plan.hn_queries or plan.pain_queries)[:2]:
            cands.append({"category": "customers", "name": f"Hacker News — \"{hq}\"", "kind": "hn",
                          "url": search.hn_search_url(hq), "query": hq, "hint": "Practitioner discussions of the problem"})
    if search.web_search_providers():
        for fq in plan.forum_queries[:3]:
            for r in search.web_search(fq, 6)[:4]:
                if r.url and not _is_aggregator(r.url) and fetch.domain_of(r.url) != c["domain"]:
                    cands.append({"category": "customers", "name": f"{fetch.domain_of(r.url)} — {r.title[:60]}",
                                  "kind": "web", "url": r.url, "hint": f"Community/forum found for '{fq}'"})
    for pq in plan.pain_queries[:3]:
        prov, url = search.news_feed(pq, country, 30)
        cands.append({"category": "customers", "name": f"Customer problem in the news — \"{pq}\"", "kind": "news",
                      "url": url, "query": pq, "hint": "Coverage of the customer problem itself (demand-side shifts)"})
    for app_id in c["settings"].get("app_ids", [])[:2]:
        cands.append({"category": "customers", "name": f"{c['name']} — App Store reviews", "kind": "appstore",
                      "url": search.appstore_reviews_url(app_id, country), "hint": "Direct customer feedback on the company's app"})
    return cands


def market_candidates(company_id: int, run: Run) -> list[dict]:
    c = profile.get_company(company_id)
    country = c["settings"].get("news_country", "US")
    plan = llm.ask_json("market_plan", f"""Plan MARKET intelligence monitoring for this company: regulatory, industry, economic,
technology and market developments that could materially change its demand, costs, operations or competition.
{profile.profile_text(company_id, 5000)}

Topics must be specific (e.g. a named regulation, programme, policy area or country-level change relevant to its
customers' markets) — not generic "industry news". Authorities: official regulators/agencies/industry bodies/trade
publications relevant to those topics; give the URL of their news/updates page if you know it, otherwise homepage.""",
                        MarketPlan)
    cands = []
    for t in plan.topics[:8]:
        prov, url = search.news_feed(t.query, country, 30)
        cands.append({"category": "market", "name": f"{t.type.title()}: {t.topic}", "kind": "news", "url": url,
                      "query": t.query, "hint": t.why})
    for a in plan.authorities[:8]:
        if a.url.startswith("http"):
            cands.append({"category": "market", "name": a.name, "kind": "web", "url": a.url, "hint": a.why})
    return cands


def build_stack(company_id: int, run: Run, auto_approve: bool = False) -> dict:
    profile.get_company(company_id)
    run.log("Discovering competitors and substitutes")
    comp_ids = discover_competitors(company_id, run)
    run.log("Discovering customer-voice sources")
    evaluate_and_store(company_id, customer_candidates(company_id, run), run, auto_approve=auto_approve)
    run.log("Discovering market & regulatory sources")
    evaluate_and_store(company_id, market_candidates(company_id, run), run, auto_approve=auto_approve)
    ensure_internal_source(company_id)
    if auto_approve:
        db.ex("UPDATE sources SET status='approved' WHERE company_id=? AND recommended=1 AND status='proposed'", [company_id])
    db.update("companies", company_id, {"profile_snapshot_json": db.jdump(profile.snapshot(company_id)),
                                        "updated_at": db.now_iso()})
    profile.set_stage(company_id, "stack_built")
    counts = {r["category"]: r["n"] for r in db.q(
        "SELECT category, COUNT(*) n FROM sources WHERE company_id=? AND recommended=1 GROUP BY category", [company_id])}
    return {"competitors": len(comp_ids), **{f"recommended_{k}": v for k, v in counts.items()}}


def ensure_internal_source(company_id: int) -> int:
    s = db.q1("SELECT id FROM sources WHERE company_id=? AND category='internal' AND kind='upload' AND url='internal://uploads'",
              [company_id])
    if s:
        return s["id"]
    now = db.now_iso()
    return db.insert("sources", {
        "company_id": company_id, "category": "internal", "name": "Internal uploads (CRM, feedback, transcripts, reports)",
        "url": "internal://uploads", "kind": "upload", "reason": "Founder-provided internal data: objections, lost deals, "
        "product requests and sales patterns that public sources cannot show", "specific_score": 5, "credible_score": 4,
        "recent_score": 3, "score": 4.3, "recommended": 1, "status": "approved", "origin": "upload", "health": "ok",
        "created_at": now, "updated_at": now})


def add_manual_source(company_id: int, url: str, category: str, name: str | None, reason: str | None,
                      run: Run) -> int | None:
    kind = "web"
    if "news.google.com/rss" in url or "gdeltproject" in url:
        kind = "news"
    elif re.search(r"(\.xml|/feed|/rss)", url):
        kind = "rss"
    ids = evaluate_and_store(company_id, [{"category": category, "name": name or fetch.domain_of(url), "url": url,
                                           "kind": kind, "hint": reason or "Added manually by the founder"}],
                             run, origin="manual")
    if ids:
        sid = ids[0]
        s = db.q1("SELECT * FROM sources WHERE id=?", [sid])
        vals = {"status": "approved" if s["status"] != "rejected" else "rejected"}
        if reason:
            vals["reason"] = f"{reason} (founder) — evaluator: {s['reason']}"
        db.update("sources", sid, vals)
        return sid
    return None
