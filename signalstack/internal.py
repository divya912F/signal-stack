"""Internal intelligence: CSV / Excel / PDF / text uploads (CRM exports, feedback, call or meeting transcripts,
support conversations, reports) → objections, lost-deal reasons, product requests, sales patterns, risks."""
from __future__ import annotations

from pathlib import Path
from typing import Literal

import pandas as pd
from pydantic import BaseModel, Field
from pypdf import PdfReader

from . import db, discovery, llm, profile, ranking
from .config import settings
from .runs import Run
from .textutil import quote_in_text, sha, similarity

ALLOWED = {".csv", ".xlsx", ".xls", ".pdf", ".txt", ".md", ".vtt", ".srt", ".json"}


class Insight(BaseModel):
    type: Literal["objection", "lost_deal_reason", "product_request", "sales_pattern", "operational_issue",
                  "emerging_risk", "positive_signal"]
    title: str
    description: str = Field(description="what the data shows, factual")
    quotes: list[str] = Field(description="1-3 verbatim excerpts from the chunk")
    occurrences: int = Field(ge=1, description="how many rows/mentions in this chunk support it")
    why_it_matters: str
    suggested_action: str
    relevance: int = Field(ge=1, le=5)
    impact: int = Field(ge=1, le=5)
    urgency: int = Field(ge=1, le=5)


class Insights(BaseModel):
    insights: list[Insight]


def chunks_from_file(path: Path) -> list[tuple[str, str]]:
    """Return [(locator, text)]."""
    ext = path.suffix.lower()
    out: list[tuple[str, str]] = []
    if ext in (".csv", ".xlsx", ".xls"):
        frames = {"sheet": pd.read_csv(path, dtype=str, on_bad_lines="skip")} if ext == ".csv" else \
            pd.read_excel(path, sheet_name=None, dtype=str)
        for sheet, df in frames.items():
            df = df.fillna("")
            rows = [f"row {i + 2}: " + "; ".join(f"{c}: {v}" for c, v in r.items() if str(v).strip())
                    for i, r in df.iterrows()]
            for j in range(0, len(rows), 40):
                out.append((f"{sheet} rows {j + 2}-{min(j + 41, len(rows) + 1)}", "\n".join(rows[j:j + 40])))
    elif ext == ".pdf":
        reader = PdfReader(str(path))
        buf, start = "", 1
        for n, page in enumerate(reader.pages, 1):
            buf += (page.extract_text() or "") + "\n"
            if len(buf) > 6000:
                out.append((f"pages {start}-{n}", buf))
                buf, start = "", n + 1
        if buf.strip():
            out.append((f"pages {start}-{len(reader.pages)}", buf))
    else:
        text = path.read_text(encoding="utf-8", errors="replace")
        for j in range(0, len(text), 6000):
            out.append((f"chars {j}-{j + 6000}", text[j:j + 6000]))
    return [(loc, t) for loc, t in out if t.strip()]


def save_upload(company_id: int, filename: str, data: bytes, label: str = "", is_sample: bool = False) -> int:
    ext = Path(filename).suffix.lower()
    if ext not in ALLOWED:
        raise ValueError(f"Unsupported file type {ext}. Allowed: {', '.join(sorted(ALLOWED))}")
    safe = "".join(ch for ch in Path(filename).name if ch.isalnum() or ch in "._- ")[:120] or "upload" + ext
    folder = settings.data_dir / "uploads" / str(company_id)
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{sha(filename + db.now_iso())[:8]}_{safe}"
    path.write_bytes(data)
    return db.insert("uploads", {"company_id": company_id, "filename": safe, "stored_path": str(path), "filetype": ext,
                                 "label": label, "is_sample": int(is_sample), "status": "uploaded",
                                 "uploaded_at": db.now_iso()})


