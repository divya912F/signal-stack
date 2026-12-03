"""Adaptive founder interview: 10 core questions generated one at a time from the company's research and
previous answers, plus up to 3 follow-ups. Answers are folded into the profile as founder-provided facts."""
from __future__ import annotations

from typing import Literal, Optional

from pydantic import BaseModel, Field

from . import db, llm, profile
from .textutil import jaccard

CORE_QUESTIONS = 10
MAX_FOLLOWUPS = 3

TOPICS: dict[str, str] = {
    "revenue_lines": "Primary business lines and revenue streams",
    "best_customers": "Highest-value customer segments",
    "customer_problems": "Current customer problems and unmet needs",
    "why_us": "Why customers choose the company over alternatives",
    "competitors": "Important competitors or substitutes",
    "market_changes": "Major industry and market changes",
    "material_risks": "Developments that could materially affect the business",
    "growth_priorities": "Growth priorities over the next 6–12 months",
    "internal_data": "Internal business information that should influence decisions",
    "decisions": "Decisions the intelligence system should help the founder make",
}


class NextQuestion(BaseModel):
    mode: Literal["new", "followup"]
    topic: str = Field(description="topic key for new questions; for follow-ups the topic being probed")
    question: str = Field(description="one clear question, specific to this company, max ~45 words")
    rationale: str = Field(description="one sentence: what in the research/answers prompted this question")


class Update(BaseModel):
    field: str
    value: str
    mode: Literal["append", "replace"] = "append"


class Updates(BaseModel):
    updates: list[Update]
    competitor_names: list[str] = Field(default_factory=list)


def history(company_id: int) -> list[dict]:
    return db.q("SELECT * FROM interview_qa WHERE company_id=? ORDER BY seq", [company_id])


def status(company_id: int) -> dict:
    h = history(company_id)
    core = [x for x in h if not x["is_followup"]]
    pending = next((x for x in h if x["answer"] is None and not x["skipped"]), None)
    done = len(core) >= CORE_QUESTIONS and pending is None
    return {"asked": len(h), "core_asked": len(core), "followups": len(h) - len(core), "pending": pending,
            "done": done, "answered": sum(1 for x in h if x["answer"] and not x["skipped"]),
            "skipped": sum(1 for x in h if x["skipped"])}


def _qa_block(h: list[dict]) -> str:
    if not h:
        return "(no questions asked yet)"
    rows = []
    for x in h:
        ans = "[SKIPPED — confidential/unknown]" if x["skipped"] else (x["answer"] or "[awaiting answer]")
        rows.append(f"Q{x['seq']} ({x['topic']}{', follow-up' if x['is_followup'] else ''}): {x['question']}\nA: {ans}")
    return "\n".join(rows)


