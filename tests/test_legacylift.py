"""Tests for LegacyLift. Written before the implementation; each one pins a behaviour
the agent must keep."""
import json
import sqlite3
from decimal import Decimal

import pytest

from legacylift import parsers, registry
from legacylift.synth import make_legacy_db
from legacylift.agent import ModernizationAgent
from legacylift.profile import profile_database, infer_column_type


# ---------- parsers ----------

@pytest.mark.parametrize("raw,expected", [
    ("1234.50", Decimal("1234.50")),
    ("Rs. 1,234.50", Decimal("1234.50")),
    ("₹1,00,000", Decimal("100000")),
    ("INR 99", Decimal("99")),
    ("  42 ", Decimal("42")),
])
def test_parse_money(raw, expected):
    assert parsers.parse_money(raw) == expected


@pytest.mark.parametrize("raw", ["N/A", "", None, "-", "NULL", "null"])
def test_null_sentinels(raw):
    assert parsers.is_null(raw)


def test_parse_money_rejects_garbage():
    with pytest.raises(ValueError):
        parsers.parse_money("twelve")


def test_date_parser_only_uses_given_formats():
    p = parsers.DateParser(["%Y-%m-%d"])
    assert str(p.parse("2023-03-12")) == "2023-03-12"
    with pytest.raises(ValueError):
        p.parse("12-Mar-2023")


def test_induce_date_format_resolves_day_month_ambiguity():
    # 25/03 can only be day-first, so the inducer must pick %d/%m/%Y
    values = ["25/03/2023", "01/02/2023", "13/12/2022"]
    assert parsers.induce_date_formats(values) == ["%d/%m/%Y"]


def test_induce_date_format_returns_nothing_for_non_dates():
    assert parsers.induce_date_formats(["hello", "world"]) == []


# ---------- type inference ----------

def test_infer_types():
    assert infer_column_type(["1", "2", "30"]).type == "integer"
    assert infer_column_type(["Rs. 10.50", "₹1,200", "N/A"]).type == "money"
    assert infer_column_type(["2023-01-05", "2023-02-07"]).type == "date"
    assert infer_column_type(["a@x.com", "b@y.in"]).type == "email"
    assert infer_column_type(["SKU1:2;SKU7:1", "SKU3:4"]).type == "packed_list"
    assert infer_column_type(["D", "C", "P", "D", "C"] * 10).type == "enum"


# ---------- tool registry ----------

def test_tool_registry_builds_schema_from_type_hints():
    reg = registry.ToolRegistry()

    @reg.tool
    def refund(order_id: str, amount: float, notify: bool = False) -> dict:
        """Refund part of an order.

        order_id: the order to refund
        amount: amount in rupees
        """
        return {"ok": True, "order_id": order_id, "amount": amount}

    spec = reg.bedrock_tool_config()["tools"][0]["toolSpec"]
    schema = spec["inputSchema"]["json"]
    assert spec["name"] == "refund"
    assert schema["properties"]["amount"]["type"] == "number"
    assert schema["properties"]["order_id"]["description"] == "the order to refund"
    assert schema["required"] == ["order_id", "amount"]
    assert reg.call("refund", {"order_id": "A1", "amount": 5})["ok"] is True


def test_tool_registry_rejects_bad_arguments():
    reg = registry.ToolRegistry()

    @reg.tool
    def f(n: int) -> int:
        """Double a number."""
        return n * 2

    with pytest.raises(registry.ToolArgumentError):
        reg.call("f", {})
    with pytest.raises(registry.ToolArgumentError):
        reg.call("f", {"n": "x"})
    with pytest.raises(registry.ToolArgumentError):
        reg.call("f", {"n": 1, "extra": 2})


# ---------- end to end ----------

@pytest.fixture
def legacy(tmp_path):
    path = tmp_path / "legacy.db"
    truth = make_legacy_db(path, seed=7, n_customers=120, n_orders=400)
    return path, truth


def test_profile_finds_tables(legacy):
    path, _ = legacy
    prof = profile_database(path)
    assert {"CUST_MASTER", "ORD_HDR"} <= set(prof)


def test_agent_conserves_every_row(legacy, tmp_path):
    path, truth = legacy
    out = tmp_path / "modern.db"
    report = ModernizationAgent(path, out, log_path=tmp_path / "log.jsonl").run()
    for table, n in truth["row_counts"].items():
        c = report["checks"]["row_conservation"][table]
        assert c["migrated"] + c["rejected"] == n


