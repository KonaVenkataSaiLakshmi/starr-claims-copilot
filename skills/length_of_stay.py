"""Example skill: drop a file like this into skills/ and the assistant gains a capability on restart. No other change needed."""
from datetime import date

from app.skills import SkillResult, skill


@skill("length_of_stay", "How many days the patient was in hospital (from the read admission/discharge dates)", [r"\b(length of stay|how long (was|did)|days (in|admitted)|how many (days|nights)|stay)\b"], priority=20)
def length_of_stay(sc):
    r = sc.report(sc.claim_id)
    f = {x["key"]: x for x in r.get("fields", [])}
    a, d = f.get("admission_date", {}), f.get("discharge_date", {})
    if not a.get("value") or not d.get("value"):
        return SkillResult(f"I could not read both dates for {sc.claim_id}, so I won't guess the stay.")
    days = (date.fromisoformat(d["value"]) - date.fromisoformat(a["value"])).days
    return SkillResult(f"{sc.claim_id}: admitted {a['value']}, discharged {d['value']} = {days} day(s).",
                       [{"type": "page", "claim": sc.claim_id, "page": x["page"] + 1} for x in (a, d) if x.get("page") is not None])