def next_question(company_id: int) -> dict | None:
    st = status(company_id)
    if st["pending"]:
        return st["pending"]
    if st["done"]:
        return None
    c = profile.get_company(company_id)
    h = history(company_id)
    covered = {x["topic"] for x in h if not x["is_followup"]}
    remaining = {k: v for k, v in TOPICS.items() if k not in covered}
    last = h[-1] if h else None
    can_follow = (last is not None and not last["skipped"] and not last["is_followup"]
                  and st["followups"] < MAX_FOLLOWUPS and st["core_asked"] < CORE_QUESTIONS)
    gaps = c["settings"].get("research_gaps") or []
    prompt = f"""You are interviewing the founder of {c['name']} to configure their market-intelligence system.
Ask ONE question now. Question {st['core_asked'] + 1} of {CORE_QUESTIONS} core questions.

What we know (verified = from public sources, assumed = our inference, founder = told by founder):
{profile.profile_text(company_id, 5000, include_answers=False)}

Research gaps: {'; '.join(gaps) if gaps else 'none recorded'}

Interview so far:
{_qa_block(h)}

Topics not yet covered (pick the most valuable next, in any order):
{chr(10).join(f'- {k}: {v}' for k, v in remaining.items())}

Rules:
- Make the question specific to THIS company: reference its actual offerings, segments, markets, named competitors,
  or test one of our assumptions ("We assumed X — is that right, and ...?").
- Never repeat or rephrase an earlier question. Never ask for something the founder already answered.
- {"You MAY instead ask a follow-up (mode=followup) on the last answer if it was vague or revealed something important to monitor; otherwise mode=new." if can_follow else "mode must be new."}
- Keep it answerable in a few sentences. No multi-part lists of more than two parts."""
    nq = llm.ask_json("interview_question", prompt, NextQuestion, tier="smart", temperature=0.4, use_cache=False)
    if nq.mode == "followup" and not can_follow:
        nq.mode = "new"
    if nq.mode == "new" and nq.topic not in remaining:
        nq.topic = next(iter(remaining), "decisions")
    if any(jaccard(nq.question, x["question"]) > 0.6 for x in h):
        retry = prompt + f"\n\nYour draft repeated an earlier question: {nq.question!r}. Ask about a different topic."
        nq = llm.ask_json("interview_question_retry", retry, NextQuestion, tier="smart", temperature=0.6, use_cache=False)
        if nq.mode == "new" and nq.topic not in remaining:
            nq.topic = next(iter(remaining), "decisions")
    row = {"company_id": company_id, "seq": len(h) + 1, "topic": nq.topic, "question": nq.question.strip(),
           "rationale": nq.rationale, "is_followup": 1 if nq.mode == "followup" else 0,
           "parent_id": last["id"] if (nq.mode == "followup" and last) else None, "created_at": db.now_iso()}
    row["id"] = db.insert("interview_qa", row)
    return row


def _extract(company_id: int, qa: dict) -> None:
    """Fold an answer into the profile as founder-provided facts (replacing earlier facts from the same answer)."""
    db.ex("DELETE FROM profile_facts WHERE company_id=? AND evidence=?", [company_id, f"interview:{qa['id']}"])
    if qa["skipped"] or not (qa["answer"] or "").strip():
        return
    fields = "\n".join(f"- {k}: {v}" for k, v in profile.PROFILE_FIELDS.items())
    prompt = f"""Extract structured profile updates from a founder's interview answer.
Company: {profile.get_company(company_id)['name']}
Question: {qa['question']}
Answer: {qa['answer']}

Profile fields:
{fields}

Return concise values (one idea per update). Use mode "replace" only when the answer corrects an assumption.
Also list any competitor / substitute names the founder mentions in competitor_names. Only use what the answer says."""
    up = llm.ask_json("interview_extract", prompt, Updates, tier="fast")
    for u in up.updates:
        if u.field in profile.PROFILE_FIELDS:
            profile.upsert_fact(company_id, u.field, u.value, "founder", None, f"interview:{qa['id']}", u.mode)
    for name in up.competitor_names:
        profile.upsert_fact(company_id, "known_competitors", name, "founder", None, f"interview:{qa['id']}")


def answer(company_id: int, qa_id: int, text: str | None, skip: bool = False) -> None:
    qa = db.q1("SELECT * FROM interview_qa WHERE id=? AND company_id=?", [qa_id, company_id])
    if not qa:
        raise ValueError("question not found")
    vals = {"answer": None if skip else (text or "").strip(), "skipped": 1 if skip else 0,
            "answered_at": db.now_iso(), "updated_at": db.now_iso()}
    if not skip and not vals["answer"]:
        raise ValueError("empty answer — use Skip for confidential questions")
    db.update("interview_qa", qa_id, vals)
    qa.update(vals)
    _extract(company_id, qa)
    if status(company_id)["done"]:
        profile.set_stage(company_id, "interviewed")


def edit_answer(company_id: int, qa_id: int, text: str) -> None:
    """Founder updates an answer later; the profile is re-derived for that answer."""
    answer(company_id, qa_id, text, skip=False)


def reset(company_id: int) -> None:
    db.ex("DELETE FROM profile_facts WHERE company_id=? AND evidence LIKE 'interview:%'", [company_id])
    db.ex("DELETE FROM interview_qa WHERE company_id=?", [company_id])
