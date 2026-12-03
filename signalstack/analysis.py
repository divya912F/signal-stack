"""Intelligence analysis: triage → enrichment → per-development analysis (facts vs interpretation) → customer
themes → deterministic ranking. Every signal must be backed by a quote that is verified against stored text."""
from __future__ import annotations

import re
from typing import Literal, Optional

from pydantic import BaseModel, Field

from . import db, extract, fetch, llm, profile, ranking
from .config import settings
from .runs import Run
from .textutil import keyword_score, quote_in_text


class TriageItem(BaseModel):
    id: str
    relevance: int = Field(ge=0, le=5, description="0 = unrelated to the company, 5 = directly about its business")
    significance: int = Field(ge=0, le=5, description="0 = trivial/generic, 5 = a material development")
    competitor: Optional[str] = None


class Triage(BaseModel):
    items: list[TriageItem]


class Analysis(BaseModel):
    id: str
    significant: bool = Field(description="false if on reading it is generic/irrelevant")
    headline: str = Field(description="neutral factual headline, max 14 words")
    what_happened: str = Field(description="FACTS ONLY as stated by the source, 1-3 sentences, no opinion")
    event_date: Optional[str] = Field(default=None, description="date of the event if stated (YYYY-MM-DD)")
    evidence_quotes: list[str] = Field(description="1-3 short quotes copied VERBATIM from the record text")
    is_primary_source: bool = Field(description="true if the record is published by the entity itself or an official body")
    competitor_name: Optional[str] = None
    business_area: str = Field(description="e.g. pricing, product, acquisition/marketing, partnerships, operations, regulation/compliance, hiring, customer experience")
    signal_type: Literal["opportunity", "threat", "neutral"]
    relevance: int = Field(ge=1, le=5)
    impact: int = Field(ge=1, le=5)
    urgency: int = Field(ge=1, le=5, description="5 = act this week")
    why_it_matters: str = Field(description="OUR INTERPRETATION: the specific implication for this company (2-3 sentences)")
    suggested_action: str = Field(description="a concrete consideration for this company, not generic advice")


class Analyses(BaseModel):
    analyses: list[Analysis]


class Quote(BaseModel):
    record_id: str
    quote: str


class Theme(BaseModel):
    theme: str
    kind: Literal["complaint", "question", "unmet_need", "alternative_considered", "expectation", "praise"]
    sentiment: Literal["negative", "mixed", "positive"]
    description: str = Field(description="what customers are saying (facts from the posts)")
    quotes: list[Quote] = Field(description="2-4 verbatim customer quotes with their record ids")
    record_ids: list[str] = Field(description="all record ids that express this theme")
    why_it_matters: str
    suggested_action: str
    relevance: int = Field(ge=1, le=5)
    impact: int = Field(ge=1, le=5)
    urgency: int = Field(ge=1, le=5)


class Themes(BaseModel):
    themes: list[Theme]


def _rid(s: str) -> int | None:
    s = str(s).strip("[] ").upper().removeprefix("R").removeprefix("#")
    return int(s) if s.isdigit() else None


