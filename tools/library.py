"""Decision library lookup (design doc section 8): agents read relevant approved/rejected decisions
before drafting, and cards label matches as "previously approved".

Matching is generic token similarity over the entry summary, payload and match_metadata against a
query built from table/column names and glossary terms. No domain rules. Entries from the same
source rank first, then entries with the same domain_label, then others.
"""
from __future__ import annotations

import json
import re
from typing import Any

_TOKEN = re.compile(r"[a-z0-9]+")
_STOP = {"the", "a", "an", "of", "to", "and", "or", "in", "on", "for", "is", "be", "should", "which", "what",
         "how", "this", "that", "with", "by", "as", "do", "does", "it", "are", "when", "id"}


def tokens(text: Any) -> set[str]:
    if not isinstance(text, str):
        text = json.dumps(text, default=str)
    out = set()
    for t in _TOKEN.findall(text.lower().replace("_", " ")):
        if t not in _STOP and len(t) > 1:
            out.add(t[:-1] if len(t) > 4 and t.endswith("s") else t)  # light plural folding
    return out


def score(query: set[str], entry: dict[str, Any]) -> float:
    text = " ".join(str(entry.get(k) or "") for k in ("summary", "payload_json", "match_metadata"))
    et = tokens(text)
    if not query or not et:
        return 0.0
    return len(query & et) / len(query)


def lookup(entries: list[dict[str, Any]], query_text: Any, *, source_id: str | None = None,
           domain_label: str | None = None, limit: int = 8, min_score: float = 0.25) -> list[dict[str, Any]]:
    q = tokens(query_text)
    ranked = []
    for e in entries:
        s = score(q, e)
        if s < min_score:
            continue
        tier = 0 if source_id and e.get("source_id") == source_id else (
            1 if domain_label and e.get("domain_label") == domain_label else 2)
        ranked.append((tier, -s, str(e.get("created_at")), e, s))
    ranked.sort(key=lambda r: r[:3])
    return [{"entry_id": e["entry_id"], "entry_type": e["entry_type"], "outcome": e["outcome"],
             "source_id": e["source_id"], "summary": e["summary"], "score": round(s, 2),
             "approved_on": str(e.get("created_at"))[:10]} for *_, e, s in ranked[:limit]]


class Library:
    """Thin reader over control.decision_library (loaded once per stage run)."""

    def __init__(self, store, source_ids: list[str] | None = None):
        rows = store.select("decision_library")
        self.entries = [r for r in rows if not source_ids or r["source_id"] in source_ids]

    def find(self, query_text: Any, **kw) -> list[dict[str, Any]]:
        return lookup(self.entries, query_text, **kw)