def ingest_upload(company_id: int, upload_id: int, run: Run) -> dict:
    up = db.q1("SELECT * FROM uploads WHERE id=? AND company_id=?", [upload_id, company_id])
    source_id = discovery.ensure_internal_source(company_id)
    chunks = chunks_from_file(Path(up["stored_path"]))
    run.log(f"Parsed {up['filename']}: {len(chunks)} chunk(s)")
    db.update("uploads", upload_id, {"text_chars": sum(len(t) for _, t in chunks), "status": "processing"})
    ptext = profile.profile_text(company_id, 3000)
    found: list[dict] = []
    for loc, text in chunks[:40]:
        url = f"internal://upload/{upload_id}#{loc.replace(' ', '-')}"
        rid = db.insert_ignore("records", {
            "company_id": company_id, "source_id": source_id, "run_id": run.id, "category": "internal",
            "kind": "internal", "url": url, "title": f"{up['filename']} ({loc})", "publisher": up["label"] or "internal upload",
            "published_at": up["uploaded_at"], "discovered_at": db.now_iso(),
            "content_hash": sha(f"{company_id}|{url}|{sha(text)}"), "snippet": text[:600], "text": text[:20000],
            "analysed": 1})
        if not rid:
            continue
        out = llm.ask_json("internal_insights", f"""Extract decision-relevant internal intelligence from this chunk of an
internal file ("{up['filename']}", {up['label'] or 'no label'}): recurring customer objections, lost-deal reasons, product
requests, sales patterns, operational issues and emerging risks. Count occurrences. Quotes must be verbatim excerpts.
Only report what the data shows.

Company:
{ptext}

DATA ({loc}):
{llm.clip(text, 7000)}""", Insights, tier="smart")
        for ins in out.insights:
            ev = [{"quote": q, "record_id": rid, "verified": quote_in_text(q, text)} for q in ins.quotes[:3]]
            if not any(e["verified"] for e in ev):
                continue
            match = next((f for f in found if f["type"] == ins.type and similarity(f["title"], ins.title) > 0.7), None)
            if match:
                match["occurrences"] += ins.occurrences
                match["evidence"] += ev
                match["record_ids"].append(rid)
            else:
                found.append({**ins.model_dump(), "evidence": ev, "record_ids": [rid]})
    for f in found:
        vq = sum(1 for e in f["evidence"] if e["verified"])
        sig = {
            "company_id": company_id, "record_id": f["record_ids"][0], "related_record_ids": db.jdump(f["record_ids"]),
            "run_id": run.id, "category": "internal",
            "headline": f"{f['title']} ({f['type'].replace('_', ' ')}, ~{f['occurrences']} mention(s))",
            "what_happened": f["description"], "event_date": up["uploaded_at"], "evidence_json": db.jdump(f["evidence"][:4]),
            "interpretation": f["why_it_matters"], "business_area": f["type"].replace("_", " "),
            "signal_type": "opportunity" if f["type"] in ("product_request", "positive_signal") else "threat",
            "suggested_action": f["suggested_action"], "relevance": f["relevance"], "impact": f["impact"],
            "urgency": f["urgency"], "source_credibility": 4.0,
            "evidence_strength": ranking.evidence_strength(vq, 1000, True, f["occurrences"]),
            "recency": ranking.recency(up["uploaded_at"], None), "novelty": ranking.novelty(company_id, f["title"], run.id),
            "verification": "internal data — SAMPLE file (illustrative, not real)" if up["is_sample"] else "internal data",
            "is_theme": 1, "created_at": db.now_iso()}
        sig["score"], sig["score_explanation"] = ranking.score(sig)
        db.insert("signals", sig)
    db.update("uploads", upload_id, {"status": "processed", "note": f"{len(found)} insight(s) from {len(chunks)} chunk(s)"})
    db.ex("UPDATE sources SET items_total=items_total+?, items_relevant=items_relevant+?, last_checked=?, "
          "last_new_item_at=? WHERE id=?", [len(chunks), len(found), db.now_iso(), db.now_iso(), source_id])
    run.log(f"Internal insights: {len(found)}")
    return {"chunks": len(chunks), "insights": len(found)}
