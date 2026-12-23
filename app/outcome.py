"""What the policy calculation says about a claim, independent of whether the workflow can release it.

`decision` is the workflow answer (approve/partial/reject/query: query means an officer must look first).
`outcome` is the arithmetic answer: FULL (everything billed is payable), PARTIAL (some deducted), REJECT (nothing payable) or
UNKNOWN (no amount could be read, so there is nothing to calculate).
Showing both lets an officer see what the rules would pay while also seeing why it is held (a missing fact such as the policy
start date, or a fraud signal), instead of every held claim looking the same.
"""
from __future__ import annotations


def label(billed, payable) -> str:
    b, p = float(billed or 0), float(payable or 0)
    if b <= 0.005:
        return "unknown"
    if p <= 0.005:
        return "reject"
    return "full" if p >= b - 0.005 else "partial"


def build(billed, payable, decision: str, reason: str, flags: list[str], missing: list[str]) -> dict:
    held = decision == "query"
    why: list[str] = []
    if held:
        if missing:
            why.append("unverified: " + ", ".join(sorted(set(missing))))
        why += [f.replace("_", " ") for f in flags]
        if not why:
            why.append(reason)
    return {"label": label(billed, payable), "billed": float(billed or 0), "payable": float(payable or 0),
            "deducted": round(float(billed or 0) - float(payable or 0), 2), "held": held, "hold_reasons": why}
