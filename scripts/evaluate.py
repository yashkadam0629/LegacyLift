"""Evaluate LegacyLift on many generated legacy databases.

For every database we know the true column types, keys, totals and item counts, so each
run is scored against ground truth rather than by eye. Each database is migrated twice:
with the repair loop and without it (max_repairs=0), to measure what the loop adds."""
import argparse
import json
import sqlite3
import statistics
import sys
import tempfile
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from legacylift.agent import ModernizationAgent  # noqa: E402
from legacylift.synth import make_legacy_db  # noqa: E402


def score(db, truth, out, log, max_repairs):
    agent = ModernizationAgent(db, out, log_path=log, max_repairs=max_repairs)
    r = agent.run()
    types_ok = types_n = 0
    for t, cols in truth["types"].items():
        for c, want in cols.items():
            types_n += 1
            types_ok += r["plan"][t][c]["type"] == want
    got_fk = {(f["table"], f["column"], f["ref_table"], f["ref_column"]) for f in r["foreign_keys"]}
    want_fk = {tuple(x) for x in truth["foreign_keys"]}
    pks_ok = all(agent.tables[t]["pk"] == pk for t, pk in truth["primary_keys"].items())
    con = sqlite3.connect(out)
    items = con.execute("SELECT COUNT(*) FROM ord_hdr_items").fetchone()[0]
    # true orphans reference customer ids that never existed (C9xxxx in the generator)
    caught = con.execute("SELECT COUNT(*) FROM _rejects WHERE reason='orphan_fk' "
                         "AND value LIKE 'C9%'").fetchone()[0]
    cascaded = con.execute("SELECT COUNT(*) FROM _rejects WHERE reason='orphan_fk' "
                           "AND value NOT LIKE 'C9%'").fetchone()[0]
    con.close()
    valid_total = Decimal(truth["order_total"])
    orphans_true = truth["row_counts"]["ORD_HDR"] - truth["valid_orders"]
    rejected_valid = r["rejected_rows"] - caught
    return {
        "type_accuracy": types_ok / types_n,
        "fk_precision": len(got_fk & want_fk) / len(got_fk) if got_fk else 0.0,
        "fk_recall": len(got_fk & want_fk) / len(want_fk),
        "pk_correct": pks_ok,
        "rows_total": sum(truth["row_counts"].values()),
        "rejected_rows": r["rejected_rows"],
        "valid_rows_rejected": rejected_valid,
        "orphans_true": orphans_true,
        "orphans_caught": caught,
        "cascaded_orders": cascaded,
        "money_exact": Decimal(r["checks"]["money_total"]["target"]) == valid_total,
        "items_exact": items == truth["n_order_items"],
        "all_checks_passed": r["checks"]["all_passed"],
        "repairs": len(r["repairs"]),
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--n", type=int, default=30)
    ap.add_argument("--out", default="reports/metrics.json")
    a = ap.parse_args()
    runs = {"with_repair": [], "no_repair": []}
    with tempfile.TemporaryDirectory() as d:
        d = Path(d)
        for i in range(a.n):
            db = d / f"legacy_{i}.db"
            truth = make_legacy_db(db, seed=1000 + i, n_customers=300, n_orders=1200,
                                   variant=i % 3)
            runs["with_repair"].append(score(db, truth, d / f"m{i}.db", d / f"l{i}.jsonl", 3))
            runs["no_repair"].append(score(db, truth, d / f"n{i}.db", d / f"k{i}.jsonl", 0))

    def summarise(rs):
        rows = sum(x["rows_total"] for x in rs)
        valid_rows = rows - sum(x["orphans_true"] for x in rs)
        return {
            "databases": len(rs),
            "rows": rows,
            "type_accuracy": round(statistics.mean(x["type_accuracy"] for x in rs), 4),
            "fk_precision": round(statistics.mean(x["fk_precision"] for x in rs), 4),
            "fk_recall": round(statistics.mean(x["fk_recall"] for x in rs), 4),
            "pk_correct_share": round(statistics.mean(x["pk_correct"] for x in rs), 4),
            "valid_rows_migrated_share": round(
                1 - sum(x["valid_rows_rejected"] for x in rs) / valid_rows, 4),
            "orphans_caught": f'{sum(x["orphans_caught"] for x in rs)}/{sum(x["orphans_true"] for x in rs)}',
            "orders_blocked_by_rejected_customer": sum(x["cascaded_orders"] for x in rs),
            "money_total_exact_share": round(statistics.mean(x["money_exact"] for x in rs), 4),
            "items_exact_share": round(statistics.mean(x["items_exact"] for x in rs), 4),
            "all_checks_passed_share": round(statistics.mean(x["all_checks_passed"] for x in rs), 4),
            "mean_repairs": round(statistics.mean(x["repairs"] for x in rs), 2),
        }
    res = {k: summarise(v) for k, v in runs.items()}
    Path(a.out).parent.mkdir(parents=True, exist_ok=True)
    Path(a.out).write_text(json.dumps(res, indent=2))
    print(json.dumps(res, indent=2))


if __name__ == "__main__":
    main()
