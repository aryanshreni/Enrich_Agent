"""Semantic Layer Builder app.

Pages: Runs (tracker), Review (gate summary + review cards), Sources (registration),
System check. Logic lives in app/services.py and app/render.py; this file is Streamlit wiring.
The app writes only to the control tables and starts the stage runner job.
"""
from __future__ import annotations

import os
import sys
import uuid

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import pandas as pd  # noqa: E402
import streamlit as st  # noqa: E402
from databricks.sdk import WorkspaceClient  # noqa: E402

from agents.common.config import load_source_config  # noqa: E402
from agents.common.store import ControlStore  # noqa: E402
from app import render  # noqa: E402
from app.services import ROLES, ReviewError, Services, TransitionError, build_config_yaml  # noqa: E402

st.set_page_config(page_title="Semantic Layer Builder", layout="wide")

CATALOG = os.environ.get("SB_CATALOG", "semantic_builder_poc")
_missing = [v for v in ("SB_WAREHOUSE_ID", "SB_STAGE_RUNNER_JOB_ID") if not os.environ.get(v)]
if _missing:
    st.error(f"Missing environment variables {_missing}. Check that the app resources are named "
             "sql-warehouse and job, matching app.yaml.")
    st.stop()
WAREHOUSE_ID = os.environ["SB_WAREHOUSE_ID"]
JOB_ID = int(os.environ["SB_STAGE_RUNNER_JOB_ID"])


ACTIVE = {"pending", "drafting", "approved", "executing"}
STATUS_LABEL = {"not_started": "Not started", "pending": "Queued", "drafting": "Agent drafting",
                "awaiting_review": "Waiting for your review", "approved": "Approved, applying",
                "executing": "Applying", "done": "Done", "rejected": "Rejected (redraft needed)",
                "failed": "Failed", "stale": "Out of date (upstream changed)"}


@st.cache_resource
def _ws() -> WorkspaceClient:
    return WorkspaceClient()


def svc() -> Services:
    # One SQL connection per browser session (connections are not shared across sessions).
    if "store" not in st.session_state:
        st.session_state.store = ControlStore(CATALOG, WAREHOUSE_ID)
    w = _ws()
    return Services(store=st.session_state.store, jobs=w.jobs, job_id=JOB_ID,
                    read_file=lambda p: w.files.download(p).contents.read().decode())


def current_user() -> str:
    try:
        return st.context.headers.get("X-Forwarded-Email") or "unknown"
    except Exception:
        return "unknown"


def act(fn, ok: str | None = None):
    """Run a service call; show rule violations as messages instead of tracebacks."""
    try:
        out = fn()
        if ok:
            st.toast(ok)
        return out
    except (ReviewError, TransitionError, ValueError) as e:
        st.error(str(e))
        return None


def go_review(stage_run_id: str) -> None:
    st.session_state.review_target = stage_run_id
    st.session_state.goto = "Review"


def go(page_name: str) -> None:
    """Navigate on the next rerun (the page radio cannot be changed after it is drawn)."""
    st.session_state.goto = page_name
    st.rerun()


# ---- sidebar --------------------------------------------------------------------------------------
USER = current_user()
st.sidebar.title("Semantic Layer Builder")
st.sidebar.caption("raw → silver → glossary → gold → metric views → Genie agent → benchmarks")
if "goto" in st.session_state:
    st.session_state.page = st.session_state.pop("goto")
page = st.sidebar.radio("Page", ["Runs", "Review", "Sources", "System check"], key="page")
st.sidebar.divider()
st.sidebar.write(f"Signed in as **{USER}**")
ROLE = st.sidebar.selectbox("Reviewing as", ROLES, format_func=lambda r: r.replace("_", " ").title(), key="role")
TECH = st.sidebar.toggle("Technical view", key="tech", help="Adds SQL, statistics and option payloads to every card.")

S = svc()


