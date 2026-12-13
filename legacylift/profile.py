"""Column profiling and type inference over a legacy SQLite database."""
from __future__ import annotations

import re
import sqlite3
from collections import Counter
from dataclasses import dataclass, field

from . import parsers

EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[a-z]{2,}$", re.I)
PACKED = re.compile(r"^[A-Za-z0-9_-]+:\d+(;[A-Za-z0-9_-]+:\d+)*;?$")


@dataclass
class ColumnType:
    type: str
    confidence: float
    null_rate: float = 0.0
    date_formats: list[str] = field(default_factory=list)
    enum_values: list[str] = field(default_factory=list)
    distinct: int = 0
    unique: bool = False


def _share(pred, vals) -> float:
    if not vals:
        return 0.0
    ok = 0
    for v in vals:
        try:
            if pred(v):
                ok += 1
        except ValueError:
            pass
    return ok / len(vals)


def infer_column_type(values, threshold: float = 0.9) -> ColumnType:
    raw = [None if v is None else str(v) for v in values]
    vals = [v for v in raw if not parsers.is_null(v)]
    null_rate = 1 - len(vals) / len(raw) if raw else 0.0
    distinct = len(set(vals))
    unique = distinct == len(vals) and len(vals) > 0
    base = dict(null_rate=null_rate, distinct=distinct, unique=unique)
    if not vals:
        return ColumnType("text", 0.0, **base)

    checks = [
        ("integer", lambda v: parsers.parse_int(v) is not None),
        ("packed_list", lambda v: bool(PACKED.match(v.strip())) and ":" in v),
        ("email", lambda v: bool(EMAIL.match(v.strip()))),
    ]
    for name, pred in checks:
        s = _share(pred, vals)
        if s >= threshold:
            return ColumnType(name, s, **base)

    fmts = parsers.induce_date_formats(vals)
    if fmts:
        p = parsers.DateParser(fmts)
        s = _share(lambda v: p.parse(v) is not None, vals)
        if s >= threshold * 0.8:  # rarer formats are left to the repair loop
            return ColumnType("date", s, date_formats=fmts, **base)

    s = _share(lambda v: parsers.parse_money(v) is not None, vals)
    has_marker = any(re.search(r"(rs\.?|inr|₹|\.\d\d$|,\d{2,3})", v, re.I) for v in vals)
    if s >= threshold and has_marker:
        return ColumnType("money", s, **base)

    counts = Counter(vals)
    if len(vals) >= 20 and len(counts) <= 12 and max(map(len, counts)) <= 12:
        return ColumnType("enum", 1.0, enum_values=sorted(counts), **base)
    return ColumnType("text", 1.0, **base)


def profile_database(path, sample: int = 60) -> dict:
    """Profile each table from a *sample* of rows, as an engineer would on a first pass.
    Rare value shapes outside the sample are left for the validation/repair loop."""
    con = sqlite3.connect(path)
    out = {}
    tables = [r[0] for r in con.execute(
        "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")]
    for t in tables:
        cols = [r[1] for r in con.execute(f'PRAGMA table_info("{t}")')]
        n = con.execute(f'SELECT COUNT(*) FROM "{t}"').fetchone()[0]
        rows = con.execute(f'SELECT * FROM "{t}" ORDER BY rowid LIMIT {sample}').fetchall()
        prof = {}
        for i, c in enumerate(cols):
            ct = infer_column_type([r[i] for r in rows])
            # uniqueness must be judged on the full column, not the sample
            full = [r[0] for r in con.execute(f'SELECT "{c}" FROM "{t}"')]
            nonnull = [v for v in full if not parsers.is_null(v)]
            ct.unique = len(set(nonnull)) == len(nonnull) == n
            prof[c] = ct
        out[t] = {"rows": n, "columns": prof}
    con.close()
    return out


def detect_foreign_keys(path, prof: dict, min_containment: float = 0.95) -> list[dict]:
    """Candidate FK: a column whose non-null values are (almost) all contained in a unique
    column of another table. Returns evidence so the decision is auditable."""
    con = sqlite3.connect(path)
    keys = [(t, c) for t, p in prof.items() for c, ct in p["columns"].items() if ct.unique]
    fks = []
    for t, p in prof.items():
        for c, ct in p["columns"].items():
            if ct.unique or ct.type in ("money", "date", "packed_list", "enum"):
                continue
            rows = [v for (v,) in con.execute(f'SELECT "{c}" FROM "{t}"') if not parsers.is_null(v)]
            vals = set(rows)
            if len(vals) < 5:
                continue
            for kt, kc in keys:
                if kt == t:
                    continue
                kvals = {v for (v,) in con.execute(f'SELECT "{kc}" FROM "{kt}"')}
                # share of *rows* whose value exists in the key column; counting distinct
                # values instead would let a handful of one-off orphans hide a real FK
                cont = sum(v in kvals for v in rows) / len(rows)
                if cont >= min_containment:
                    fks.append({"table": t, "column": c, "ref_table": kt, "ref_column": kc,
                                "containment": round(cont, 4),
                                "orphans": sorted(vals - kvals)[:10]})
    con.close()
    return fks
