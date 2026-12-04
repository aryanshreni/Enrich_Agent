"""Stage 3 glossary: builder checks, card building, reviewer choices and Validator checks (no workspace)."""
import json

import agents.stages.s3_glossary as s3
from agents.common.packet import BulkItem, ReviewCard
from agents.validation.stage3 import consistency_checks, coverage_checks, object_checks, validate_written

MAPPING = {"target_catalog": "cat", "target_schema": "src_silver", "tables": [
    {"target_table": "orders", "comment": "One row per order", "business_key": ["order_id"], "columns": [
        {"target_column": "order_id", "target_type": "bigint", "comment": "Order key"},
        {"target_column": "amount", "target_type": "double", "comment": "Order value in USD"},
        {"target_column": "approved_on", "target_type": "date", "comment": "Approval date"},
        {"target_column": "load_seq", "target_type": "int", "comment": "Loader counter"},
        {"target_column": "old", "target_type": "int", "comment": "dropped", "drop": True}]}]}
CAT = s3.silver_catalog(MAPPING)


def term(**kw):
    base = {"term": "Order", "kind": "entity", "definition": "A customer order placed for delivery.",
            "alternative_definition": "Any order, including cancelled ones.",
            "column_mappings": [{"table_name": "orders", "column_name": "order_id"}]}
    base.update(kw)
    return json.dumps(base)


class FakeSql:
    def __init__(self, live=None):
        self.live = live or {}

    def run(self, q):
        if "information_schema.columns" in q and "table_schema =" in q and "GROUP BY" not in q:
            return {"query_id": "q0", "columns": ["table_name", "column_name"],
                    "rows": [[t, c] for t, cs in self.live.items() for c in cs], "truncated": False}
        return {"query_id": "q1", "columns": ["x", "row_count"], "rows": [[1, 5]], "truncated": False}


def test_required_columns_are_keys_and_numeric_non_keys_only():
    assert s3.required_columns(CAT) == [("orders", "order_id"), ("orders", "amount"), ("orders", "load_seq")]
    assert "old" not in CAT["orders"]["columns"]  # dropped columns are not mappable


def test_builder_rejects_unknown_columns_collisions_and_missing_alternative():
    b = s3.TermBuilder(CAT)
    assert b.add_term(term())["accepted"]
    assert not b.add_term(term(term="Thing", column_mappings=[{"table_name": "orders", "column_name": "old"}]))["accepted"]
    assert not b.add_term(term(term="Purchase", synonyms=["order"]))["accepted"]          # synonym = existing term
    assert not b.add_term(term(term="Order value", kind="measure", alternative_definition=None,
                               column_mappings=[{"table_name": "orders", "column_name": "amount"}]))["accepted"]
    assert not b.add_term(term(term="Sql term", definition="select amount from orders where x = 1 is it"))["accepted"]
    assert b.missing() == ["orders.amount", "orders.load_seq"]
    assert b.add_term(term(term="Order value", kind="measure", synonyms=["revenue"],
                           column_mappings=[{"table_name": "orders", "column_name": "amount"}]))["accepted"]
    assert not b.waive_column("orders", "approved_on", "not required so cannot be waived")["accepted"]
    assert b.waive_column("orders", "load_seq", "technical loader counter, no business meaning")["accepted"]
    # a role must play an entity term that exists
    assert b.add_term(term(term="Approval date", kind="role", role_of="Calendar date", alternative_definition=None,
                           column_mappings=[{"table_name": "orders", "column_name": "approved_on"}]))["accepted"]
    assert any("role_of" in p for p in b.final_problems())
    assert b.add_term(term(term="Calendar date", is_conceptual=True, column_mappings=[]))["accepted"]
    assert b.final_problems() == []


def _glossary():
    b = s3.TermBuilder(CAT)
    for t in [term(), term(term="Order value", kind="measure", column_mappings=[{"table_name": "orders", "column_name": "amount"}]),
              term(term="Calendar date", is_conceptual=True, column_mappings=[]),
              term(term="Approval date", kind="role", role_of="Calendar date", alternative_definition=None,
                   column_mappings=[{"table_name": "orders", "column_name": "approved_on"}]),
              term(term="Order status note", kind="attribute", alternative_definition=None,
                   column_mappings=[{"table_name": "orders", "column_name": "approved_on"}])]:
        assert b.add_term(t)["accepted"], t
    b.waive_column("orders", "load_seq", "technical loader counter, no business meaning")
    return s3.Glossary(source_id="src", run_id="r1", silver_catalog="cat", silver_schema="src_silver",
                       terms=list(b.terms.values()), waivers=list(b.waivers.values()))


