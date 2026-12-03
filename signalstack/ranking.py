"""Signal ranking. Deterministic and explainable; the LLM supplies judgements (relevance/impact/urgency) but
source reliability, evidence strength, recency and novelty are computed from stored data.

score (0–100) = 25·relevance + 25·impact + 15·urgency + 15·source credibility + 10·recency + 10·novelty
(each component normalised to 0–1). Evidence strength is reported separately and gates verification labels —
it is not folded into "truth": an AI confidence score is never treated as proof.
"""
from __future__ import annotations

import math
from datetime import datetime, timezone

from . import db
from .fetch import domain_of
from .textutil import similarity

WEIGHTS = {"relevance": 0.25, "impact": 0.25, "urgency": 0.15, "source_credibility": 0.15, "recency": 0.10,
           "novelty": 0.10}

OFFICIAL_TLDS = (".gov", ".gov.uk", ".gc.ca", ".canada.ca", ".gov.au", ".gov.in", ".nic.in", ".europa.eu", ".int", ".govt.nz",
                 ".gov.sg", ".edu", ".ac.uk", ".edu.au")
def is_official(domain: str | None) -> bool:
    """gov.uk itself as well as sub-domains like ukvi.gov.uk; same for .gov, .gc.ca, .edu …"""
    d = (domain or "").lower()
    return any(d == t.lstrip(".") or d.endswith(t) for t in OFFICIAL_TLDS)


COMMUNITY_KINDS = {"reddit", "hn", "appstore", "stackexchange"}


def source_credibility(source: dict | None, record: dict) -> float:
    """1–5. Official domains rank highest; the evaluator's credibility for the source otherwise; community voices 2.5.
    For news-search feeds the ORIGINAL publisher's domain is used, not the aggregator's."""
    if record.get("category") == "internal":
        return 4.0
    pub_dom = record.get("publisher_domain") or domain_of(record.get("url") or "")
    if is_official(pub_dom):
        return 5.0
    if source and source.get("kind") in COMMUNITY_KINDS:
        return 2.5
    base = (source or {}).get("credible_score") or 3.0
    if source and source.get("kind") == "news":
        return min(base, 3.5)  # aggregated news search: publisher varies
    return float(base)


def recency(published: str | None, discovered: str | None) -> float:
    ts = published or discovered
    if not ts:
        return 0.3
    try:
        age = (datetime.now(timezone.utc) - datetime.fromisoformat(ts)).total_seconds() / 86400
    except ValueError:
        return 0.3
    return round(math.exp(-max(age, 0) * math.log(2) / 14), 3)    # half-life 14 days


def novelty(company_id: int, headline: str, run_id: int | None) -> float:
    prev = db.q("SELECT headline FROM signals WHERE company_id=? AND (run_id IS NULL OR run_id != ?) "
                "ORDER BY id DESC LIMIT 300", [company_id, run_id or -1])
    best = max((similarity(headline, p["headline"]) for p in prev), default=0.0)
    return round(1 - best, 3)


def evidence_strength(verified_quotes: int, text_len: int, primary: bool, records: int = 1) -> float:
    """1–5: how well the stored evidence supports the claim (not whether the claim is 'true')."""
    s = 1.0 + min(verified_quotes, 2) * 1.0 + (0.5 if text_len > 800 else 0) + (0.5 if primary else 0)
    s += min(records - 1, 4) * 0.25
    return round(min(s, 5.0), 2)


def verification_label(category: str, source_kind: str | None, verified_quotes: int, primary: bool,
                       credibility: float, publisher: str | None) -> str:
    if category == "internal":
        return "internal data"
    if verified_quotes == 0:
        return "unverified — evidence not matched"
    if source_kind in COMMUNITY_KINDS or (category == "customers" and credibility < 3):
        return "customer-reported (unverified claim)"
    if primary or credibility >= 4.5:
        return "verified — primary/official source"
    return f"reported — {publisher}" if publisher else "reported by media"


def score(sig: dict) -> tuple[float, str]:
    comps = {
        "relevance": (sig.get("relevance") or 0) / 5,
        "impact": (sig.get("impact") or 0) / 5,
        "urgency": (sig.get("urgency") or 0) / 5,
        "source_credibility": (sig.get("source_credibility") or 0) / 5,
        "recency": sig.get("recency") or 0,
        "novelty": sig.get("novelty") if sig.get("novelty") is not None else 1,
    }
    total = round(100 * sum(WEIGHTS[k] * v for k, v in comps.items()), 1)
    top = sorted(comps.items(), key=lambda kv: -WEIGHTS[kv[0]] * kv[1])[:3]
    expl = (f"Score {total}: " + ", ".join(f"{k.replace('_', ' ')} {v:.2f}" for k, v in top) +
            f"; evidence strength {sig.get('evidence_strength', 0)}/5")
    if comps["novelty"] < 0.4:
        expl += "; similar development reported before (follow-up)"
    return total, expl
