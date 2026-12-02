"""Review card renderer: business view and technical view (design doc 7.1-7.3).

The section builders are pure (unit-tested); render_card draws them with Streamlit.
The technical view adds to the business view, it never replaces it.
"""
from __future__ import annotations

import json
from typing import Any

TIER_BADGE = {"high": "High impact", "medium": "Medium impact", "low": "Low impact"}


def _defs(card: dict[str, Any]) -> str:
    terms = card.get("term_definitions") or {}
    if isinstance(terms, list):  # tolerate [{term, definition}] as well as {term: definition}
        terms = {t.get("term", ""): t.get("definition", "") for t in terms if isinstance(t, dict)}
    return "\n".join(f"- **{k}**: {v}" for k, v in terms.items())


def business_sections(card: dict[str, Any]) -> list[tuple[str, Any]]:
    """(kind, content) pairs. kinds: md, table, options, recommendation, checks."""
    out: list[tuple[str, Any]] = [
        ("md", f"**What we found.** {card['summary']['business']}"),
        ("md", f"**Why it matters.** {card['why_it_matters']['business']}"),
    ]
    for p in card.get("previously_approved") or []:
        out.append(("md", f"**Previously approved** ({p.get('approved_on', '')}): {p.get('summary', '')}"))
    if card.get("affected_objects"):
        out.append(("md", "**Affects:** " + ", ".join(f"`{a}`" for a in card["affected_objects"])))
    for e in card["evidence"]:
        out.append(("md", f"**Evidence.** {e['narrative']}"))
        out.append(("table", {"columns": e["columns"], "rows": e["rows"]}))
    out.append(("options", [{k: o[k] for k in ("option_id", "label", "what_it_means", "pros", "cons", "what_happens_next")}
                            for o in card["options"]]))
    r = card["recommendation"]
    out.append(("recommendation", {"option_id": r["option_id"], "reason": r["reason"], "confidence": r["confidence"]}))
    if card.get("checks"):
        out.append(("checks", [{"name": c["name"], "status": c["status"], "explanation": c["explanation"]}
                               for c in card["checks"]]))
    if card.get("term_definitions"):
        out.append(("md", "**Terms used**\n" + _defs(card)))
    return out


def technical_sections(card: dict[str, Any]) -> list[tuple[str, Any]]:
    """Extra sections shown below the business view in the technical view."""
    out: list[tuple[str, Any]] = [
        ("md", f"**Technical summary.** {card['summary']['technical']}"),
        ("md", f"**Technical impact.** {card['why_it_matters']['technical']}"),
    ]
    for e in card["evidence"]:
        out.append(("code", {"language": "sql", "text": e["sql"], "caption": f"query_id {e['query_id']}"}))
        if e.get("statistics"):
            out.append(("json", e["statistics"]))
    for o in card["options"]:
        out.append(("md", f"**Option {o['option_id']} payload**"))
        out.append(("json", o.get("payload") or {}))
        if o.get("generated_code"):
            out.append(("code", {"language": "sql", "text": o["generated_code"], "caption": f"Option {o['option_id']} code"}))
    for c in card.get("checks") or []:
        if c.get("sql"):
            out.append(("code", {"language": "sql", "text": c["sql"], "caption": f"check: {c['name']}"}))
    if card.get("finding_ids"):
        out.append(("md", "**Findings resolved:** " + ", ".join(f"`{f}`" for f in card["finding_ids"])))
    return out


def option_label(o: dict[str, Any], recommended: str) -> str:
    star = " (recommended)" if o["option_id"] == recommended else ""
    return f"{o['option_id']}. {o['label']}{star}"


def render_sections(st, sections: list[tuple[str, Any]]) -> None:
    import pandas as pd

    for kind, c in sections:
        if kind == "md":
            st.markdown(c)
        elif kind == "table":
            st.dataframe(pd.DataFrame(c["rows"], columns=c["columns"]), use_container_width=True, hide_index=True)
        elif kind == "options":
            cols = st.columns(len(c))
            for col, o in zip(cols, c):
                with col:
                    st.markdown(f"**{o['option_id']}. {o['label']}**")
                    st.write(o["what_it_means"])
                    st.markdown("Pros:\n" + "\n".join(f"- {p}" for p in o["pros"]))
                    st.markdown("Cons:\n" + "\n".join(f"- {x}" for x in o["cons"]))
                    st.caption(f"Next: {o['what_happens_next']}")
        elif kind == "recommendation":
            st.info(f"Recommended: option {c['option_id']} (confidence {c['confidence']}). {c['reason']}")
        elif kind == "checks":
            for ch in c:
                icon = {"passed": "✅", "warning": "⚠️", "failed": "❌"}.get(ch["status"], "")
                st.markdown(f"{icon} **{ch['name']}**: {ch['explanation']}")
        elif kind == "code":
            st.caption(c["caption"])
            st.code(c["text"], language=c["language"])
        elif kind == "json":
            st.json(c, expanded=False)


def bulk_line(item: dict[str, Any]) -> str:
    body = item["body"]
    action = (body.get("payload") or {}).get("action", "")
    return f"{body['description']} — {body['reason']}" + (f" ({action})" if action else "")


def payload_preview(item: dict[str, Any]) -> str:
    return json.dumps(item["body"].get("payload") or {}, indent=1)