def test_cards_by_kind():
    g = _glossary()
    items = {t.term: s3.term_item(t, "`cat`.`src_silver`", FakeSql()) for t in g.terms}
    assert isinstance(items["Order"], ReviewCard) and items["Order"].risk_tier.value == "high"
    assert [o.option_id for o in items["Order"].options] == ["A", "B", "C"]
    assert isinstance(items["Approval date"], ReviewCard) and items["Approval date"].risk_tier.value == "medium"
    assert [o.option_id for o in items["Approval date"].options] == ["A", "B"]
    assert isinstance(items["Order status note"], BulkItem)
    assert isinstance(items["Calendar date"], ReviewCard)  # conceptual entity still gets a card with evidence


class FakeStore:
    def __init__(self, cards, decisions):
        self.cards, self.decisions = cards, decisions

    def select(self, table, where=None, **_):
        if table == "review_cards":
            return self.cards
        return [d for d in self.decisions if d["card_id"] == where["card_id"]]


def test_approved_glossary_applies_choices(monkeypatch):
    g = _glossary()
    monkeypatch.setattr(s3, "draft_glossary", lambda store, sid: g)
    sql, cards, decisions = FakeSql(), [], []
    choice = {"Order": ("choose", "B"), "Order value": ("choose", "C"), "Calendar date": ("choose", "A"),
              "Approval date": ("choose", "A"), "Order status note": ("bulk_approve", None)}
    for t in g.terms:
        item = s3.term_item(t, "`cat`.`src_silver`", sql)
        cid = f"c:{t.term}"
        cards.append({"card_id": cid, "packet_json": item.model_dump_json()})
        a, o = choice[t.term]
        decisions.append({"card_id": cid, "action": a, "option_id": o, "edits_json": None, "decided_at": "1"})
    w = s3.waiver_item(g.waivers[0])
    cards.append({"card_id": "c:w", "packet_json": w.model_dump_json()})
    out = {t.term: t for t in s3.approved_glossary(FakeStore(cards, decisions), "sr").terms}
    assert set(out) == {"Order", "Calendar date", "Approval date", "Order status note"}   # measure left out
    assert out["Order"].definition == "Any order, including cancelled ones."                # alternative wording
    assert out["Approval date"].kind == "role"
    # leaving out the entity a role plays turns the role into a plain attribute
    decisions[2]["option_id"] = "C"
    out = {t.term: t for t in s3.approved_glossary(FakeStore(cards, decisions), "sr").terms}
    assert "Calendar date" not in out and out["Approval date"].kind == "attribute" and out["Approval date"].role_of is None


def test_validator_checks_catch_problems():
    g = _glossary()
    live = {"orders": {"order_id", "amount", "approved_on", "load_seq"}}
    assert all(c.status == "passed" for c in object_checks(g, live) + coverage_checks(g, CAT) + consistency_checks(g))
    live_missing = {"orders": {"order_id", "approved_on", "load_seq"}}                    # amount gone from live silver
    assert any(c.status == "failed" for c in object_checks(g, live_missing))
    g2 = g.model_copy(update={"waivers": []})
    assert any(c.status == "failed" for c in coverage_checks(g2, CAT))
    bad = g.model_copy(update={"terms": [t if t.term != "Order value" else t.model_copy(update={"synonyms": ["order"]})
                                         for t in g.terms]})
    assert any(c.status == "failed" and c.check_id == "mapping:synonyms" for c in consistency_checks(bad))


def test_critic_false_missing_column_blocker_is_overruled_only_when_columns_exist():
    from agents.validation.report import VCheck
    from agents.validation.stage3 import ground_critic
    g = _glossary()
    mk = lambda: [VCheck(check_id="critic:term:order_value:0", category="critic", name="x", status="failed",
                         detail="orders has no amount column; the mapping is wrong"),
                  VCheck(check_id="critic:term:order:1", category="critic", name="y", status="failed",
                         detail="the definition says delivery but 40% are pickups")]
    live = {"orders": {"order_id", "amount", "approved_on", "load_seq"}}
    out = ground_critic(mk(), g, live)
    assert out[0].status == "warning" and "overruled" in out[0].detail
    assert out[1].status == "failed"                                     # a real factual blocker stays
    out = ground_critic(mk(), g, {"orders": {"order_id", "approved_on", "load_seq"}})
    assert out[0].status == "failed"                                     # column really missing: stays


def test_validate_written_reconciles_rows():
    from tools.glossary import to_row
    g = _glossary()
    rows = [to_row(t, source_id="src", run_id="r1", origin="generated", status="approved", at="now") for t in g.terms]
    sql = FakeSql({"orders": {"order_id", "amount", "approved_on", "load_seq"}})
    assert validate_written(stage_run_id="s", run_id="r1", glossary=g, rows=rows, sql=sql).status == "passed"
    assert validate_written(stage_run_id="s", run_id="r1", glossary=g, rows=rows[1:], sql=sql).status == "failed"
    rows[0]["column_mappings"] = [{"table_name": "orders", "column_name": "amount"}]
    assert validate_written(stage_run_id="s", run_id="r1", glossary=g, rows=rows, sql=sql).status == "failed"
