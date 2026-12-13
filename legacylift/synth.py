"""Generates a deliberately messy legacy database plus the ground truth needed to score
a migration. Nothing here is copied from a real system; all names are synthetic."""
from __future__ import annotations

import json
import random
import sqlite3
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

FIRST = ["Aarav", "Diya", "Kabir", "Meera", "Rohan", "Sara", "Vihaan", "Anaya", "Arjun",
         "Ira", "Kian", "Myra", "Neel", "Pari", "Reyansh", "Tara", "Yash", "Zoya"]
LAST = ["Shah", "Iyer", "Patil", "Khan", "Desai", "Nair", "Joshi", "Kulkarni", "Rao",
        "Mehta", "Gupta", "Pillai", "Fernandes", "Sawant"]
CITIES = ["Mumbai", "Pune", "Thane", "Nashik", "Nagpur", "Bengaluru", "Delhi"]
STATUS = ["D", "C", "P", "R"]  # delivered, cancelled, pending, returned


def _fmt_date(d: date, rng: random.Random, common: list[str], rare: list[str], late: bool,
              rare_rate: float) -> tuple[str, str]:
    if late and rare and rng.random() < rare_rate:
        f = rng.choice(rare)
    else:
        f = rng.choice(common)
    return d.strftime(f), f


def _fmt_money(x: Decimal, rng: random.Random) -> str:
    style = rng.random()
    whole, frac = f"{x:.2f}".split(".")
    with_commas = f"{int(whole):,}"
    if style < 0.35:
        return f"{x:.2f}"
    if style < 0.6:
        return f"Rs. {with_commas}.{frac}"
    if style < 0.8:
        return f"₹{with_commas}" + ("" if frac == "00" else f".{frac}")
    return f"INR {x:.2f}"


def make_legacy_db(path, seed: int = 0, n_customers: int = 200, n_orders: int = 800,
                   sample_size: int = 60, rare_rate: float = 0.08, orphan_rate: float = 0.01,
                   variant: int = 0) -> dict:
    """Builds CUST_MASTER and ORD_HDR. Rare date formats only appear *after* the first
    `sample_size` rows, which is what a sampled profile would miss in practice.

    variant changes the dominant formats so the evaluation is not tuned to one layout."""
    rng = random.Random(seed)
    path = Path(path)
    if path.exists():
        path.unlink()
    cust_common = [["%d/%m/%Y"], ["%Y-%m-%d"], ["%d-%m-%Y"]][variant % 3]
    cust_rare = [["%d-%b-%Y", "%Y%m%d"], ["%d %b %Y"], ["%b %d, %Y", "%d.%m.%Y"]][variant % 3]
    ord_common = [["%Y-%m-%d"], ["%d/%m/%Y"], ["%Y/%m/%d"]][variant % 3]
    ord_rare = [["%d %b %Y"], ["%d-%b-%Y"], ["%Y%m%d"]][variant % 3]

    con = sqlite3.connect(path)
    con.execute("CREATE TABLE CUST_MASTER (CUST_ID TEXT, CUST_NM TEXT, EMAIL_ADDR TEXT, "
                "PH_NO TEXT, SIGNUP_DT TEXT, CITY TEXT)")
    con.execute("CREATE TABLE ORD_HDR (ORD_NO TEXT, CUST_REF TEXT, ORD_DT TEXT, ORD_AMT TEXT, "
                "STAT_CD TEXT, ITEMS TEXT)")

    cust_ids = []
    for i in range(n_customers):
        cid = f"C{10000 + i}"
        cust_ids.append(cid)
        fn, ln = rng.choice(FIRST), rng.choice(LAST)
        d = date(2019, 1, 1) + timedelta(days=rng.randrange(0, 1800))
        dt, _ = _fmt_date(d, rng, cust_common, cust_rare, i >= sample_size, rare_rate)
        if rng.random() < 0.03:
            dt = rng.choice(["N/A", "", None])
        email = f"{fn.lower()}.{ln.lower()}{i}@example.com" if rng.random() > 0.05 else "N/A"
        phone = f"+91 9{rng.randrange(10**8, 10**9)}"
        con.execute("INSERT INTO CUST_MASTER VALUES (?,?,?,?,?,?)",
                    (cid, f"{fn} {ln}", email, phone, dt, rng.choice(CITIES)))

    total = Decimal("0")
    n_items = 0
    valid_orders = 0
    for j in range(n_orders):
        ono = f"ORD-{j + 1:06d}"
        orphan = j >= sample_size and rng.random() < orphan_rate
        cref = f"C{90000 + j}" if orphan else rng.choice(cust_ids)
        d = date(2021, 1, 1) + timedelta(days=rng.randrange(0, 1300))
        dt, _ = _fmt_date(d, rng, ord_common, ord_rare, j >= sample_size, rare_rate)
        amt = Decimal(rng.randrange(4900, 2500000)) / 100
        amt_s = _fmt_money(amt, rng)
        if rng.random() < 0.02:
            amt_s, amt = "N/A", None
        k = rng.randint(1, 4)
        items = ";".join(f"SKU{rng.randint(1, 60)}:{rng.randint(1, 5)}" for _ in range(k))
        con.execute("INSERT INTO ORD_HDR VALUES (?,?,?,?,?,?)",
                    (ono, cref, dt, amt_s, rng.choice(STATUS), items))
        if not orphan:
            valid_orders += 1
            n_items += k
            if amt is not None:
                total += amt
    con.commit()
    con.close()

    truth = {
        "row_counts": {"CUST_MASTER": n_customers, "ORD_HDR": n_orders},
        "valid_orders": valid_orders,
        "order_total": str(total),
        "n_order_items": n_items,
        "types": {
            "CUST_MASTER": {"CUST_ID": "text", "CUST_NM": "text", "EMAIL_ADDR": "email",
                            "PH_NO": "text", "SIGNUP_DT": "date", "CITY": "enum"},
            "ORD_HDR": {"ORD_NO": "text", "CUST_REF": "text", "ORD_DT": "date",
                        "ORD_AMT": "money", "STAT_CD": "enum", "ITEMS": "packed_list"},
        },
        "foreign_keys": [["ORD_HDR", "CUST_REF", "CUST_MASTER", "CUST_ID"]],
        "primary_keys": {"CUST_MASTER": "CUST_ID", "ORD_HDR": "ORD_NO"},
    }
    path.with_suffix(".truth.json").write_text(json.dumps(truth, indent=2))
    return truth
