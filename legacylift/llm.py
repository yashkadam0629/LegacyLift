"""Optional LLM layer: lets a model on Amazon Bedrock drive the migration through tools.

The deterministic agent in agent.py does not need this. This module exposes the agent's
steps as tools (via ToolRegistry) and runs the standard Bedrock Converse tool-use loop, so
a model can inspect the profile, ask for the plan and read validation results before it
writes its summary for the engineer. Any client with a `converse(**kwargs)` method works,
which is how the tests run it without AWS."""
from __future__ import annotations

import json

from .agent import ModernizationAgent
from .registry import ToolArgumentError, ToolRegistry


def build_tools(agent: ModernizationAgent) -> ToolRegistry:
    reg = ToolRegistry()
    state: dict = {}

    @reg.tool
    def profile_source() -> dict:
        """Profile the legacy database: inferred column types, null rates and candidate keys."""
        agent.profile()
        return {t: {c: ct.type for c, ct in p["columns"].items()} for t, p in agent.prof.items()}

    @reg.tool
    def propose_plan() -> dict:
        """Build the target schema plan, with a rationale for every column."""
        agent.plan()
        return {t: {c: col["rationale"] for c, col in s["columns"].items()}
                for t, s in agent.tables.items()}

    @reg.tool
    def run_migration() -> dict:
        """Run the migration with validation and the date-format repair loop."""
        state["report"] = agent.run()
        r = state["report"]
        return {"checks": r["checks"], "rejected_rows": r["rejected_rows"],
                "repairs": r["repairs"]}

    @reg.tool
    def show_rejects(limit: int = 5) -> list:
        """Show quarantined rows and why they were rejected.

        limit: maximum rows to return
        """
        import sqlite3
        con = sqlite3.connect(agent.target)
        rows = con.execute("SELECT src_table, reason, column, value FROM _rejects LIMIT ?",
                           (limit,)).fetchall()
        con.close()
        return [dict(zip(["table", "reason", "column", "value"], r)) for r in rows]

    return reg


def run_tool_loop(client, model_id: str, registry: ToolRegistry, prompt: str,
                  max_turns: int = 8) -> dict:
    messages = [{"role": "user", "content": [{"text": prompt}]}]
    calls = []
    for _ in range(max_turns):
        resp = client.converse(modelId=model_id, messages=messages,
                               toolConfig=registry.bedrock_tool_config())
        msg = resp["output"]["message"]
        messages.append(msg)
        if resp.get("stopReason") != "tool_use":
            text = "".join(b.get("text", "") for b in msg["content"])
            return {"answer": text, "tool_calls": calls}
        results = []
        for block in msg["content"]:
            if "toolUse" not in block:
                continue
            tu = block["toolUse"]
            try:
                out = registry.call(tu["name"], tu.get("input", {}))
                status = "success"
            except ToolArgumentError as e:
                out, status = {"error": str(e)}, "error"
            calls.append({"name": tu["name"], "input": tu.get("input", {}), "status": status})
            results.append({"toolResult": {"toolUseId": tu["toolUseId"], "status": status,
                                           "content": [{"json": json.loads(
                                               json.dumps(out, default=str))}]}})
        messages.append({"role": "user", "content": results})
    return {"answer": None, "tool_calls": calls, "stopped": "max_turns"}


def bedrock_client(region: str = "ap-south-1"):  # pragma: no cover - needs AWS credentials
    import boto3
    return boto3.client("bedrock-runtime", region_name=region)
