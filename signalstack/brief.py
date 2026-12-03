"""Monday Morning Brief generation.

Category sections are rendered deterministically from stored, ranked signals (facts, evidence, interpretation kept
apart). The model only writes the cross-cutting synthesis (executive summary, opportunities, risks, actions, watch
list), and every synthesis item must cite signal IDs that exist — uncited or mis-cited items are removed and the
removal is reported in the brief's quality notes."""
from __future__ import annotations

import re
import smtplib
from datetime import datetime, timedelta, timezone
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from typing import Literal

import markdown as md
from pydantic import BaseModel, Field

from . import db, llm, profile
from .config import settings
from .runs import Run

CAT_LIMIT = {"customers": 6, "competitors": 8, "market": 8, "internal": 6}
CAT_TITLE = {"customers": "Customer Signals", "competitors": "Competitor Intelligence", "market": "Market Intelligence",
             "internal": "Internal Business Intelligence"}


class Cited(BaseModel):
    signal_ids: list[str] = Field(description="IDs like S3 from the signal list; at least one")


class ExecItem(Cited):
    headline: str
    detail: str = Field(description="1-2 sentences: the development and what it means for the company")


class Opportunity(Cited):
    title: str
    evidence: str
    impact: str
    next_step: str
    priority: Literal["High", "Medium", "Low"]


class Risk(Cited):
    title: str
    possible_impact: str
    urgency: Literal["High", "Medium", "Low"]


class ActionItem(Cited):
    action: str = Field(description="specific action for this week")
    reason: str
    owner: str = Field(description="suggested owner role, e.g. Founder/CEO, Head of Growth, Product lead")
    priority: int = Field(ge=1, le=10)


class WatchItem(Cited):
    item: str
    why: str


class SectionNotes(BaseModel):
    customers: str = ""
    competitors: str = ""
    market: str = ""
    internal: str = ""


class Synthesis(BaseModel):
    executive_summary: list[ExecItem] = Field(description="up to 5 most important developments")
    opportunities: list[Opportunity] = Field(description="at least 3 if the evidence supports it; never invent")
    risks: list[Risk]
    actions: list[ActionItem] = Field(description="3-7 prioritised actions for this week")
    watch: list[WatchItem] = Field(description="early developments to keep monitoring")
    section_notes: SectionNotes = Field(default_factory=SectionNotes, description="1-2 sentence synthesis per category citing [S#]")


# --- guard against generic advice (an explicit failure condition of the assignment) -------------------------
GENERIC_PATTERNS = [r"monitor (the )?(market|competitors|competition|trends)", r"keep an eye", r"stay (ahead|informed|updated|agile)",
                    r"leverage social media", r"improve (the )?customer experience", r"enhance (your |our |the )?brand",
                    r"focus on innovation", r"invest in marketing", r"conduct (a |more )?market research", r"explore partnerships",
                    r"strengthen (your |our |the )?online presence", r"continue to monitor", r"be proactive",
                    r"diversify (your |our )?offerings", r"build brand awareness", r"optimi[sz]e (your |our )?marketing"]
_STOP = set("""about above after again against also among because been before being below between both could does doing during
each from further have having into itself more most other over same should some such than that their them then there these
they this those through under until very were what when where which while will with would your this week company companies
business market customers customer new news report reports said says update""".split())


class Rewrite(BaseModel):
    index: int
    drop: bool = False
    text: str = Field(default="", description="rewritten, specific action/opportunity text (empty if drop)")


class Rewrites(BaseModel):
    items: list[Rewrite]


def _tokens(text: str) -> set[str]:
    return {w for w in re.findall(r"[a-z0-9][a-z0-9\-]{3,}", (text or "").lower()) if w not in _STOP}


def is_generic(text: str, cited: list[dict], names: list[str]) -> bool:
    """Generic = matches a stock-advice pattern, or shares no concrete term with its cited evidence and names no
    company/competitor."""
    t = (text or "").lower()
    if any(re.search(p, t) for p in GENERIC_PATTERNS):
        return True
    if any(n and n.lower() in t for n in names):
        return False
    evidence = set().union(*[_tokens(f"{c['headline']} {c['what_happened']}") for c in cited]) if cited else set()
    return not (_tokens(text) & evidence)