def triage(company_id: int, run: Run) -> list[dict]:
    recs = db.q("SELECT r.*, s.name AS source_name, s.kind AS source_kind FROM records r LEFT JOIN sources s ON s.id=r.source_id "
                "WHERE r.company_id=? AND r.analysed=0 AND r.canonical_id IS NULL AND r.category!='internal' "
                "ORDER BY r.discovered_at DESC", [company_id])
    if not recs:
        return []
    kws = profile.keywords(company_id)
    comps = [c["name"] for c in db.q("SELECT name FROM competitors WHERE company_id=? AND status='approved'", [company_id])]
    for r in recs:
        r["kw"] = keyword_score((r["title"] or "") + " " + (r["text"] or "")[:1500], kws + comps)
    recs.sort(key=lambda r: -r["kw"])
    if len(recs) > settings.max_triage_records:
        skipped = recs[settings.max_triage_records:]
        run.warn(f"{len(skipped)} lower-keyword-match records deferred to the next run (triage cap)")
        recs = recs[: settings.max_triage_records]
    ptext = profile.profile_text(company_id, 2500, include_answers=False)
    kept = []
    for i in range(0, len(recs), 20):
        batch = recs[i:i + 20]
        lines = [f"[R{r['id']}] ({r['category']}; {r['source_name']}) {r['title']}\n    {llm.clip((r['text'] or '').replace(chr(10), ' '), 280)}"
                 for r in batch]
        out = llm.ask_json("triage", f"""Triage newly collected items for this company. Score how RELEVANT each is to the company
and how SIGNIFICANT (material, decision-relevant) it is. Generic news, listicles, ads and unrelated items score low.
Competitors monitored: {', '.join(comps) or 'none'}
{ptext}

Items:
{chr(10).join(lines)}""", Triage, tier="fast")
        scores = {_rid(t.id): t for t in out.items}
        for r in batch:
            t = scores.get(r["id"])
            rel, sig = (t.relevance, t.significance) if t else (0, 0)
            db.update("records", r["id"], {"triage_json": db.jdump({"relevance": rel, "significance": sig,
                                                                     "competitor": t.competitor if t else None})})
            if rel >= 3:
                db.ex("UPDATE sources SET items_relevant=items_relevant+1 WHERE id=?", [r["source_id"]])
            if rel >= 3 and (sig >= 2 or r["category"] == "customers"):
                r["rel"], r["sig"] = rel, sig
                kept.append(r)
            else:
                db.update("records", r["id"], {"analysed": 1})
    run.log(f"Triage: {len(recs)} records reviewed, {len(kept)} relevant")
    return kept


def enrich(rec: dict) -> dict:
    """Short records (news snippets) — try to read the full article, respecting robots.txt."""
    if len(rec.get("text") or "") >= 500 or rec.get("kind") != "new" or rec.get("source_kind") in ("reddit", "hn", "appstore", "stackexchange"):
        return rec
    r = fetch.fetch(rec["url"])
    if r.ok and "news.google.com" not in (r.final_url or ""):
        p = extract.parse_html(r.text, r.final_url or rec["url"])
        if len(p.text) > 500:
            rec["text"] = ((rec["text"] or "") + "\n\n" + p.text)[:20000]
            vals = {"text": rec["text"]}
            if not rec.get("published_at") and p.published:
                vals["published_at"] = rec["published_at"] = p.published
            if r.final_url and r.final_url != rec["url"]:
                vals["url"] = rec["url"] = r.final_url
                vals["publisher_domain"] = rec["publisher_domain"] = fetch.domain_of(r.final_url)
            db.update("records", rec["id"], vals)
    return rec