# ---- Runs -----------------------------------------------------------------------------------------
def page_runs() -> None:
    st.header("Runs")
    sources = S.sources()
    if not sources:
        st.info("No sources yet. Register one on the Sources page.")
        return
    c1, c2 = st.columns([3, 1])
    src = c1.selectbox("Source", [s["source_id"] for s in sources], key="run_source")
    if c2.button("Start new run", type="primary", use_container_width=True):
        rid = act(lambda: S.start_run(src, USER), "Run started; the profiling agent is working.")
        if rid:
            st.session_state.run_pick = rid
    runs = S.runs(src)
    if not runs:
        st.caption("No runs for this source yet.")
        return
    ids = [r["run_id"] for r in runs]
    if st.session_state.get("run_pick") not in ids:
        st.session_state.run_pick = ids[0]
    rid = st.selectbox("Run", ids, key="run_pick")
    tracker(rid)


@st.fragment(run_every=10)
def tracker(run_id: str) -> None:
    prog = S.progress(run_id)
    df = pd.DataFrame([{"Stage": f"{p['stage']}. {p['name']}", "Status": STATUS_LABEL.get(p["status"], p["status"]),
                        "Attempt": p["attempt"] or "", "Updated": p["updated_at"] or "",
                        "Available": "yes" if p["implemented"] else "later phase"} for p in prog])
    st.dataframe(df, hide_index=True, use_container_width=True)
    if any(p["status"] in ACTIVE for p in prog):
        st.caption("Refreshing every 10 seconds while a stage is running.")
    for p in prog:
        if p["status"] == "failed" and p["error_message"]:
            with st.expander(f"Stage {p['stage']} failed: details"):
                st.code(p["error_message"][-3000:])
        if p["status"] == "rejected" and p["error_message"]:
            st.warning(f"Stage {p['stage']} rejected: {p['error_message']}")
    for a in S.next_actions(run_id):
        n = a["stage"]
        if a["kind"] == "review":
            if st.button(f"Review stage {n}", type="primary", key=f"rv{n}"):
                go_review(a["stage_run_id"])
                st.rerun()
        elif a["kind"] in ("redraft", "retry", "start"):
            label = {"redraft": "Redraft", "retry": "Retry", "start": "Start"}[a["kind"]]
            if st.button(f"{label} stage {n}", key=f"{a['kind']}{n}"):
                act(lambda: S.start_stage(run_id, n), f"Stage {n} queued.")
                st.rerun()


# ---- Review ---------------------------------------------------------------------------------------
def page_review() -> None:
    st.header("Review")
    waiting = [p | {"run_id": r["run_id"]} for r in S.runs() for p in S.progress(r["run_id"])
               if p["status"] == "awaiting_review"]
    target = st.session_state.get("review_target")
    options = [w["stage_run_id"] for w in waiting]
    if target and target not in options:
        options.insert(0, target)
    if not options:
        st.info("Nothing is waiting for review.")
        return
    srid = st.selectbox("Gate", options, index=options.index(target) if target in options else 0)
    st.session_state.review_target = srid
    g = S.gate(srid)
    sr = g["stage_run"]
    st.subheader(f"Stage {sr['stage']}: {g['stage_name']} (attempt {sr['attempt']})")
    if g["header"].get("stage_summary"):
        st.write(g["header"]["stage_summary"])
    if g["header"].get("unlocks"):
        st.caption(f"After approval: {g['header']['unlocks']}")
    if not g["can_review"]:
        st.info(f"This gate is {STATUS_LABEL.get(sr['status'], sr['status'])}; decisions are read-only.")
    m = st.columns(4)
    m[0].metric("High impact", sum(c["risk_tier"] == "high" for c in g["cards"]))
    m[1].metric("Medium impact", sum(c["risk_tier"] == "medium" for c in g["cards"]))
    m[2].metric("Low impact (bulk)", len(g["bulk"]))
    m[3].metric("Still open", len(g["blockers"]))
    st.caption(f"Estimated review time: about {g['review_minutes']} minutes.")

    validation_panel(g)

    st.markdown("### Decisions")
    for c in g["cards"]:
        card_panel(c, g["can_review"])

    st.markdown("### Low-impact items")
    bulk_panel(g)

    st.markdown("### Gate")
    gate_panel(g)