def _period(company_id: int) -> tuple[str, str]:
    c = profile.get_company(company_id)
    prev = db.q1("SELECT created_at FROM briefs WHERE company_id=? ORDER BY id DESC LIMIT 1", [company_id])
    end = db.now_iso()
    start = prev["created_at"] if prev else (datetime.now(timezone.utc) - timedelta(days=int(c["settings"].get("lookback_days", 30)))).replace(microsecond=0).isoformat()
    return start, end


def _coverage(company_id: int, start: str) -> dict:
    cov = {}
    for cat in CAT_TITLE:
        srcs = db.q("SELECT * FROM sources WHERE company_id=? AND category=? AND status='approved'", [company_id, cat])
        checked = db.q1("SELECT COUNT(DISTINCT sc.source_id) n, COALESCE(SUM(sc.items_new),0) items FROM source_checks sc "
                        "JOIN sources s ON s.id=sc.source_id WHERE s.company_id=? AND s.category=? AND sc.checked_at>=?",
                        [company_id, cat, start])
        failing = [s["name"] for s in srcs if s["health"] in ("failing", "dead", "blocked")]
        reviewed = db.q("SELECT triage_json FROM records WHERE company_id=? AND category=? AND discovered_at>? "
                        "AND triage_json IS NOT NULL", [company_id, cat, start])
        set_aside = sum(1 for r in reviewed if (lambda t: t.get("relevance", 0) < 3 or t.get("significance", 0) < 2)(
            db.jload(r["triage_json"], {}) or {}))
        cov[cat] = {"approved": len(srcs), "checked": checked["n"], "new_items": checked["items"], "failing": failing,
                    "set_aside": set_aside}
    return cov


def _ids(item: Cited, valid: dict[str, dict]) -> list[str]:
    out = []
    for s in item.signal_ids:
        m = re.search(r"\d+", str(s))
        if m and f"S{m.group()}" in valid:
            out.append(f"S{m.group()}")
    return list(dict.fromkeys(out))


def _cite(ids: list[str]) -> str:
    return "".join(f"[{i}]" for i in ids)


def _fix_inline(text: str, valid: dict) -> str:
    out = re.sub(r"\[S(\d+)\]", lambda m: m.group(0) if f"S{m.group(1)}" in valid else "", text or "")
    return re.sub(r"\s+([.,;:])", r"\1", out).strip()


def _evidence_lines(sig: dict, recs: dict[int, dict]) -> list[str]:
    ev = db.jload(sig["evidence_json"], [])
    lines = []
    for e in ev[:3]:
        if not e.get("verified"):
            continue
        r = recs.get(e["record_id"])
        if r:
            date = (r.get("published_at") or "")[:10] or "date n/a"
            link = r["url"] if not r["url"].startswith("internal://") else None
            src = f"[{r.get('publisher') or 'source'}]({link})" if link else f"{r.get('title')}"
            lines.append(f"“{e['quote'].strip()}” — {src}, {date}")
    return lines


