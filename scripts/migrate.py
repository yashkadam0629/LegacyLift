"""Run LegacyLift on a SQLite database.

  python scripts/migrate.py --demo                 # generate a messy legacy DB and migrate it
  python scripts/migrate.py legacy.db modern.db    # migrate your own SQLite file
"""
import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from legacylift.agent import ModernizationAgent  # noqa: E402
from legacylift.synth import make_legacy_db  # noqa: E402


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("source", nargs="?")
    ap.add_argument("target", nargs="?", default="out/modern.db")
    ap.add_argument("--demo", action="store_true")
    ap.add_argument("--max-repairs", type=int, default=3)
    a = ap.parse_args()
    out_dir = Path(a.target).parent
    out_dir.mkdir(parents=True, exist_ok=True)
    if a.demo or not a.source:
        a.source = str(out_dir / "legacy_demo.db")
        make_legacy_db(a.source, seed=42, n_customers=300, n_orders=1200)
        print(f"generated demo legacy database: {a.source}")
    agent = ModernizationAgent(a.source, a.target, log_path=out_dir / "decisions.jsonl",
                               max_repairs=a.max_repairs)
    r = agent.run()
    (out_dir / "schema_postgres.sql").write_text(r["postgres_ddl"] + "\n")
    (out_dir / "report.json").write_text(json.dumps(r, indent=2, default=str))
    c = r["checks"]
    print("\nrow conservation:")
    for t, s in c["row_conservation"].items():
        print(f"  {t:12s} source={s['source']:5d} migrated={s['migrated']:5d} "
              f"quarantined={s['rejected']:3d}  {'OK' if s['passed'] else 'FAIL'}")
    m = c["money_total"]
    print(f"money check ({m['column']}): source {m['source']} = target {m['target']} "
          f"+ quarantined {m['quarantined']}  {'OK' if m['passed'] else 'FAIL'}")
    print(f"foreign keys: {c['fk_integrity']['orphans_in_target']} orphans in target")
    print(f"quarantine reasons: {c['reject_reasons']}")
    for rep in r["repairs"]:
        print(f"repair: {rep['table']}.{rep['column']} +{rep['added_formats']} "
              f"({rep['failing_values']} values, e.g. {rep['examples'][:2]})")
    print(f"\nwrote {a.target}, {out_dir/'schema_postgres.sql'}, {out_dir/'decisions.jsonl'}")


if __name__ == "__main__":
    main()