def validation_panel(g: dict) -> None:
    """Validator subagent results: the gate stays closed while the latest draft report failed."""
    st.markdown("### Independent check (Validator)")
    v = g.get("validation") or {}
    if not v:
        st.warning("The Validator has not checked this draft yet. The gate opens after it does.")
        return
    for target, label in (("draft", "Draft"), ("execute", "Built tables")):
        r = v.get(target)
        if not r:
            continue
        box = {"passed": st.success, "warning": st.info, "failed": st.error}[r["status"]]
        box(f"{label}: {r['status']}. {r['summary']}.")
        st.table([{"Check": k, "Passed": n["passed"], "Warnings": n["warning"], "Failed": n["failed"]}
                  for k, n in sorted(r["by_category"].items())])
        if r["failed"]:
            with st.expander(f"{len(r['failed'])} failed check(s)", expanded=True):
                for c in r["failed"]:
                    st.markdown(f"**{c['name']}**  \n{c.get('detail') or ''}")
        if r["warnings"]:
            with st.expander(f"{len(r['warnings'])} warning(s)"):
                for c in r["warnings"]:
                    st.markdown(f"**{c['name']}**  \n{c.get('detail') or ''}")


def card_panel(c: dict, can_review: bool) -> None:
    body, status = c["body"], c["status"]
    mark = {"decided": "✔", "deferred": "⏸", "open": "○"}.get(status, "")
    with st.expander(f"{mark} [{render.TIER_BADGE[c['risk_tier']]}] {c['title']}", expanded=status != "decided"):
        if c["blocked_by"]:
            st.warning("Decide these first: " + "; ".join(c["blocked_by"]))
        render.render_sections(st, render.business_sections(body))
        if TECH:
            st.divider()
            render.render_sections(st, render.technical_sections(body))
        d = c["latest_decision"]
        if d:
            what = f"option {d['option_id']}" if d["action"] == "choose" else d["action"]
            st.success(f"Current decision: {what} by {d['reviewer']} ({d['reviewer_role']})"
                       + (f". Note: {d['reason']}" if d.get("reason") else ""))
        if not can_review:
            return
        rec = body["recommendation"]["option_id"]
        opts = body["options"]
        ids = [o["option_id"] for o in opts]
        with st.form(f"f_{c['card_id']}"):
            pick = st.radio("Your choice", ids, index=ids.index(rec) if rec in ids else 0,
                            format_func=lambda i: render.option_label(next(o for o in opts if o["option_id"] == i), rec))
            note = st.text_input("Note (required to defer)")
            clear = st.radio("Was this card clear?", ["Yes", "No"], horizontal=True, index=None)
            why_unclear = st.text_input("If not, what was unclear?")
            b1, b2 = st.columns(2)
            decide = b1.form_submit_button("Decide", type="primary", use_container_width=True)
            defer = b2.form_submit_button("Defer", use_container_width=True)
        if decide or defer:
            act(lambda: S.record_decision(
                c["card_id"], USER, ROLE, "choose" if decide else "defer", option_id=pick if decide else None,
                view_used="technical" if TECH else "business", reason=note or None,
                clarity_rating=None if clear is None else clear == "Yes", clarity_comment=why_unclear or None),
                "Decision recorded.")
            st.rerun()


def bulk_panel(g: dict) -> None:
    bulk = g["bulk"]
    if not bulk:
        st.caption("None.")
        return
    rows = [{"Status": b["status"], "Change": b["body"]["description"], "Why": b["body"]["reason"],
             **({"Action": (b["body"].get("payload") or {}).get("action", "")} if TECH else {})} for b in bulk]
    st.dataframe(pd.DataFrame(rows), hide_index=True, use_container_width=True)
    if TECH:
        for b in bulk:
            with st.expander(f"Payload: {b['title']}"):
                st.code(render.payload_preview(b), language="json")
                st.caption("Findings: " + ", ".join(b["body"].get("finding_ids") or []))
    if not g["can_review"]:
        return
    open_items = [b for b in bulk if b["status"] != "decided"]
    c1, c2 = st.columns([1, 2])
    if c1.button(f"Approve all {len(open_items)} open items", disabled=not open_items):
        act(lambda: S.bulk_approve(g["stage_run"]["stage_run_id"], USER, ROLE), "Low-impact items approved.")
        st.rerun()
    with c2.popover("Hold back one item"):
        titles = {b["title"]: b["card_id"] for b in open_items}
        if titles:
            t = st.selectbox("Item", list(titles))
            why = st.text_input("What is needed first?", key="bulk_defer_reason")
            if st.button("Defer this item"):
                act(lambda: S.record_decision(titles[t], USER, ROLE, "defer", reason=why), "Item deferred.")
                st.rerun()