def generate(company_id: int, run: Run) -> int:
    c = profile.get_company(company_id)
    start, end = _period(company_id)
    sigs = db.q("SELECT * FROM signals WHERE company_id=? AND created_at>? AND created_at<=? ORDER BY score DESC",
                [company_id, start, end])
    by_cat: dict[str, list[dict]] = {k: [] for k in CAT_TITLE}
    for s in sigs:
        if len(by_cat.setdefault(s["category"], [])) < CAT_LIMIT.get(s["category"], 6):
            by_cat[s["category"]].append(s)
    selected = [s for cat in CAT_TITLE for s in by_cat[cat]]
    valid: dict[str, dict] = {}
    for i, s in enumerate(sorted(selected, key=lambda s: -s["score"]), 1):
        s["sid"] = f"S{i}"
        valid[s["sid"]] = s
    rec_ids = set()
    for s in selected:
        rec_ids.add(s["record_id"])
        for e in db.jload(s["evidence_json"], []):
            rec_ids.add(e.get("record_id"))
    recs = {r["id"]: r for r in db.q(f"SELECT * FROM records WHERE id IN ({','.join('?' * len(rec_ids)) or 'NULL'})",
                                     list(rec_ids))} if rec_ids else {}
    coverage = _coverage(company_id, start)
    run.log(f"Brief: {len(sigs)} signals in period, {len(selected)} selected")

    synth = Synthesis(executive_summary=[], opportunities=[], risks=[], actions=[], watch=[])
    dropped = 0
    quality: dict = {"uncited": 0, "rewritten": 0, "generic_removed": 0}
    if selected:
        lines = [f"[{s['sid']}] ({s['category']}{', ' + s['competitor_name'] if s.get('competitor_name') else ''}; "
                 f"{s['signal_type']}; urgency {s['urgency']}/5; score {s['score']}; {s['verification']})\n"
                 f"  FACT: {s['headline']} — {s['what_happened']}\n  ANALYSIS: {s['interpretation']}\n"
                 f"  CONSIDER: {s['suggested_action']}" for s in valid.values()]
        synth = llm.ask_json("brief_synthesis", f"""Write the cross-cutting part of a Monday Morning Intelligence Brief for the
founder/CEO of {c['name']}. Use ONLY the signals below and cite their IDs in signal_ids for every item. Prioritise what
changes decisions this week, tied to the company's priorities and the decisions it wants support with. Do not invent
developments, numbers or sources. If the evidence supports fewer than 3 opportunities, return fewer. Actions must be
specific to {c['name']} (no generic advice like "monitor the market" or "improve marketing").

Company profile:
{profile.profile_text(company_id, 4500)}

Signals ({start[:10]} → {end[:10]}):
{chr(10).join(lines)}""", Synthesis, tier="smart", temperature=0.3, use_cache=False)
        for field in ("executive_summary", "opportunities", "risks", "actions", "watch"):
            kept = []
            for item in getattr(synth, field):
                ids = _ids(item, valid)
                if ids:
                    item.signal_ids = ids
                    kept.append(item)
                else:
                    dropped += 1
            setattr(synth, field, kept)
        synth.executive_summary = synth.executive_summary[:5]
        quality = _fix_generic(c, synth, valid, run, quality)
        synth.actions.sort(key=lambda a: a.priority)
    quality["uncited"] = dropped
    md_text = _render(c, start, end, by_cat, valid, recs, synth, coverage, quality)
    html = to_html(md_text, f"Monday Brief — {c['name']}")
    data = {"synthesis": synth.model_dump(), "signal_map": {k: v["id"] for k, v in valid.items()}, "coverage": coverage,
            "counts": {k: len(v) for k, v in by_cat.items()}}
    bid = db.insert("briefs", {"company_id": company_id, "run_id": run.id, "period_start": start, "period_end": end,
                               "title": f"Monday Morning Brief — {c['name']} — {end[:10]}", "markdown": md_text,
                               "html": html, "data_json": db.jdump(data),
                               "validation_json": db.jdump({"uncited_items_removed": dropped, **quality,
                                                            "signals_in_period": len(sigs)}),
                               "status": "ready", "created_at": end})
    for a in synth.actions:
        db.insert("actions", {"brief_id": bid, "company_id": company_id, "priority": a.priority, "action": a.action,
                              "reason": a.reason, "owner": a.owner, "signal_ids": db.jdump(a.signal_ids),
                              "status": "open", "updated_at": db.now_iso()})
    profile.set_stage(company_id, "monitoring")
    run.log(f"Brief #{bid} saved ({dropped} uncited synthesis items removed)")
    return bid


