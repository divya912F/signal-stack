"""Company Intelligence Profile: structured facts with provenance (verified / assumed / founder-provided)."""
from __future__ import annotations

from . import db
from .fetch import domain_of

PROFILE_FIELDS: dict[str, str] = {
    "company_summary": "What the company does",
    "industry": "Industry / category",
    "offerings": "Products & services",
    "revenue_streams": "Business lines & revenue streams",
    "business_model": "Business model & pricing",
    "customer_segments": "Customer segments",
    "high_value_segments": "Highest-value customer segments",
    "geographies": "Geographies served / source markets",
    "value_proposition": "Value proposition & positioning",
    "reasons_customers_choose": "Why customers choose the company",
    "customer_pain_points": "Customer problems & unmet needs",
    "known_competitors": "Competitors & substitutes named",
    "partners": "Partners & channels",
    "market_drivers": "Industry / market changes that matter",
    "regulatory_exposure": "Regulation & policy exposure",
    "material_risks": "Developments that could materially affect the business",
    "growth_priorities": "Growth priorities (6–12 months)",
    "internal_data": "Internal data available",
    "decisions_to_support": "Decisions the intelligence system should support",
    "keywords": "Monitoring keywords",
}

STATUS_RANK = {"founder": 3, "verified": 2, "assumed": 1}

DEFAULT_SETTINGS = {
    "briefing_day": "mon",          # day of week for the weekly brief
    "briefing_time": "07:30",
    "timezone": "Asia/Kolkata",
    "monitor_every_hours": 24,      # extra crawl cadence between briefs (0 = only before the brief)
    "audit_day": 1,                 # day of month for the Signal Stack audit
    "audit_time": "06:00",
    "news_country": "US",
    "email_to": "",
    "lookback_days": 30,
}


def get_company(company_id: int) -> dict | None:
    c = db.q1("SELECT * FROM companies WHERE id=?", [company_id])
    if c:
        c["settings"] = {**DEFAULT_SETTINGS, **db.jload(c["settings_json"], {})}
    return c


def update_settings(company_id: int, values: dict) -> None:
    c = get_company(company_id)
    merged = {**c["settings"], **values}
    db.update("companies", company_id, {"settings_json": db.jdump(merged), "updated_at": db.now_iso()})


def create_company(name: str, url: str) -> int:
    url = url.strip()
    if not url.startswith(("http://", "https://")):
        url = "https://" + url
    now = db.now_iso()
    return db.insert("companies", {"name": name.strip(), "url": url, "domain": domain_of(url), "stage": "created",
                                   "settings_json": db.jdump(DEFAULT_SETTINGS), "created_at": now, "updated_at": now})


def set_stage(company_id: int, stage: str) -> None:
    order = ["created", "researched", "interviewed", "stack_built", "monitoring"]
    c = get_company(company_id)
    if order.index(stage) > order.index(c["stage"]):
        db.update("companies", company_id, {"stage": stage, "updated_at": db.now_iso()})


def facts(company_id: int) -> list[dict]:
    return db.q("SELECT * FROM profile_facts WHERE company_id=? ORDER BY field, id", [company_id])


def grouped(company_id: int) -> dict[str, list[dict]]:
    out: dict[str, list[dict]] = {k: [] for k in PROFILE_FIELDS}
    for f in facts(company_id):
        out.setdefault(f["field"], []).append(f)
    return out


def upsert_fact(company_id: int, field: str, value: str, status: str, source_url: str | None = None,
                evidence: str | None = None, mode: str = "append") -> None:
    value = (value or "").strip()
    if not value or value.lower() in {"unknown", "n/a", "none"}:
        return
    if field not in PROFILE_FIELDS:
        field = "company_summary" if field == "summary" else field
    existing = db.q("SELECT * FROM profile_facts WHERE company_id=? AND field=?", [company_id, field])
    if mode == "replace" and status == "founder":
        db.ex("DELETE FROM profile_facts WHERE company_id=? AND field=? AND status!='founder'", [company_id, field])
        existing = [e for e in existing if e["status"] == "founder"]
    for e in existing:
        if e["value"].strip().lower() == value.lower():
            if STATUS_RANK.get(status, 0) > STATUS_RANK.get(e["status"], 0):
                db.update("profile_facts", e["id"], {"status": status, "source_url": source_url, "evidence": evidence,
                                                     "updated_at": db.now_iso()})
            return
    db.insert("profile_facts", {"company_id": company_id, "field": field, "value": value, "status": status,
                                "source_url": source_url, "evidence": evidence, "updated_at": db.now_iso()})


def profile_dict(company_id: int) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    for f in facts(company_id):
        out.setdefault(f["field"], []).append(f"{f['value']} [{f['status']}]")
    return out


def profile_text(company_id: int, max_chars: int = 6000, include_answers: bool = True) -> str:
    c = get_company(company_id)
    lines = [f"Company: {c['name']} ({c['url']})"]
    g = grouped(company_id)
    for field, label in PROFILE_FIELDS.items():
        vals = g.get(field) or []
        if vals:
            vals = sorted(vals, key=lambda f: -STATUS_RANK.get(f["status"], 0))
            lines.append(f"- {label}: " + "; ".join(f"{v['value']} [{v['status']}]" for v in vals[:6]))
    if include_answers:
        qa = db.q("SELECT question, answer FROM interview_qa WHERE company_id=? AND answer IS NOT NULL AND skipped=0 "
                  "ORDER BY seq", [company_id])
        if qa:
            lines.append("Founder interview answers:")
            lines += [f"  Q: {r['question']}\n  A: {r['answer']}" for r in qa]
    text = "\n".join(lines)
    return text[:max_chars]


def keywords(company_id: int) -> list[str]:
    words: list[str] = []
    for f in db.q("SELECT value FROM profile_facts WHERE company_id=? AND field IN ('keywords','offerings','industry')",
                  [company_id]):
        for part in f["value"].replace(";", ",").split(","):
            p = part.strip().lower()
            if 2 < len(p) < 40:
                words.append(p)
    c = get_company(company_id)
    words.append(c["name"].lower())
    return list(dict.fromkeys(words))[:40]


def snapshot(company_id: int) -> dict:
    return {"facts": profile_dict(company_id),
            "answers": db.q("SELECT topic, question, answer, skipped FROM interview_qa WHERE company_id=? ORDER BY seq",
                            [company_id])}
