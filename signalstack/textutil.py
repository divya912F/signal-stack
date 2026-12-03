"""Small text helpers: normalisation, quote verification, similarity."""
from __future__ import annotations

import hashlib
import re
from difflib import SequenceMatcher

_WORD = re.compile(r"[a-z0-9]+")


def norm(s: str | None) -> str:
    s = (s or "").lower()
    s = s.replace("’", "'").replace("‘", "'").replace("“", '"').replace("”", '"')
    return " ".join(_WORD.findall(s))


def sha(s: str) -> str:
    return hashlib.sha256(s.encode("utf-8", errors="ignore")).hexdigest()


def quote_in_text(quote: str | None, text: str | None, min_words: int = 3) -> bool:
    """True when the quote really appears in the text (exact after normalisation, or ≥85% of its words in order-ish)."""
    q, t = norm(quote), norm(text)
    if not q or not t:
        return False
    if q in t:
        return True
    words = [w for w in q.split() if len(w) > 2]
    if len(words) < min_words:
        return False
    tset = set(t.split())
    hit = sum(1 for w in words if w in tset)
    if hit / len(words) < 0.85:
        return False
    # check a window of the text is similar to the quote
    tw = t.split()
    n = len(q.split())
    best = 0.0
    step = max(1, n // 3)
    for i in range(0, max(1, len(tw) - n + 1), step):
        best = max(best, SequenceMatcher(None, q, " ".join(tw[i:i + n])).ratio())
        if best > 0.8:
            return True
    return best > 0.8


def similarity(a: str | None, b: str | None) -> float:
    a, b = norm(a), norm(b)
    if not a or not b:
        return 0.0
    return SequenceMatcher(None, a, b).ratio()


def jaccard(a: str | None, b: str | None) -> float:
    sa = {w for w in norm(a).split() if len(w) > 3}
    sb = {w for w in norm(b).split() if len(w) > 3}
    if not sa or not sb:
        return 0.0
    return len(sa & sb) / len(sa | sb)


def keyword_score(text: str, keywords: list[str]) -> float:
    t = " " + norm(text) + " "
    if not keywords:
        return 0.0
    hits = sum(1 for k in keywords if f" {norm(k)} " in t)
    return hits / max(3, min(len(keywords), 12))