def _fix_generic(c: dict, synth: Synthesis, valid: dict, run: Run, quality: dict) -> dict:
    names = [c["name"]] + [k["name"] for k in db.q("SELECT name FROM competitors WHERE company_id=?", [c["id"]])]
    flagged = []
    for field, attr in (("actions", "action"), ("opportunities", "title")):
        for i, item in enumerate(getattr(synth, field)):
            text = getattr(item, attr) + (" " + item.next_step if field == "opportunities" else "")
            if is_generic(text, [valid[x] for x in item.signal_ids], names):
                flagged.append((field, attr, i, item))
    if not flagged:
        return quality
    lines = []
    for n, (field, attr, i, item) in enumerate(flagged):
        ev = "; ".join(f"[{x}] {valid[x]['headline']} — {valid[x]['what_happened']}" for x in item.signal_ids)
        lines.append(f"{n}. ({field}) {getattr(item, attr)}\n   evidence: {ev}")
    try:
        out = llm.ask_json("brief_rewrite", f"""These recommendations for {c['name']} are too generic. Rewrite each so it is
specific to {c['name']} and to its cited evidence (name the development, the affected offer/segment and a concrete
step). If no specific recommendation follows from the evidence, set drop=true.

{chr(10).join(lines)}""", Rewrites, tier="smart", use_cache=False)
        rewrites = {r.index: r for r in out.items}
    except Exception as e:
        run.warn(f"Could not rewrite generic recommendations: {e}")
        rewrites = {}
    remove: dict[str, set[int]] = {}
    for n, (field, attr, i, item) in enumerate(flagged):
        r = rewrites.get(n)
        if r and not r.drop and r.text and not is_generic(r.text, [valid[x] for x in item.signal_ids], names):
            setattr(item, attr, r.text.strip())
            quality["rewritten"] += 1
        else:
            remove.setdefault(field, set()).add(i)
            quality["generic_removed"] += 1
    for field, idx in remove.items():
        setattr(synth, field, [x for j, x in enumerate(getattr(synth, field)) if j not in idx])
    run.log(f"Specificity check: {quality['rewritten']} generic recommendation(s) rewritten, {quality['generic_removed']} removed")
    return quality


def _signal_block(s: dict, recs: dict) -> str:
    badge = f"`{s['signal_type']}` · urgency {int(s['urgency'] or 0)}/5 · impact {int(s['impact'] or 0)}/5 · score {s['score']:.0f} · {s['verification']}"
    out = [f"#### {s['headline']} [{s['sid']}]", badge, "",
           f"- **What happened (source facts):** {s['what_happened']}"]
    for ln in _evidence_lines(s, recs):
        out.append(f"- **Evidence:** {ln}")
    out += [f"- **Analysis — why it matters to us:** {s['interpretation']}",
            f"- **Consider:** {s['suggested_action']}", ""]
    return "\n".join(out)


