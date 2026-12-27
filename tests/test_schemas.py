from datetime import date
from decimal import Decimal

import pytest
from pydantic import ValidationError

from app.schemas import Declared, DeclaredItem, EvalStatus


def test_declared_rejects_bad_policy_and_reversed_dates():
    with pytest.raises(ValidationError):
        Declared(policy_number="12345")
    with pytest.raises(ValidationError):
        Declared(admission_date=date(2026, 11, 20), discharge_date=date(2026, 11, 10))
    assert Declared(policy_number="STH2400074").policy_number == "STH2400074"


def test_declared_amounts_are_bounded_decimals():
    with pytest.raises(ValidationError):
        DeclaredItem(description="Room", amount=Decimal("-1"))
    d = Declared(items=[DeclaredItem(description="Room", amount=Decimal("100.5")), DeclaredItem(description="Pharmacy", amount=Decimal("20"))])
    assert d.items_total() == Decimal("120.5")


def test_eval_contract_is_enforced():
    ok = {"status": "ready", "result": {"decision": "partial", "payable_amount": 1200, "fields": {"patient_name": "A", "admission_date": "2026-11-17",
          "discharge_date": "2026-11-23", "diagnosis": "Dengue fever", "total_billed": 1500.0}, "fraud_flags": ["duplicate_bill"], "claim_type": "inpatient"}}
    assert EvalStatus.model_validate(ok).result.decision.value == "partial"
    for bad in ({"status": "ready"},                                                    # ready without a result
                {"status": "ready", "result": {**ok["result"], "decision": "maybe"}},    # unknown decision
                {"status": "ready", "result": {**ok["result"], "fraud_flags": ["vibes"]}},
                {"status": "ready", "result": {**ok["result"], "claim_type": "outpatient"}},
                {"status": "done"}):
        with pytest.raises(ValidationError):
            EvalStatus.model_validate(bad)
    EvalStatus.model_validate({"status": "queued"})
