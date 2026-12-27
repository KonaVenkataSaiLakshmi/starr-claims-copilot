"""What the system does not know about a claim, as a question a person can answer. Used by the agent view, the claim screen and chats."""
from __future__ import annotations

FACTS = {
    "bill_amounts": "I could not read any amount on a bill. Can you upload a clearer photo or PDF of the hospital bill?",
    "first_policy_start": "I could not confirm when the policy started. Can you check it in the policy core? The waiting period depends on it.",
    "bill_total": "I could not read the printed total on a bill, so its lines are not checked against anything. Can you check the total or upload a clearer bill?",
    "room_charge": "The room rent on the bill does not equal the daily rate times the days. Which is right? The room limit depends on it.",
    "bill_copies": "Two copies of the same bill show different totals. Which one is right?",
    "calculation": "The lines of the calculation do not add up to its totals. Please check the amounts by hand and report it.",
    "plan": "I do not know which plan this member has. Can you check the policy number or upload the ID card?",
    "sum_insured": "I do not know the sum insured. Can you check the policy core or the ID card?",
    "age": "I do not know the patient's age, and the co-pay depends on it. Can you provide the date of birth?",
    "admission_date": "I could not read the admission date, so the waiting period is unchecked. Can you upload a clearer discharge summary?",
    "network_hospital": "I do not know whether this is a network hospital, and the co-pay depends on it. Can you check?",
    "policy_match": "The documents show a different policy number from the one this claim was filed under. Which is right? If the filed one is wrong, file the claim again.",
    "diagnosis": "I could not read the diagnosis, so waiting periods and sub-limits are unchecked. Can you upload a clearer discharge summary?",
}
FLAGS = {
    "duplicate_bill": "This bill looks like one already submitted. Is it a resubmission or a second claim?",
    "impossible_dates": "The dates on the documents cannot all be right. Can you confirm the stay with the hospital?",
    "total_mismatch": "The printed total does not match its lines. Can you get a corrected bill from the hospital?",
    "name_age_mismatch": "The name or age differs between documents. Can you confirm they belong to the same patient?",
}


def questions(missing: list[str], flags: list[str]) -> list[str]:
    return [FACTS.get(m, f"I do not know: {m.replace('_', ' ')}. Can you provide it?") for m in missing] + \
           [FLAGS.get(f, f"Please check this signal: {f.replace('_', ' ')}.") for f in flags]
