"""Value parsers for messy legacy data. Every parser raises ValueError instead of guessing."""
from __future__ import annotations

import re
from datetime import date, datetime
from decimal import Decimal, InvalidOperation

NULL_SENTINELS = {"", "n/a", "na", "null", "none", "-", "--", "nil", "?"}

CANDIDATE_DATE_FORMATS = [
    "%Y-%m-%d", "%d/%m/%Y", "%m/%d/%Y", "%d-%m-%Y", "%d-%b-%Y", "%d %b %Y",
    "%b %d, %Y", "%Y%m%d", "%d.%m.%Y", "%Y/%m/%d", "%d/%m/%y", "%d-%b-%y",
]

_MONEY_PREFIX = re.compile(r"^(rs\.?|inr|₹|\$|usd)\s*", re.I)


def is_null(raw) -> bool:
    return raw is None or str(raw).strip().lower() in NULL_SENTINELS


def parse_money(raw) -> Decimal:
    s = _MONEY_PREFIX.sub("", str(raw).strip()).replace(",", "").strip()
    if not re.fullmatch(r"-?\d+(\.\d+)?", s):
        raise ValueError(f"not money: {raw!r}")
    try:
        return Decimal(s)
    except InvalidOperation as e:  # pragma: no cover - regex already guards
        raise ValueError(f"not money: {raw!r}") from e


def parse_int(raw) -> int:
    s = str(raw).strip()
    if not re.fullmatch(r"-?\d+", s):
        raise ValueError(f"not int: {raw!r}")
    return int(s)


def parse_packed(raw) -> list[tuple[str, int]]:
    """'SKU1:2;SKU7:1' -> [('SKU1', 2), ('SKU7', 1)]"""
    out = []
    for part in str(raw).split(";"):
        part = part.strip()
        if not part:
            continue
        key, _, qty = part.partition(":")
        if not key or not qty.strip().isdigit():
            raise ValueError(f"bad packed item {part!r}")
        out.append((key.strip(), int(qty)))
    if not out:
        raise ValueError("empty packed list")
    return out


class DateParser:
    """Parses dates using only the formats it has been given, so missing formats show up
    as rejected rows instead of silently wrong dates."""

    def __init__(self, formats: list[str]):
        self.formats = list(dict.fromkeys(formats))

    def add(self, fmts: list[str]):
        for f in fmts:
            if f not in self.formats:
                self.formats.append(f)

    def parse(self, raw) -> date:
        s = str(raw).strip()
        for f in self.formats:
            try:
                return datetime.strptime(s, f).date()
            except ValueError:
                continue
        raise ValueError(f"no known format for {raw!r}")


def _fits(fmt: str, value: str) -> bool:
    try:
        d = datetime.strptime(value.strip(), fmt)
    except ValueError:
        return False
    return 1950 <= d.year <= 2035


def induce_date_formats(values: list[str], min_coverage: float = 0.6) -> list[str]:
    """Pick the smallest set of formats that explains the values.

    Greedy set cover over CANDIDATE_DATE_FORMATS. When two formats explain exactly the
    same values (e.g. 01/02/2023 is valid day-first and month-first), we only accept the
    pair if some other value disambiguates; ambiguous-only groups are skipped rather than
    guessed."""
    vals = [v for v in values if not is_null(v)]
    if not vals:
        return []
    remaining = set(range(len(vals)))
    chosen: list[str] = []
    while remaining:
        best, best_cov = None, set()
        for fmt in CANDIDATE_DATE_FORMATS:
            if fmt in chosen:
                continue
            cov = {i for i in remaining if _fits(fmt, vals[i])}
            if len(cov) > len(best_cov):
                best, best_cov = fmt, cov
        if not best:
            break
        # ambiguity: another format explains the same set and also all of *this* format's hits
        rivals = [f for f in CANDIDATE_DATE_FORMATS
                  if f != best and f not in chosen
                  and {i for i in remaining if _fits(f, vals[i])} == best_cov]
        if rivals:
            break  # cannot tell day-first from month-first: leave for a human
        chosen.append(best)
        remaining -= best_cov
    covered = len(vals) - len(remaining)
    if covered / len(vals) < min_coverage and len(chosen) == 0:
        return []
    return chosen