def gate_panel(g: dict) -> None:
    srid = g["stage_run"]["stage_run_id"]
    if not g["can_review"]:
        return
    if g["blockers"]:
        st.caption(f"{len(g['blockers'])} item(s) still open or deferred; the gate can be approved when all are decided.")
    c1, c2 = st.columns(2)
    if c1.button("Approve gate", type="primary", disabled=bool(g["blockers"]), use_container_width=True):
        if act(lambda: S.approve_gate(srid), "Approved. Applying the decisions now.") is not None:
            go("Runs")
    with c2.popover("Reject and redraft", use_container_width=True):
        reason = st.text_area("What should the agent do differently?", key="reject_reason")
        if st.button("Reject gate"):
            act(lambda: S.reject_gate(srid, reason), "Rejected. Use Redraft on the Runs page.")
            st.rerun()


# ---- Sources --------------------------------------------------------------------------------------
def page_sources() -> None:
    st.header("Sources")
    rows = S.sources()
    if rows:
        st.dataframe(pd.DataFrame([{k: r.get(k) for k in ("source_id", "raw_catalog", "raw_schema", "domain_label",
                                                          "registered_by", "registered_at")} for r in rows]),
                     hide_index=True, use_container_width=True)
        with st.expander("View a registration"):
            pick = st.selectbox("Source", [r["source_id"] for r in rows], key="src_view")
            st.code(next(r for r in rows if r["source_id"] == pick)["config_yaml"], language="yaml")
    st.subheader("Register a source")
    st.caption("Registrations are create-only. The agents read the raw schema; they never change it.")
    with st.form("register"):
        c1, c2, c3 = st.columns(3)
        form = {"source_id": c1.text_input("Source id", help="lowercase letters, digits, underscores"),
                "raw_catalog": c2.text_input("Raw catalog"), "raw_schema": c3.text_input("Raw schema"),
                "target_catalog": c1.text_input("Target catalog", value=CATALOG),
                "domain_label": c2.text_input("Domain (optional)")}
        form["description"] = st.text_area("What is this data? (one paragraph, plain language)")
        c4, c5 = st.columns(2)
        form["include_tables"] = c4.text_area("Tables to include (one pattern per line, * allowed)", value="*")
        form["exclude_tables"] = c5.text_area("Tables to exclude (one pattern per line)")
        form["seed_questions"] = st.text_area("Questions the business wants answered (one per line)")
        c6, c7, c8 = st.columns(3)
        form["data_engineer"] = c6.text_input("Data engineer (email)", value=USER)
        form["data_owner"] = c7.text_input("Data owner (email)", value=USER)
        form["analyst"] = c8.text_input("Analyst (email)", value=USER)
        submitted = st.form_submit_button("Register", type="primary")
    if submitted:
        try:
            text = build_config_yaml(form)
            load_source_config(text)
        except Exception as e:
            st.error(f"Registration is not valid: {e}")
            return
        if act(lambda: S.register_source(text, USER), "Source registered."):
            st.rerun()


# ---- System check ---------------------------------------------------------------------------------
def page_health() -> None:
    st.header("System check")
    st.write("Starts the stage runner job with stage 0 (no-op). It should appear below as done.")
    if st.button("Run smoke test"):
        run_id = f"smoke-{uuid.uuid4().hex[:8]}"
        _ws().jobs.run_now(job_id=JOB_ID, job_parameters={"run_id": run_id, "stage": "0", "action": "draft"})
        st.success(f"Started stage runner for {run_id}.")
    rows = [r for r in S.store.select("stage_runs", {"stage": 0})]
    rows.sort(key=lambda r: str(r["updated_at"]), reverse=True)
    st.dataframe(pd.DataFrame([{k: r.get(k) for k in ("run_id", "status", "updated_at", "error_message")}
                               for r in rows[:10]]), hide_index=True, use_container_width=True)


{"Runs": page_runs, "Review": page_review, "Sources": page_sources, "System check": page_health}[page]()
