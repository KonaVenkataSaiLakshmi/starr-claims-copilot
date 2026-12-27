"""Do the books balance? Reading every character right is not enough: the numbers must also agree with each other.

Every claim is checked before its amount is used:
  1. the lines of each bill add up to its printed total   (a difference is the `total_mismatch` signal, see fraud.py)
  2. the printed total was read at all                    (if not, nobody has checked the lines)
  3. the room rent line equals the daily rate x the days  (the rate decides the room limit, so a misread rate moves other lines too)
  4. two copies of one bill show the same total
  5. the calculation's own lines add up to what is billed and to what is payable
Extraction has already read the page again wherever two numbers differ (extract.py), so what is left here is not a reading slip.
A check that fails is a missing fact: the claim becomes a query for a person, it is never paid on numbers that do not agree."""
from __future__ import annotations

from decimal import Decimal


def _row(check: str, left, right, page: int | None, fact: str) -> dict:
    ok = left is not None and right is not None and abs(left - right) < 1
    return {"check": check, "left": left, "right": right, "ok": ok, "page": page, "fact": None if ok else fact}


def bills(ca, room_limit: bool = True) -> list[dict]:
    """`room_limit`: False when no room limit applies (day care), so a bill without a daily rate is not a question."""
    rows, rates, many = [], set(), len(ca.bills) > 1
    for n, b in enumerate(ca.bills, 1):
        name = f"Bill {n}: " if many else ""
        page = b.index + 1
        rows.append(_row(f"{name}lines add up to the printed total", sum((i.amount for i in b.items), Decimal(0)), b.printed_total, page,
                         "bill_total" if b.printed_total is None else "total_mismatch"))
        rent = sum((i.amount for i in b.items if i.category == "room_rent"), Decimal(0))
        rate, days = (b.fields[k].value if k in b.fields else None for k in ("room_rate", "room_days"))
        if rent and (room_limit or (rate and days)):
            rows.append(_row(f"{name}room rent is the daily rate x days", rent, rate * days if rate and days else None, page, "room_charge"))
            rates.add((rate, b.fields["room_type"].value if "room_type" in b.fields else None))
    if room_limit and len(rates) > 1:                                             # one limit cannot be applied to two rooms
        rows.append({"check": "one room rate for the stay", "left": None, "right": None, "ok": False, "page": None, "fact": "room_charge"})
    for kept, other in ca.bill_conflicts:
        rows.append(_row("two copies of the bill show the same total", kept.printed_total, other.printed_total, other.index + 1, "bill_copies"))
    return rows


def ledger(adj, billed: Decimal) -> list[dict]:
    """The calculation checked against itself, after every deduction."""
    if not adj.lines or "plan" in adj.missing_facts:               # nothing was calculated
        return []
    rows = [_row("calculation lines add up to the amount billed", sum(ln.billed for ln in adj.lines), billed, None, "calculation"),
            _row("payable lines add up to the amount payable", sum(ln.payable for ln in adj.lines), adj.payable, None, "calculation")]
    if any(ln.payable < 0 or ln.payable - ln.billed >= 1 for ln in adj.lines):
        rows.append({"check": "no line pays more than it was billed", "left": None, "right": None, "ok": False, "page": None, "fact": "calculation"})
    return rows


def open_facts(rows: list[dict]) -> list[str]:
    """Facts to ask a person about. `total_mismatch` is left out: it is already one of the four signals."""
    return sorted({r["fact"] for r in rows if r["fact"] and r["fact"] != "total_mismatch"})