def _render(c, start, end, by_cat, valid, recs, synth: Synthesis, coverage, quality) -> str:
    L = [f"# Monday Morning Brief — {c['name']}",
         f"**Period:** {start[:10]} → {end[:10]} · **Generated:** {end[:16].replace('T', ' ')} UTC · "
         f"**Signals reviewed:** {len(valid)}", "",
         "> **How to read this brief.** *Facts* are what a source reported (with a verbatim quote and link in the "
         "Source Appendix, `[S#]`). *Analysis* is the system's interpretation for "
         f"{c['name']}. Verification labels describe the source, not AI confidence.", ""]
    L.append("## 1. Executive Summary")
    if synth.executive_summary:
        for i, e in enumerate(synth.executive_summary, 1):
            L.append(f"{i}. **{e.headline}** — {e.detail} {_cite(e.signal_ids)}")
    else:
        L.append("_No meaningful developments were detected in this period. Nothing has been added to fill the space._")
    L.append("")
    for n, cat in enumerate(("customers", "competitors", "market", "internal"), 2):
        L.append(f"## {n}. {CAT_TITLE[cat]}")
        note = _fix_inline(getattr(synth.section_notes, cat, ""), valid)
        items = by_cat.get(cat) or []
        cov = coverage[cat]
        if not items:
            if cat == "internal" and cov["approved"] and not db.q1("SELECT 1 FROM uploads WHERE company_id=?", [c["id"]]):
                L.append("_No internal data has been uploaded yet — upload CRM exports, call transcripts or feedback "
                         "(CSV, Excel, PDF, text) to populate this section._")
            else:
                L.append(f"_No meaningful {CAT_TITLE[cat].lower()} developments detected this period "
                         f"({cov['checked']} of {cov['approved']} approved sources checked, {cov['new_items']} new items reviewed)._")
            L.append("")
            continue
        if note:
            L += [note, ""]
        if cat == "customers":
            sents = [m.group(1) for x in items if (m := re.search(r", (negative|mixed|positive)\)$", x["headline"]))]
            if sents:
                L += [f"**Sentiment across customer themes:** {sents.count('negative')} negative · {sents.count('mixed')} "
                      f"mixed · {sents.count('positive')} positive.", ""]
        if cov.get("set_aside"):
            L += [f"_{cov['set_aside']} other item(s) in this category were reviewed and set aside as general or "
                  "not material to the business._", ""]
        if cat == "competitors":
            groups: dict[str, list] = {}
            for s in items:
                groups.setdefault(s.get("competitor_name") or "Other competitive activity", []).append(s)
            for name, ss in groups.items():
                L.append(f"### {name}")
                L += [_signal_block(s, recs) for s in ss]
        else:
            L += [_signal_block(s, recs) for s in items]
    L.append("## 6. Opportunities Identified")
    if synth.opportunities:
        for i, o in enumerate(synth.opportunities, 1):
            L += [f"**{i}. {o.title}** — priority **{o.priority}** {_cite(o.signal_ids)}", "",
                  f"- Evidence: {o.evidence}", f"- Potential impact: {o.impact}", f"- Next step: {o.next_step}", ""]
        if len(synth.opportunities) < 3:
            L.append(f"_Only {len(synth.opportunities)} opportunit{'y is' if len(synth.opportunities) == 1 else 'ies are'} "
                     "supported by this period's evidence; no others have been added._")
    else:
        L.append("_No evidence-backed opportunities this period._")
    L += ["", "## 7. Risks & Threats"]
    if synth.risks:
        for r in synth.risks:
            L.append(f"- **{r.title}** (urgency: {r.urgency}) — {r.possible_impact} {_cite(r.signal_ids)}")
    else:
        L.append("_No evidence-backed risks this period._")
    L += ["", "## 8. Recommended Actions for This Week"]
    if synth.actions:
        L += ["| # | Action | Why | Suggested owner | Evidence |", "|---|---|---|---|---|"]
        for i, a in enumerate(synth.actions, 1):
            L.append(f"| {i} | {_md_cell(a.action)} | {_md_cell(a.reason)} | {_md_cell(a.owner)} | {_cite(a.signal_ids)} |")
    else:
        L.append("_No actions recommended — nothing in this period's evidence warrants one._")
    L += ["", "## 9. What We Should Watch"]
    L += [f"- **{w.item}** — {w.why} {_cite(w.signal_ids)}" for w in synth.watch] or ["_Nothing flagged._"]
    L += ["", "## 10. Coverage & Limitations"]
    for cat, cov in coverage.items():
        line = f"- {CAT_TITLE[cat]}: {cov['approved']} approved sources, {cov['checked']} checked this period, {cov['new_items']} new items"
        if cov["failing"]:
            line += f"; unavailable: {', '.join(cov['failing'][:6])}"
        L.append(line)
    if quality.get("uncited"):
        L.append(f"- Quality control removed {quality['uncited']} synthesis item(s) that did not cite valid evidence.")
    if quality.get("rewritten") or quality.get("generic_removed"):
        L.append(f"- Specificity check: {quality.get('rewritten', 0)} generic recommendation(s) rewritten against their "
                 f"evidence, {quality.get('generic_removed', 0)} removed.")
    if any("SAMPLE" in (s.get("verification") or "") for s in valid.values()):
        L.append("- **Internal section uses a SAMPLE file uploaded for demonstration; treat as illustrative, not real.**")
    L += ["", "## Source Appendix",
          "| ID | Source | Link | Published | Discovered | Evidence snippet | Verification · credibility · evidence |",
          "|---|---|---|---|---|---|---|"]
    for sid, s in valid.items():
        ev = next((e for e in db.jload(s["evidence_json"], []) if e.get("verified")), None)
        r = recs.get(ev["record_id"]) if ev else recs.get(s["record_id"])
        if not r:
            continue
        link = f"[open]({r['url']})" if not r["url"].startswith("internal://") else f"`{r['url']}`"
        snippet = (ev["quote"] if ev else (r.get("snippet") or ""))[:180]
        L.append(f"| {sid} | {_md_cell(r.get('publisher') or r.get('title') or '')} | {link} | "
                 f"{(r.get('published_at') or 'n/a')[:10]} | {(r.get('discovered_at') or '')[:10]} | "
                 f"{_md_cell(snippet)} | {_md_cell(s['verification'])} · {s['source_credibility']:.1f}/5 · {s['evidence_strength']:.1f}/5 |")
    return "\n".join(L) + "\n"


