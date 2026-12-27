"""Deterministic adjudication. Every rupee in a payable amount comes from this module.

Order of operations (each step leaves a trace entry an officer can audit):
  1. non-payable items (clause 5.1)            -> line payable 0
  2. room rent capped at the plan limit (4.1)  -> room line limited to limit x days
  3. proportionate deduction (4.2)             -> nursing/doctor/surgeon/anaesthetist/OT x (limit / rate)
  4. claim-type sub-limits (4.3 cataract ...)  -> cap on the claim total after deductions
  5. co-payment (6.1 + rules file)             -> percentages added, limited to max_copay_pct, then taken off what is left
  6. sum-insured ceiling (1.3)
A day care claim skips steps 2 and 3 when the rules file in force waives them (admissions from 1 January 2027).
Waiting periods (3.1/3.2) and exclusions (5.2) make the claim non-payable (reject).
All arithmetic is Decimal; only the final claim total is rounded (half-up) to whole rupees.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path

import yaml

from .policy import Policy, plan_key

Q2 = Decimal("0.01")


@dataclass
class Member:
    plan: str | None = None                 # smart | family | senior
    sum_insured: Decimal | None = None
    dob: date | None = None
    first_policy_start: date | None = None
    status: str | None = None
    name: str | None = None                 # member of record, when the core returns it (MemberName)
    age: int | None = None                  # member's age per the core (Age)
    source: str = "none"                    # soap | id_card | none
    assume_waiting_ok: bool = False         # eval/demo only: core unreachable, waiting periods not evaluated
    missing: list[str] = field(default_factory=list)


@dataclass
class LedgerLine:
    label: str
    category: str | None
    billed: Decimal
    payable: Decimal
    reasons: list[str] = field(default_factory=list)
    clauses: list[str] = field(default_factory=list)
    evidence: dict | None = None

    def asdict(self) -> dict:
        return {"label": self.label, "category": self.category, "billed": float(self.billed),
                "payable": float(self.payable.quantize(Q2)), "reason": "; ".join(self.reasons) or "Payable as per policy",
                "clauses": sorted(set(self.clauses), key=_clause_key), "evidence": self.evidence}


@dataclass
class Adjudication:
    plan: str | None
    claim_type: str
    billed: Decimal
    payable: Decimal
    lines: list[LedgerLine]
    trace: list[str]
    clauses: list[str]
    reject_reason: str | None = None
    reject_clause: str | None = None
    missing_facts: list[str] = field(default_factory=list)
    age_at_admission: int | None = None
    care: str = "inpatient"                 # inpatient | daycare
    care_reason: str = ""
    waived: list[str] = field(default_factory=list)      # policy clauses that do not apply to this claim


def rnd(x: Decimal) -> Decimal:
    return x.quantize(Decimal(1), rounding=ROUND_HALF_UP)


def scale_lines(lines: list["LedgerLine"], target: Decimal) -> None:
    """Scale payable lines so they add up to exactly `target` whole rupees (largest-remainder), keeping every
    line a whole number: an officer can add the column and get the payable total."""
    live = [ln for ln in lines if ln.payable > 0]
    cur = sum((ln.payable for ln in live), Decimal(0))
    if not live or cur == 0:
        return
    raw = [ln.payable * target / cur for ln in live]
    floors = [r.to_integral_value(rounding="ROUND_FLOOR") for r in raw]
    rest = int(target - sum(floors))
    order = sorted(range(len(live)), key=lambda i: raw[i] - floors[i], reverse=True)
    for i in range(len(live)):
        live[i].payable = floors[i] + (1 if i in order[:max(rest, 0)] else 0)


def _clause_key(c: str):
    """Sort policy clauses numerically (3.1 < 3.10) and anything else (e.g. a CR rule id) after them."""
    a, _, b = c.partition(".")
    if a.isdigit() and (not b or b.isdigit()):
        return (0, int(a), int(b or 0), "")
    return (1, 0, 0, c)


def load_config(rules_dir: Path, version: str = "latest") -> dict:
    """Rules are versioned files (rules/<date>.vN.yaml). A change request is a new file, never an edit
    in place, so every stored result can name the exact rule set that produced it."""
    files = sorted(rules_dir.glob("*.yaml"))
    if not files:
        raise FileNotFoundError(f"no rules files in {rules_dir}")
    chosen = files[-1] if version == "latest" else next(f for f in files if yaml.safe_load(f.read_text())["version"] == version)
    return _load(chosen)


MODEL_DEFAULTS = {"review_sections": ["3", "4", "5", "6"], "disagreement_leaves_fast_track": True, "no_review_leaves_fast_track": True,
                  "recover_missed_fields": True, "answer_min_match": 0.5}
_MATCH = {"keywords", "match", "weak", "unless"}
_ALLOWED = {
    "rules file": {"version", "effective_from", "summary", "proportional_categories", "non_payable_categories", "decision", "claim_types", "accident_keywords",
                   "excluded_keywords", "accident", "excluded", "extra_copay_rules", "max_copay_pct", "day_care", "model"},
    "decision": {"approve_if_payable_ratio_at_least", "approve_cuts_allowed", "auto_decide", "auto_decide_max_inr"},
    "claim type": {"id", "sublimit_clause", "eyes_default", "specific_waiting"} | _MATCH,
    "co-pay rule": {"id", "clause", "pct", "when", "text"},
    "co-pay condition": {"plan", "claim_type", "min_age", "max_age", "network"},
    "day care": {"match", "unless", "same_day", "waives", "clause", "text"},
    "model": set(MODEL_DEFAULTS), "accident": _MATCH, "excluded": _MATCH,
}


def _load(path: Path) -> dict:
    """Read and check one rules file. A misspelt setting is an error at start-up, not a rule that silently does nothing."""
    cfg = yaml.safe_load(path.read_text())

    def check(kind: str, d: dict) -> None:
        if bad := set(d) - _ALLOWED[kind]:
            raise ValueError(f"{path.name}: unknown setting in {kind}: {', '.join(sorted(bad))}")
        for k in {"match", "weak", "unless"} & set(d):
            try:
                re.compile(d[k])
            except re.error as e:
                raise ValueError(f"{path.name}: bad pattern in {kind} {d.get('id', '')}: {e}") from None

    check("rules file", cfg)
    check("decision", cfg["decision"])
    if bad := set(cfg["decision"].get("auto_decide") or []) - {"approve", "reject"}:
        raise ValueError(f"{path.name}: auto_decide can only hold approve and reject, not {', '.join(sorted(bad))}")
    for ct in cfg["claim_types"]:
        check("claim type", ct)
    ids = [ct["id"] for ct in cfg["claim_types"]]
    if "inpatient" not in ids or len(ids) != len(set(ids)):
        raise ValueError(f"{path.name}: claim types need an \"inpatient\" entry and no repeated id")
    for r in cfg.get("extra_copay_rules") or []:
        check("co-pay rule", r)
        check("co-pay condition", r.get("when") or {})
        if (t := (r.get("when") or {}).get("claim_type")) and t not in ids:
            raise ValueError(f"{path.name}: co-pay rule {r['id']} names an unknown claim type: {t}")
    check("day care", care := cfg.get("day_care") or {})
    if care.get("waives") and not (care.get("clause") and care.get("text")):
        raise ValueError(f"{path.name}: day_care waives clauses, so it needs a clause id and a text to cite")
    if not 0 < Decimal(str(cfg.get("max_copay_pct", 100))) <= 100:
        raise ValueError(f"{path.name}: max_copay_pct must be between 0 and 100")
    for k in ("accident", "excluded", "model"):
        check(k, cfg.get(k) or {})
    cfg["model"] = {**MODEL_DEFAULTS, **(cfg.get("model") or {})}
    cfg["_file"] = path.name
    return cfg


def text_matches(rule: dict | None, text: str) -> bool:
    """`match` or any `keywords` is enough; `weak` counts only when `unless` is absent. Ignores case."""
    if not rule:
        return False
    found = lambda k: bool(rule.get(k)) and re.search(rule[k], text, re.I) is not None
    return any(k in text.lower() for k in rule.get("keywords") or []) or found("match") or (found("weak") and not found("unless"))


def load_all_configs(rules_dir: Path) -> list[dict]:
    out = []
    for f in sorted(rules_dir.glob("*.yaml")):
        out.append(_load(f))
    return sorted(out, key=lambda c: (str(c.get("effective_from", "")), c["version"]))


def pick_config(configs: list[dict], default: dict, admission: str | None, mode: str) -> dict:
    """`admission_date`: the version in force on the admission date, so an old claim keeps its old rules whenever it is run. A claim
    whose date is not known (it becomes a query) gets the version in force today. `latest`: every claim gets `default`."""
    if mode != "admission_date":
        return default
    d = parse_iso(admission) or date.today()
    live = [c for c in configs if (parse_iso(str(c.get("effective_from", "2000-01-01"))) or date.min) <= d]
    return live[-1] if live else configs[0]


def parse_iso(d: str | None) -> date | None:
    if not d:
        return None
    try:
        y, m, dd = (int(x) for x in d.split("-"))
        return date(y, m, dd)
    except Exception:
        return None


def age_on(dob: date, on: date) -> int:
    return on.year - dob.year - ((on.month, on.day) < (dob.month, dob.day))


def add_months(d: date, months: int) -> date:
    y, m = divmod(d.month - 1 + months, 12)
    y += d.year
    m += 1
    import calendar

    return date(y, m, min(d.day, calendar.monthrange(y, m)[1]))


def detect_claim_type(cfg: dict, diagnosis: str | None, procedure: str | None) -> dict:
    hay = f"{diagnosis or ''} {procedure or ''}".lower()
    for ct in cfg["claim_types"]:
        if text_matches(ct, hay):
            return ct
    return next(ct for ct in cfg["claim_types"] if ct["id"] == "inpatient")


def detect_care(cfg: dict, text: str, admission: str | None, discharge: str | None) -> tuple[str, str]:
    """-> ("daycare" | "inpatient", why). `text` is the discharge summary with the diagnosis and procedure."""
    rule = cfg.get("day_care") or {}
    if rule.get("match"):
        said = re.sub(rule["unless"], " ", text, flags=re.I) if rule.get("unless") else text
        if m := re.search(rule["match"], said, re.I):
            return "daycare", f'the discharge summary says "{" ".join(m.group(0).split())}"'
    adm, dis = parse_iso(admission), parse_iso(discharge)
    if rule.get("same_day") and adm and adm == dis:
        return "daycare", "admitted and discharged on the same day"
    return "inpatient", ""


def adjudicate(
    *,
    items: list[dict],               # [{label, category, amount(Decimal), evidence}]
    room: dict,                      # {type, rate, days}
    admission: str | None,
    discharge: str | None,
    diagnosis: str | None,
    procedure: str | None,
    printed_age: int | None,
    member: Member,
    policies: dict[str, Policy],
    cfg: dict,
    eyes: int = 1,
    network: bool | None = None,     # network hospital (clause 1.2); None = not told
    care: tuple[str, str] = ("inpatient", ""),      # from detect_care
) -> Adjudication:
    billed = sum((i["amount"] for i in items), Decimal(0))
    ct = detect_claim_type(cfg, diagnosis, procedure)
    lines = [LedgerLine(i["label"], i.get("category"), i["amount"], i["amount"], [], [], i.get("evidence")) for i in items]
    trace: list[str] = []
    cited: set[str] = set()
    missing = list(member.missing)
    dc = cfg.get("day_care") or {}
    waived = list(dc.get("waives") or []) if care[0] == "daycare" else []
    about = {"care": care[0], "care_reason": care[1], "waived": waived}
    if not items or billed <= 0:                       # an unread bill is unknown, not worth zero
        missing.append("bill_amounts")

    pk = plan_key(member.plan)
    pol = policies.get(pk) if pk else None
    if pol is None:
        return Adjudication(member.plan, ct["id"], billed, Decimal(0), lines,
                            ["Plan unknown: cannot apply policy wording"], [], None, None,
                            missing + ["plan"], None, **about)
    si = member.sum_insured
    adm, dis = parse_iso(admission), parse_iso(discharge)
    age = None
    if member.dob and adm:
        age = age_on(member.dob, adm)
    elif printed_age is not None:
        age = printed_age

    if not (member.first_policy_start is None and member.assume_waiting_ok) and adm is None:
        missing.append("admission_date")               # without it no waiting period can be checked
    if not diagnosis:
        missing.append("diagnosis")                    # decides exclusions, waiting periods and sub-limits

    # ---- non-payable exclusions (5.2) and waiting periods (3.1, 3.2): claim not payable
    hay = f"{diagnosis or ''} {procedure or ''}".lower()
    reject_reason = reject_clause = None
    if text_matches(cfg.get("excluded") or {"keywords": cfg.get("excluded_keywords")}, hay):
        reject_reason, reject_clause = "Excluded treatment (cosmetic / self-inflicted)", "5.2"
    start = member.first_policy_start
    accident = text_matches(cfg.get("accident") or {"keywords": cfg.get("accident_keywords")}, hay)
    if start is None and member.assume_waiting_ok:
        trace.append("3.1/3.2: waiting periods NOT evaluated (first policy start unavailable; assumed eligible)")
    if reject_reason is None and ct.get("specific_waiting") and not (start is None and member.assume_waiting_ok):
        if start is None:
            missing.append("first_policy_start")
        elif adm and adm < add_months(start, pol.specific_wait_months):
            reject_reason = (f"{ct['id'].replace('_', ' ').title()} is payable only after {pol.specific_wait_months} months "
                             f"of continuous cover (policy started {start.isoformat()})")
            reject_clause = "3.2"
    if reject_reason is None and not accident and not (start is None and member.assume_waiting_ok):
        if start is None:
            if "first_policy_start" not in missing:
                missing.append("first_policy_start")
        elif adm and adm < start + timedelta(days=pol.initial_wait_days):
            reject_reason = f"Illness within {pol.initial_wait_days} days of policy start ({start.isoformat()})"
            reject_clause = "3.1"
    if reject_reason:
        cited.add(reject_clause)
        for ln in lines:
            ln.payable, ln.reasons, ln.clauses = Decimal(0), [reject_reason + f" (clause {reject_clause})"], [reject_clause]
        trace.append(f"Not payable: {reject_reason} [clause {reject_clause}]")
        return Adjudication(pk, ct["id"], billed, Decimal(0), lines, trace, sorted(cited, key=_clause_key),
                            reject_reason, reject_clause, missing, age, **about)

    # ---- 1. non-payable items (5.1)
    nonpay = set(cfg["non_payable_categories"])
    for ln in lines:
        if ln.category in nonpay:
            ln.payable = Decimal(0)
            ln.reasons.append("Non-payable item (clause 5.1)")
            ln.clauses.append("5.1")
            cited.add("5.1")
    n_np = sum(1 for ln in lines if ln.category in nonpay)
    if n_np:
        trace.append(f"5.1: {n_np} non-payable line(s) removed, INR {sum((l.billed for l in lines if l.category in nonpay), Decimal(0))}")

    # ---- 2/3. room rent limit and proportionate deduction (4.1, 4.2)
    ratio = Decimal(1)
    rate, days, rtype = room.get("rate"), room.get("days"), room.get("type", "normal")
    if waived:
        cited.add(dc["clause"])
        trace.append(f"{dc['clause']}: day care claim ({care[1]}): the room rent limit and proportionate deduction do not apply")
        if si is None:
            missing.append("sum_insured")
    elif rate and days and si is not None:
        n_lim, i_lim = pol.room.limits(si)
        limit = i_lim if rtype == "icu" else n_lim
        trace.append(f"4.1: {rtype} room limit INR {limit.quantize(Q2)}/day vs charged INR {rate}/day")
        cited.add("4.1")
        if rate > limit:
            ratio = limit / rate
            for ln in lines:
                if ln.category == "room_rent":
                    ln.payable = min(ln.payable, limit * days)
                    ln.reasons.append(f"Room rent capped at INR {limit.quantize(Q2)}/day x {days} (clause 4.1)")
                    ln.clauses.append("4.1")
                elif ln.category in cfg["proportional_categories"] and ln.category not in nonpay:
                    ln.payable = ln.payable * ratio
                    ln.reasons.append(f"Paid in proportion {limit.quantize(Q2)}/{rate} = {ratio.quantize(Decimal('0.0001'))} (clause 4.2)")
                    ln.clauses.append("4.2")
            cited.update({"4.2"})
            trace.append(f"4.2: proportionate deduction ratio {ratio:.6f}")
    elif rate and days and si is None:
        missing.append("sum_insured")

    for ln in lines:                                  # whole rupees per line, then the total is their sum
        ln.payable = rnd(ln.payable)
    total = sum((ln.payable for ln in lines), Decimal(0))

    # ---- 4. claim-type sub-limit (4.3 cataract)
    sub_clause = ct.get("sublimit_clause")
    if sub_clause == "4.3":
        cap = pol.cataract_sublimit * max(1, eyes)
        cited.add("4.3")
        if total > cap:
            scale_lines(lines, cap)
            for ln in lines:
                if ln.payable > 0:
                    ln.reasons.append(f"Cataract sub-limit INR {cap} applied pro rata (clause 4.3)")
                    ln.clauses.append("4.3")
            trace.append(f"4.3: cataract sub-limit INR {cap} (per eye INR {pol.cataract_sublimit} x {eyes}); {total.quantize(Q2)} -> {cap}")
            total = cap
        else:
            trace.append(f"4.3: within cataract sub-limit INR {cap}")

    if network is False:
        trace.append("1.2: the hospital is not a network hospital")
    # ---- 5. co-pay (6.1 + any config rules)
    applied: list[tuple[str, Decimal]] = []
    if pol.copay_pct and (pol.copay_min_age is None or (age is not None and age >= pol.copay_min_age)):
        applied.append(("6.1", pol.copay_pct))
    elif pol.copay_pct and pol.copay_min_age is not None and age is None:
        missing.append("age")
    for rule in cfg.get("extra_copay_rules") or []:
        w = rule.get("when", {})
        if w.get("plan") and w["plan"] != pk:
            continue
        if w.get("claim_type") and w["claim_type"] != ct["id"]:
            continue
        if w.get("min_age") is not None and (age is None or age < w["min_age"]):
            continue
        if w.get("max_age") is not None and (age is None or age > w["max_age"]):
            continue
        if w.get("network") is not None and network is None:       # the rule depends on a fact nobody gave: a person must find out
            missing.append("network_hospital")
            continue
        if w.get("network") is not None and network is not w["network"]:
            continue
        applied.append((rule.get("clause", rule["id"]), Decimal(str(rule["pct"]))))
    if applied:                                        # the percentages are added, limited, and taken off once
        fmt = lambda p: format(p.normalize(), "f") + "%"
        asked, limit = sum((p for _, p in applied), Decimal(0)), Decimal(str(cfg.get("max_copay_pct", 100)))
        pct, ids = min(asked, limit), " + ".join(c for c, _ in applied)
        how = f"{fmt(pct)}" if len(applied) == 1 and pct == asked else (
            f"{fmt(pct)} ({' + '.join(fmt(p) for _, p in applied)}" + (f" = {fmt(asked)}, limited to {fmt(limit)})" if pct < asked else ")"))
        new_total = rnd(total * (Decimal(100) - pct) / Decimal(100))
        scale_lines(lines, new_total)
        for ln in lines:
            if ln.payable > 0:
                ln.reasons.append(f"Co-pay {how} (clause {ids})")
                ln.clauses += [c for c, _ in applied]
        total = new_total
        cited.update(c for c, _ in applied)
        trace.append(f"{ids}: co-pay {how} applied after all other deductions")

    # ---- 6. sum insured ceiling
    if si is not None and total > si:
        scale_lines(lines, si)
        total = si
        cited.add("1.3")
        trace.append(f"1.3: capped at sum insured INR {si}")

    payable = rnd(total)
    return Adjudication(pk, ct["id"], billed, payable, lines, trace, sorted(cited, key=_clause_key),
                        None, None, missing, age, **about)


def decide(adj: Adjudication, fraud_flags: list[str], cfg: dict, billed_total: Decimal) -> tuple[str, str]:
    """Final decision + human-readable reason. Policy: anything suspicious or unverifiable goes to an
    officer ('query'); an LLM is never asked to pick the decision."""
    thr = Decimal(str(cfg["decision"]["approve_if_payable_ratio_at_least"]))
    reasons: list[str] = []
    if fraud_flags:
        reasons.append("Document checks failed: " + ", ".join(sorted(fraud_flags)) + " (clause 7.4)")
        return "query", "; ".join(reasons)
    if adj.missing_facts and (not adj.reject_reason or "policy_match" in adj.missing_facts):      # the wrong policy cannot reject a claim either
        return "query", "Cannot verify required facts: " + ", ".join(sorted(set(adj.missing_facts)))
    if adj.reject_reason:
        return "reject", f"{adj.reject_reason} (clause {adj.reject_clause})"
    if adj.payable <= 0:
        return "reject", "Nothing payable after policy deductions"
    allowed = cfg["decision"].get("approve_cuts_allowed")
    other = sorted({c for ln in adj.lines if ln.payable < ln.billed for c in ln.clauses} - set(allowed), key=_clause_key) if allowed is not None else []
    if billed_total > 0 and adj.payable / billed_total >= thr and not other:
        return "approve", "Payable as per policy" + ("; day care claim, no room rent limit" if adj.waived else "")
    return "partial", "; ".join(
        t.split(": ", 1)[1] if ": " in t else t for t in adj.trace if t[:3] in {"4.2", "4.3", "6.1"} or t.startswith(("5.1", "CR-"))
    ) or "Payable as per policy"


AUTO_OFFICER = "Officer agent"


def review_reasons(decision: str, reject_clause: str | None, review: dict) -> list[str]:
    """The part of `why_a_person` that depends on the clause review, so it can be judged again when the review is finished later."""
    if review["status"] == "pending":
        return ["the clause review is waiting for the AI model"]
    if review["status"] != "done":
        return ["the clause review did not run"]
    if review["notes"]:
        return ["the clause review and the rules engine disagree"]
    if decision == "reject" and not any(c["clause"] == reject_clause and c["applies"] for c in review["clauses"]):
        return ["the clause review did not confirm the reason for rejection"]
    return []


def why_a_person(decision: str, adj: Adjudication, cfg: dict, *, billed: Decimal, review: dict, assisted: list, member_source: str,
                 latin: bool, flags: list, orders: list | None = None, nights: int | None = None) -> list[str]:
    """Reasons a person must decide this claim. Empty = the officer agent may confirm the recommendation itself.
    Two readers must agree: the rules engine and the model's clause review. The model alone can never cause a decision."""
    allowed, cap = cfg["decision"].get("auto_decide") or [], cfg["decision"].get("auto_decide_max_inr")
    why = []
    if decision not in allowed:
        why.append({"partial": "a partial payment is confirmed by a person", "query": "something must be checked first"}.get(decision, "automatic decisions are switched off"))
    if flags:
        why.append("a fraud or quality signal is open")
    if orders:
        why.append(f"page {orders[0]['page']} has text that {orders[0]['meaning']}: “{orders[0]['quote'][:90]}”")
    if adj.missing_facts:
        why.append("a needed fact is missing")
    if adj.waived and nights is not None and nights > 1:
        why.append(f"the papers say day care, but the stay is {nights} nights")
    if member_source != "soap":
        why.append("the policy was not confirmed by the core system")
    if assisted:
        why.append("the AI model had to find a value on the page")
    if not latin:
        why.append("a page is not in English script")
    why += review_reasons(decision, adj.reject_clause, review)
    if cap is not None and billed > Decimal(str(cap)):
        why.append(f"the bill is above the automatic limit of INR {cap}")
    return why