def _store_signal(company_id: int, run: Run, rec: dict, a: Analysis, source: dict | None) -> int | None:
    text = (rec.get("title") or "") + "\n" + (rec.get("text") or "")
    ev = [{"quote": q, "record_id": rec["id"], "verified": quote_in_text(q, text)} for q in a.evidence_quotes[:3]]
    vq = sum(1 for e in ev if e["verified"])
    if vq == 0 and not quote_in_text(a.headline, rec.get("title")) and len(text) > 200:
        run.log(f"Discarded analysis of record {rec['id']}: no quote could be matched to the stored text")
        return None
    comp = None
    name = a.competitor_name or (db.jload(rec.get("triage_json"), {}) or {}).get("competitor")
    if source and source.get("competitor_id"):
        comp = db.q1("SELECT id, name FROM competitors WHERE id=?", [source["competitor_id"]])
    elif name:
        comp = db.q1("SELECT id, name FROM competitors WHERE company_id=? AND lower(name)=lower(?)", [company_id, name])
    cred = ranking.source_credibility(source, rec)
    # "Primary" is only accepted when the record really comes from the entity/official body itself:
    # a page/feed we monitor directly, or an official domain — never from a news-search aggregation.
    rec_dom = rec.get("publisher_domain") or fetch.domain_of(rec.get("url") or "")
    primary = a.is_primary_source and (
        ((source or {}).get("kind") in ("web", "rss") and fetch.domain_of((source or {}).get("url") or "") == rec_dom)
        or ranking.is_official(rec_dom))
    a.is_primary_source = primary
    sig = {
        "company_id": company_id, "record_id": rec["id"], "run_id": run.id, "category": rec["category"],
        "competitor_id": comp["id"] if comp else None, "competitor_name": comp["name"] if comp else a.competitor_name,
        "headline": a.headline, "what_happened": a.what_happened, "event_date": (a.event_date if re.fullmatch(r"\d{4}-\d{2}-\d{2}", (a.event_date or "").strip()) else None)
        or rec.get("published_at"),
        "evidence_json": db.jdump(ev), "interpretation": a.why_it_matters, "business_area": a.business_area,
        "signal_type": a.signal_type, "suggested_action": a.suggested_action, "relevance": a.relevance,
        "impact": a.impact, "urgency": a.urgency, "source_credibility": cred,
        "evidence_strength": ranking.evidence_strength(vq, len(rec.get("text") or ""), a.is_primary_source),
        "recency": ranking.recency(rec.get("published_at"), rec.get("discovered_at")),
        "novelty": ranking.novelty(company_id, a.headline, run.id),
        "verification": ranking.verification_label(rec["category"], (source or {}).get("kind"), vq, a.is_primary_source,
                                                   cred, rec.get("publisher")),
        "created_at": db.now_iso(),
    }
    sig["score"], sig["score_explanation"] = ranking.score(sig)
    return db.insert("signals", sig)


def deep_analyse(company_id: int, run: Run, recs: list[dict]) -> int:
    if not recs:
        return 0
    recs = sorted(recs, key=lambda r: -(r["rel"] * r.get("sig", 1)))[: settings.max_deep_analysis]
    ptext = profile.profile_text(company_id, 4500)
    sources = {s["id"]: s for s in db.q("SELECT * FROM sources WHERE company_id=?", [company_id])}
    made = 0
    for i in range(0, len(recs), 3):
        batch = [enrich(r) for r in recs[i:i + 3]]
        blocks = []
        for r in batch:
            s = sources.get(r["source_id"]) or {}
            blocks.append(f"[R{r['id']}] category={r['category']} source={s.get('name')} publisher={r.get('publisher')}\n"
                          f"published={r.get('published_at') or 'unknown'} url={r['url']}\nTITLE: {r['title']}\n"
                          f"TEXT:\n{llm.clip(r['text'], 3500)}")
        out = llm.ask_json("analyse", f"""Analyse these developments for the company below. For each record:
- what_happened: FACTS ONLY as reported (who, what, when). No speculation.
- evidence_quotes: copy 1-3 short phrases VERBATIM from the record text (they will be machine-checked).
- why_it_matters: OUR INTERPRETATION — the specific implication for this company's customers, offer, pricing, growth
  priorities or decisions (reference them). If it has no real implication, set significant=false.
- suggested_action: something this company could concretely do or check this week; never generic advice.
- urgency 5 = needs action this week; impact 5 = could materially change revenue/costs/positioning.

Company:
{ptext}

Records:
{chr(10).join(blocks)}""", Analyses, tier="smart")
        amap = {_rid(a.id): a for a in out.analyses}
        for r in batch:
            a = amap.get(r["id"])
            if a and a.significant:
                if _store_signal(company_id, run, r, a, sources.get(r["source_id"])):
                    made += 1
            db.update("records", r["id"], {"analysed": 1})
    run.log(f"Deep analysis: {made} significant developments from {len(recs)} candidates")
    return made