def _md_cell(s: str) -> str:
    return (s or "").replace("|", "/").replace("\n", " ").strip()


EMAIL_CSS = """body{font-family:-apple-system,Segoe UI,Roboto,Helvetica,Arial,sans-serif;color:#1d232b;max-width:860px;margin:24px auto;padding:0 16px;line-height:1.55}
h1{font-size:26px;margin-bottom:4px}h2{font-size:19px;border-bottom:2px solid #e4e7ec;padding-bottom:4px;margin-top:30px}
h3{font-size:16px;margin-top:20px;color:#344054}h4{font-size:15px;margin:16px 0 2px}
code{background:#eef2f6;border-radius:4px;padding:1px 5px;font-size:12px}
blockquote{border-left:4px solid #7a5af8;background:#f6f5ff;margin:12px 0;padding:8px 14px;color:#3f3d56}
table{border-collapse:collapse;width:100%;font-size:13px}td,th{border:1px solid #e4e7ec;padding:6px;vertical-align:top;text-align:left}
th{background:#f8fafc}a{color:#3b5bdb}"""


def to_html(md_text: str, title: str) -> str:
    safe = (md_text or "").replace("&", "&amp;").replace("<", "&lt;")   # crawled text is untrusted
    body = md.markdown(safe, extensions=["tables", "sane_lists"])
    body = re.sub(r'href="(?!https?://|#)[^"]*"', 'href="#"', body)
    return (f"<!DOCTYPE html><html><head><meta charset='utf-8'><title>{title}</title>"
            f"<style>{EMAIL_CSS}</style></head><body>{body}</body></html>")


def deliver(brief_id: int) -> str:
    b = db.q1("SELECT * FROM briefs WHERE id=?", [brief_id])
    c = profile.get_company(b["company_id"])
    to = c["settings"].get("email_to")
    if not (settings.smtp_host and to):
        return "Saved and available in the dashboard (e-mail delivery not configured)."
    msg = MIMEMultipart("alternative")
    msg["Subject"], msg["From"], msg["To"] = b["title"], settings.smtp_from or settings.smtp_user, to
    msg.attach(MIMEText(b["markdown"], "plain", "utf-8"))
    msg.attach(MIMEText(b["html"], "html", "utf-8"))
    smtp_cls = smtplib.SMTP_SSL if settings.smtp_port == 465 else smtplib.SMTP
    with smtp_cls(settings.smtp_host, settings.smtp_port, timeout=30) as s:
        if settings.smtp_port != 465:
            s.starttls()
        if settings.smtp_user:
            s.login(settings.smtp_user, settings.smtp_password)
        s.sendmail(msg["From"], [x.strip() for x in to.split(",")], msg.as_string())
    db.update("briefs", brief_id, {"status": "delivered", "delivered_at": db.now_iso()})
    return f"E-mailed to {to}"
