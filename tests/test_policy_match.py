"""The policy number a claim is filed under is compared with the one printed on the bill and the ID card."""
from datetime import date
from decimal import Decimal as D
from types import SimpleNamespace as NS

import pytest

from app import fraud
from app.rules import Adjudication, decide, load_config
from test_model_controls import ROOT, Stand, clause, run  # noqa: F401  (run is a fixture)

FILED, OTHER, NEAR = "STH2400222", "STH2401924", "STH2400223"


def papers(*printed):
    pages = [NS(index=i, doc_type=t, fields={"policy_number": NS(value=v, ev=NS(bbox=[0, 0, 1, 1]))} if v else {}) for i, (t, v) in enumerate(printed)]
    return NS(pages=pages, ocr_pages=[None] * len(pages))


@pytest.mark.parametrize("filed,printed,again,want", [
    (FILED, [("bill", FILED), ("id", FILED)], [], None),
    ("sth 2400222", [("bill", FILED)], [], None),                              # spaces and small letters are not a difference
    (FILED, [("id", OTHER), ("bill", OTHER)], [], (OTHER, 1)),
    (FILED, [("bill", FILED), ("id", OTHER)], [], (OTHER, 2)),                 # one paper belongs to another policy
    (FILED, [("bill", NEAR)], [], (NEAR, 1)),                                  # a typing slip of one digit is a difference
    (FILED, [("bill", NEAR)], ["Policy No: STH2400222"], None),                # the second reading agrees with the claim
    (FILED, [("bill", NEAR), ("id", FILED)], [], None),                        # one odd digit, and another page agrees: a misreading
    (FILED, [("bill", "STH24O0Z22"), ("id", None)], [], None),                 # not printed clearly: says nothing
    (FILED, [("discharge", OTHER)], [], None),
    ("OLD-77", [("bill", OTHER)], [], (OTHER, 1))])
def test_a_difference_is_found_and_a_misreading_is_not(monkeypatch, filed, printed, again, want):
    monkeypatch.setattr(fraud, "reread_bbox", lambda *a, **k: again)
    got = fraud.other_policy(papers(*printed), filed)
    assert (got and (got["number"], got["page"])) == want


def test_the_wrong_policy_can_neither_approve_nor_reject():
    cfg = load_config(ROOT / "rules", "v2026.1")
    for reject in (None, "Within the waiting period"):
        adj = Adjudication("smart", "inpatient", D(100), D(0) if reject else D(100), [], [], [], reject, "3.1" if reject else None, ["policy_match"])
        assert decide(adj, [], cfg, D(100))[0] == "query"


def test_a_real_claim_filed_under_the_wrong_policy_goes_to_a_person(run):  # noqa: F811
    agree = [clause("5.1", True, "documentation charges")]
    right = run("right", Stand(agree), start=date(2020, 1, 1))
    wrong = run("wrong", Stand(agree), start=date(2020, 1, 1), policy=OTHER)
    assert (right["decision"], right["final"]) == ("approve", "approve")
    assert (wrong["decision"], wrong["final"], wrong["lane"]) == ("query", None, "investigate")
    assert wrong["fraud_flags"] == [] and wrong["missing_facts"] == ["policy_match"]          # the test hook knows four signals only
    assert OTHER in wrong["reason"] and FILED in wrong["reason"] and "(id)" in wrong["reason"]