def test_agent_money_totals_match(legacy, tmp_path):
    path, truth = legacy
    report = ModernizationAgent(path, tmp_path / "m.db", log_path=tmp_path / "l.jsonl").run()
    assert report["checks"]["money_total"]["passed"]
    assert Decimal(report["checks"]["money_total"]["target"]) == Decimal(truth["order_total"])


def test_agent_normalises_packed_items_and_keeps_fk_integrity(legacy, tmp_path):
    path, truth = legacy
    out = tmp_path / "m.db"
    ModernizationAgent(path, out, log_path=tmp_path / "l.jsonl").run()
    con = sqlite3.connect(out)
    n_items = con.execute("SELECT COUNT(*) FROM ord_hdr_items").fetchone()[0]
    assert n_items == truth["n_order_items"]
    orphans = con.execute(
        "SELECT COUNT(*) FROM ord_hdr o LEFT JOIN cust_master c ON o.cust_ref = c.cust_id "
        "WHERE c.cust_id IS NULL AND o.cust_ref IS NOT NULL").fetchone()[0]
    assert orphans == 0


def test_repair_loop_recovers_rare_date_formats(legacy, tmp_path):
    path, _ = legacy
    no_repair = ModernizationAgent(path, tmp_path / "a.db", log_path=tmp_path / "a.jsonl",
                                   max_repairs=0).run()
    with_repair = ModernizationAgent(path, tmp_path / "b.db", log_path=tmp_path / "b.jsonl").run()
    assert with_repair["rejected_rows"] < no_repair["rejected_rows"]
    assert with_repair["repairs"], "expected at least one repair step"


def test_decision_log_is_traceable(legacy, tmp_path):
    path, _ = legacy
    log = tmp_path / "log.jsonl"
    ModernizationAgent(path, tmp_path / "m.db", log_path=log).run()
    events = [json.loads(line) for line in log.read_text().splitlines()]
    steps = {e["step"] for e in events}
    assert {"profile", "plan", "migrate", "validate", "report"} <= steps
    assert all("rationale" in e for e in events if e["step"] == "plan")


def test_postgres_ddl_is_generated(legacy, tmp_path):
    path, _ = legacy
    report = ModernizationAgent(path, tmp_path / "m.db", log_path=tmp_path / "l.jsonl").run()
    ddl = report["postgres_ddl"]
    assert "CREATE TABLE cust_master" in ddl
    assert "NUMERIC(14,2)" in ddl
    assert "REFERENCES cust_master" in ddl


# ---------- LLM tool loop (fake Bedrock client) ----------

class FakeBedrock:
    """Scripted stand-in for bedrock-runtime: calls a bad tool, then real ones, then answers."""
    def __init__(self):
        self.turn = 0
        self.seen = []

    def converse(self, modelId, messages, toolConfig):
        self.seen.append(messages[-1])
        self.turn += 1
        def use(i, name, inp):
            return {"toolUse": {"toolUseId": f"t{i}", "name": name, "input": inp}}
        script = {
            1: [use(1, "show_rejects", {"limit": "five"})],
            2: [use(2, "run_migration", {})],
            3: [use(3, "show_rejects", {"limit": 3})],
        }
        if self.turn in script:
            return {"stopReason": "tool_use",
                    "output": {"message": {"role": "assistant", "content": script[self.turn]}}}
        return {"stopReason": "end_turn",
                "output": {"message": {"role": "assistant",
                                       "content": [{"text": "Migration done."}]}}}


def test_bedrock_tool_loop_with_fake_client(legacy, tmp_path):
    from legacylift.llm import build_tools, run_tool_loop
    path, _ = legacy
    agent = ModernizationAgent(path, tmp_path / "m.db", log_path=tmp_path / "l.jsonl")
    client = FakeBedrock()
    out = run_tool_loop(client, "any-model", build_tools(agent), "Migrate this database")
    assert out["answer"] == "Migration done."
    assert [c["status"] for c in out["tool_calls"]] == ["error", "success", "success"]
    # the bad call's error went back to the model instead of crashing the loop
    first_result = client.seen[1]["content"][0]["toolResult"]
    assert first_result["status"] == "error"


def test_postgres_ddl_parses_with_real_postgres_parser(legacy, tmp_path):
    pglast = pytest.importorskip("pglast")
    path, _ = legacy
    report = ModernizationAgent(path, tmp_path / "m.db", log_path=tmp_path / "l.jsonl").run()
    assert len(pglast.parse_sql(report["postgres_ddl"])) == 3