def customer_themes(company_id: int, run: Run, recs: list[dict]) -> int:
    recs = [r for r in recs if r["category"] == "customers"][:60]
    if len(recs) < 2:
        for r in recs:
            r["sig"] = max(r.get("sig", 1), 1)
        return deep_analyse(company_id, run, recs) if recs else 0
    blocks = [f"[R{r['id']}] ({r.get('publisher') or r.get('source_name')}, {(r.get('published_at') or '')[:10]}) "
              f"{r['title']}\n{llm.clip(r['text'], 700)}" for r in recs]
    out = llm.ask_json("customer_themes", f"""Group these customer-voice items into recurring THEMES: complaints, questions,
unmet needs, alternatives considered, expectations (and notable praise). Focus on the customer's PROBLEM, in their words.
A theme needs at least one item; prefer themes that recur. Quotes must be copied verbatim from the item text.

Company:
{profile.profile_text(company_id, 3500)}

Items:
{chr(10).join(blocks)}""", Themes, tier="smart")
    by_id = {r["id"]: r for r in recs}
    sources = {s["id"]: s for s in db.q("SELECT * FROM sources WHERE company_id=?", [company_id])}
    made = 0
    for t in out.themes:
        ids = [i for i in (_rid(x) for x in t.record_ids) if i in by_id]
        ev = []
        for q in t.quotes[:4]:
            rid = _rid(q.record_id)
            if rid in by_id:
                r = by_id[rid]
                ev.append({"quote": q.quote, "record_id": rid,
                           "verified": quote_in_text(q.quote, (r["title"] or "") + "\n" + (r["text"] or ""))})
        vq = sum(1 for e in ev if e["verified"])
        if not vq:
            run.log(f"Discarded customer theme '{t.theme}': quotes not found in stored posts")
            continue
        ids = list(dict.fromkeys([e["record_id"] for e in ev if e["verified"]] + ids))
        first = by_id[ids[0]]
        src = sources.get(first["source_id"])
        dates = sorted([by_id[i].get("published_at") for i in ids if by_id[i].get("published_at")], reverse=True)
        cred = ranking.source_credibility(src, first)
        sig = {
            "company_id": company_id, "record_id": first["id"], "related_record_ids": db.jdump(ids), "run_id": run.id,
            "category": "customers", "headline": f"{t.theme} ({t.kind.replace('_', ' ')}, {t.sentiment})",
            "what_happened": f"{len(ids)} customer item(s) in this period: {t.description}",
            "event_date": dates[0] if dates else None, "evidence_json": db.jdump(ev), "interpretation": t.why_it_matters,
            "business_area": "customer experience", "signal_type": "threat" if t.sentiment == "negative" else "opportunity",
            "suggested_action": t.suggested_action, "relevance": t.relevance, "impact": t.impact, "urgency": t.urgency,
            "source_credibility": cred, "evidence_strength": ranking.evidence_strength(vq, 1000, False, len(ids)),
            "recency": ranking.recency(dates[0] if dates else None, first.get("discovered_at")),
            "novelty": ranking.novelty(company_id, t.theme, run.id),
            "verification": f"customer-reported — {len(ids)} item(s), {vq} quote(s) verified", "is_theme": 1,
            "created_at": db.now_iso()}
        sig["score"], sig["score_explanation"] = ranking.score(sig)
        db.insert("signals", sig)
        made += 1
    for r in recs:
        db.update("records", r["id"], {"analysed": 1})
    run.log(f"Customer themes: {made} themes from {len(recs)} customer items")
    return made


def analyse_company(company_id: int, run: Run) -> dict:
    kept = triage(company_id, run)
    cust = [r for r in kept if r["category"] == "customers"]
    other = [r for r in kept if r["category"] != "customers"]
    n1 = deep_analyse(company_id, run, other)
    n2 = customer_themes(company_id, run, cust)
    return {"relevant_records": len(kept), "signals": n1, "customer_themes": n2}
