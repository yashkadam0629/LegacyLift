"""The modernization agent: profile -> plan -> migrate -> validate -> (repair -> migrate)* -> report.

Each step writes a JSONL event with its inputs, decision and rationale so a reviewer can
trace why the target schema looks the way it does."""
from __future__ import annotations

import json
import re
import sqlite3
import time
from decimal import Decimal
from pathlib import Path

from . import parsers
from .profile import detect_foreign_keys, profile_database


def snake(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_")


class DecisionLog:
    def __init__(self, path):
        self.path = Path(path)
        self.path.write_text("")

    def write(self, step: str, **data):
        with self.path.open("a") as f:
            f.write(json.dumps({"ts": round(time.time(), 3), "step": step, **data},
                               default=str) + "\n")


class ModernizationAgent:
    def __init__(self, source, target, log_path="decisions.jsonl", max_repairs: int = 3,
                 sample: int = 60):
        self.source, self.target = Path(source), Path(target)
        self.log = DecisionLog(log_path)
        self.max_repairs = max_repairs
        self.sample = sample
        self.repairs: list[dict] = []

    # ---------------- plan ----------------
    def profile(self):
        self.prof = profile_database(self.source, sample=self.sample)
        self.fks = detect_foreign_keys(self.source, self.prof)
        self.log.write("profile", tables={t: {"rows": p["rows"], "columns": {
            c: {"type": ct.type, "confidence": round(ct.confidence, 3),
                "null_rate": round(ct.null_rate, 3), "unique": ct.unique,
                "date_formats": ct.date_formats} for c, ct in p["columns"].items()}}
            for t, p in self.prof.items()}, foreign_keys=self.fks)

    def plan(self):
        fk_by_col = {(f["table"], f["column"]): f for f in self.fks}
        tables = {}
        # parents first so child rows can be checked against migrated keys
        order = sorted(self.prof, key=lambda t: sum(1 for f in self.fks if f["table"] == t))
        for t in order:
            cols = self.prof[t]["columns"]
            uniques = [c for c, ct in cols.items() if ct.unique]
            pk = next((c for c in uniques if re.search(r"(id|no|code)$", c, re.I)),
                      uniques[0] if uniques else None)
            spec = {"name": snake(t), "pk": pk, "columns": {}, "children": []}
            for c, ct in cols.items():
                col = {"target": snake(c), "type": ct.type}
                why = f"{ct.confidence:.0%} of sampled values parse as {ct.type}"
                if ct.type == "date":
                    col["formats"] = ct.date_formats
                    why += f" using {ct.date_formats}"
                if ct.type == "enum":
                    col["values"] = ct.enum_values
                    why = f"only {len(ct.enum_values)} distinct short codes -> CHECK constraint"
                if (t, c) in fk_by_col:
                    f = fk_by_col[(t, c)]
                    col["references"] = (snake(f["ref_table"]), snake(f["ref_column"]))
                    why = (f"{f['containment']:.1%} of values exist in "
                           f"{f['ref_table']}.{f['ref_column']} -> foreign key; "
                           f"non-matching rows are quarantined, not dropped")
                if ct.type == "packed_list":
                    child = f"{snake(t)}_items"
                    spec["children"].append({"name": child, "source_col": c})
                    why = "repeating group 'KEY:QTY;...' violates 1NF -> child table " + child
                col["rationale"] = why
                spec["columns"][c] = col
                self.log.write("plan", table=t, column=c, decision=col, rationale=why)
            tables[t] = spec
        self.tables = tables
        self.order = order

    # ---------------- DDL ----------------
    def postgres_ddl(self) -> str:
        pg = {"integer": "BIGINT", "money": "NUMERIC(14,2)", "date": "DATE",
              "email": "TEXT", "enum": "TEXT", "text": "TEXT"}
        out = []
        for t in self.order:
            spec = self.tables[t]
            lines = []
            for c, col in spec["columns"].items():
                if col["type"] == "packed_list":
                    continue
                line = f"  {col['target']} {pg[col['type']]}"
                if c == spec["pk"]:
                    line += " PRIMARY KEY"
                if col["type"] == "enum":
                    vals = ", ".join(f"'{v}'" for v in col["values"])
                    line += f" CHECK ({col['target']} IN ({vals}))"
                if col["type"] == "email":
                    line += f" CHECK ({col['target']} ~* '^[^@\\s]+@[^@\\s]+\\.[a-z]{{2,}}$')"
                if "references" in col:
                    rt, rc = col["references"]
                    line += f" REFERENCES {rt}({rc})"
                lines.append(line)
            out.append(f"CREATE TABLE {spec['name']} (\n" + ",\n".join(lines) + "\n);")
            for ch in spec["children"]:
                pkcol = spec["columns"][spec["pk"]]["target"]
                out.append(
                    f"CREATE TABLE {ch['name']} (\n  {pkcol} TEXT NOT NULL REFERENCES "
                    f"{spec['name']}({pkcol}),\n  line_no INT NOT NULL,\n  sku TEXT NOT NULL,\n"
                    f"  qty INT NOT NULL CHECK (qty > 0),\n  PRIMARY KEY ({pkcol}, line_no)\n);")
        return "\n\n".join(out)

    # ---------------- migrate ----------------
    def _convert(self, col, raw, date_parsers):
        if parsers.is_null(raw):
            return None
        t = col["type"]
        if t == "integer":
            return parsers.parse_int(raw)
        if t == "money":
            return str(parsers.parse_money(raw).quantize(Decimal("0.01")))
        if t == "date":
            return date_parsers[col["target"]].parse(raw).isoformat()
        if t == "enum" and str(raw).strip() not in col["values"]:
            raise ValueError(f"unexpected code {raw!r}")
        return str(raw).strip()

    def migrate(self):
        if self.target.exists():
            self.target.unlink()
        src = sqlite3.connect(self.source)
        dst = sqlite3.connect(self.target)
        dst.execute("CREATE TABLE _rejects (src_table TEXT, src_rowid INT, reason TEXT, "
                    "column TEXT, value TEXT, raw TEXT)")
        self.stats = {}
        keys: dict[tuple[str, str], set] = {}
        for t in self.order:
            spec = self.tables[t]
            cols = [c for c, col in spec["columns"].items() if col["type"] != "packed_list"]
            tcols = [spec["columns"][c]["target"] for c in cols]
            dst.execute(f"CREATE TABLE {spec['name']} ({', '.join(tcols)})")
            pkcol = spec["columns"][spec["pk"]]["target"]
            for ch in spec["children"]:
                dst.execute(f"CREATE TABLE {ch['name']} ({pkcol}, line_no, sku, qty)")
            date_parsers = {col["target"]: parsers.DateParser(col.get("formats", []))
                            for col in spec["columns"].values() if col["type"] == "date"}
            names = [r[1] for r in src.execute(f'PRAGMA table_info("{t}")')]
            migrated = rejected = 0
            mkeys = set()
            for row in src.execute(f'SELECT rowid, * FROM "{t}"'):
                rowid, rec = row[0], dict(zip(names, row[1:]))
                out, children, err = [], [], None
                for c, col in spec["columns"].items():
                    raw = rec[c]
                    try:
                        if col["type"] == "packed_list":
                            children = [] if parsers.is_null(raw) else parsers.parse_packed(raw)
                            continue
                        v = self._convert(col, raw, date_parsers)
                        if "references" in col and v is not None and v not in keys.get(
                                col["references"], set()):
                            raise LookupError(f"{v} not found in {col['references'][0]}")
                        out.append(v)
                    except LookupError as e:
                        err = ("orphan_fk", c, raw, str(e))
                        break
                    except ValueError as e:
                        err = (f"{col['type']}_parse", c, raw, str(e))
                        break
                if err:
                    rejected += 1
                    dst.execute("INSERT INTO _rejects VALUES (?,?,?,?,?,?)",
                                (t, rowid, err[0], err[1], None if err[2] is None else str(err[2]),
                                 json.dumps(rec, default=str)))
                    continue
                dst.execute(f"INSERT INTO {spec['name']} VALUES ({','.join('?' * len(out))})", out)
                pk_val = out[cols.index(spec["pk"])]
                mkeys.add(pk_val)
                for ch in spec["children"]:
                    for n, (sku, qty) in enumerate(children, 1):
                        dst.execute(f"INSERT INTO {ch['name']} VALUES (?,?,?,?)",
                                    (pk_val, n, sku, qty))
                migrated += 1
            keys[(spec["name"], pkcol)] = mkeys
            self.stats[t] = {"migrated": migrated, "rejected": rejected}
        dst.commit()
        src.close()
        dst.close()
        self.log.write("migrate", stats=self.stats,
                       date_formats={t: {c: col.get("formats") for c, col in s["columns"].items()
                                         if col["type"] == "date"} for t, s in self.tables.items()})

    # ---------------- validate ----------------
    def validate(self) -> dict:
        src = sqlite3.connect(self.source)
        dst = sqlite3.connect(self.target)
        checks = {"row_conservation": {}}
        ok = True
        for t in self.order:
            n = src.execute(f'SELECT COUNT(*) FROM "{t}"').fetchone()[0]
            s = self.stats[t]
            passed = s["migrated"] + s["rejected"] == n
            ok &= passed
            checks["row_conservation"][t] = {**s, "source": n, "passed": passed}

        # money: every parseable source amount must be either in the target or quarantined
        for t, spec in self.tables.items():
            for c, col in spec["columns"].items():
                if col["type"] != "money":
                    continue
                def total(vals):
                    acc = Decimal("0")
                    for (v,) in vals:
                        if not parsers.is_null(v):
                            try:
                                acc += parsers.parse_money(v)
                            except ValueError:
                                pass
                    return acc
                source = total(src.execute(f'SELECT "{c}" FROM "{t}"'))
                target = total(dst.execute(f"SELECT {col['target']} FROM {spec['name']}"))
                quarantined = Decimal("0")
                for (raw,) in dst.execute("SELECT raw FROM _rejects WHERE src_table=?", (t,)):
                    v = json.loads(raw).get(c)
                    if not parsers.is_null(v):
                        try:
                            quarantined += parsers.parse_money(v)
                        except ValueError:
                            pass
                passed = source == target + quarantined
                ok &= passed
                checks["money_total"] = {"column": f"{t}.{c}", "source": str(source),
                                         "target": str(target), "quarantined": str(quarantined),
                                         "passed": passed}

        orphans = 0
        for t, spec in self.tables.items():
            for c, col in spec["columns"].items():
                if "references" in col:
                    rt, rc = col["references"]
                    orphans += dst.execute(
                        f"SELECT COUNT(*) FROM {spec['name']} x LEFT JOIN {rt} p "
                        f"ON x.{col['target']} = p.{rc} WHERE p.{rc} IS NULL "
                        f"AND x.{col['target']} IS NOT NULL").fetchone()[0]
        checks["fk_integrity"] = {"orphans_in_target": orphans, "passed": orphans == 0}
        ok &= orphans == 0

        reasons = dict(dst.execute("SELECT reason, COUNT(*) FROM _rejects GROUP BY reason"))
        checks["reject_reasons"] = reasons
        checks["all_passed"] = bool(ok)
        src.close()
        dst.close()
        self.log.write("validate", checks=checks)
        return checks

    # ---------------- repair ----------------
    def repair(self) -> bool:
        """Look at quarantined date values and try to induce the formats the sample missed.
        Only data-format problems are repairable; orphan rows stay quarantined for a human."""
        dst = sqlite3.connect(self.target)
        rows = dst.execute("SELECT src_table, column, value FROM _rejects "
                           "WHERE reason='date_parse'").fetchall()
        dst.close()
        changed = False
        by_col: dict[tuple[str, str], list[str]] = {}
        for t, c, v in rows:
            by_col.setdefault((t, c), []).append(v)
        for (t, c), vals in by_col.items():
            new = parsers.induce_date_formats(vals, min_coverage=0.5)
            col = self.tables[t]["columns"][c]
            new = [f for f in new if f not in col["formats"]]
            if new:
                col["formats"] = col["formats"] + new
                changed = True
                rec = {"table": t, "column": c, "added_formats": new,
                       "examples": vals[:3], "failing_values": len(vals)}
                self.repairs.append(rec)
                self.log.write("repair", **rec,
                               rationale=f"{len(vals)} quarantined values matched {new}")
        return changed

    # ---------------- run ----------------
    def run(self) -> dict:
        self.profile()
        self.plan()
        self.migrate()
        checks = self.validate()
        for _ in range(self.max_repairs):
            if not checks["reject_reasons"].get("date_parse"):
                break
            if not self.repair():
                break
            self.migrate()
            checks = self.validate()
        rejected = sum(s["rejected"] for s in self.stats.values())
        report = {"checks": checks, "rejected_rows": rejected, "repairs": self.repairs,
                  "postgres_ddl": self.postgres_ddl(),
                  "plan": {t: {c: {k: v for k, v in col.items()} for c, col in s["columns"].items()}
                           for t, s in self.tables.items()},
                  "foreign_keys": self.fks}
        self.log.write("report", rejected_rows=rejected, all_passed=checks["all_passed"],
                       repairs=len(self.repairs))
        return report
