"""Typed contracts (Pydantic v2).

Everything that crosses a trust boundary is validated here: what a claimant types or uploads, what the
automated-test hook returns, and what the intake chatbot says back. Nothing a model or a parser produced is
shown to a claimant or an officer unless it fits these shapes.

Rules that keep the chatbot from inventing things:
  * a value the claimant TYPED is stored as `Declared` (self-reported, never used to compute money);
  * a value READ from a document is stored with its source page (see ClaimFields / Evidence);
  * every chatbot sentence is built from validated data by a template, not generated free-form.
"""
from __future__ import annotations

import re
from datetime import date
from decimal import Decimal
from enum import Enum
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

POLICY_RE = re.compile(r"^[A-Z]{3}\d{7}$")                       # e.g. STH2400074
CLAIM_ID_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")

DocType = Literal["bill", "discharge", "prescription", "id", "lab", "other"]


class Decision(str, Enum):
    approve = "approve"
    partial = "partial"
    reject = "reject"
    query = "query"


class FraudCode(str, Enum):
    duplicate_bill = "duplicate_bill"
    impossible_dates = "impossible_dates"
    total_mismatch = "total_mismatch"
    name_age_mismatch = "name_age_mismatch"


class Status(str, Enum):
    queued = "queued"
    processing = "processing"
    ready = "ready"
    failed = "failed"


# ------------------------------------------------------------------ the automated-test contract (exact)
class ClaimFields(BaseModel):
    model_config = ConfigDict(extra="ignore")
    patient_name: str | None = None
    admission_date: date | None = None
    discharge_date: date | None = None
    diagnosis: str | None = None
    total_billed: Decimal | float | int | None = None


class EvalResult(BaseModel):
    model_config = ConfigDict(extra="allow")                       # reason / citations / ledger ride along
    decision: Decision
    payable_amount: int | float
    fields: ClaimFields
    fraud_flags: list[FraudCode]


class EvalStatus(BaseModel):
    model_config = ConfigDict(extra="allow")
    status: Status
    result: EvalResult | None = None

    @model_validator(mode="after")
    def _ready_has_result(self):
        if self.status is Status.ready and self.result is None:
            raise ValueError("a ready claim must carry a result")
        return self


# ------------------------------------------------------------------ what a claimant may declare in chat
Money = Annotated[Decimal, Field(ge=0, le=Decimal("100000000"), decimal_places=2)]


class DeclaredItem(BaseModel):
    description: str = Field(min_length=2, max_length=120)
    amount: Money

    @field_validator("description")
    @classmethod
    def _clean(cls, v: str) -> str:
        return re.sub(r"\s+", " ", v).strip(" :-–,.")


class Declared(BaseModel):
    """Self-reported by the claimant. Shown to the officer next to what the documents say; never used for payment."""
    policy_number: str | None = None
    patient_name: str | None = Field(default=None, max_length=80)
    admission_date: date | None = None
    discharge_date: date | None = None
    diagnosis: str | None = Field(default=None, max_length=120)
    claimed_amount: Money | None = None
    items: list[DeclaredItem] = Field(default_factory=list, max_length=60)
    notes: list[str] = Field(default_factory=list, max_length=20)

    @field_validator("policy_number")
    @classmethod
    def _policy(cls, v):
        if v is not None and not POLICY_RE.match(v):
            raise ValueError("policy numbers look like STH2400074 (3 letters + 7 digits)")
        return v

    @model_validator(mode="after")
    def _dates(self):
        if self.admission_date and self.discharge_date and self.discharge_date < self.admission_date:
            raise ValueError("the discharge date is before the admission date")
        return self

    def items_total(self) -> Decimal:
        return sum((i.amount for i in self.items), Decimal("0"))


# ------------------------------------------------------------------ intake conversation
class Stage(str, Enum):
    collecting = "collecting"          # asking for policy number / documents
    ready = "ready"                    # enough to submit; waiting for the claimant to confirm
    submitted = "submitted"            # queued or processed
    closed = "closed"


class StoredDoc(BaseModel):
    ref: str                           # blob:<key>
    name: str = Field(max_length=200)
    kind: Literal["pdf", "image", "converted"]
    pages: int = Field(ge=1)
    bytes: int = Field(ge=0)


class Message(BaseModel):
    role: Literal["user", "bot"]
    text: str = Field(max_length=4000)
    ts: float


class IntakeState(BaseModel):
    session_id: str
    claim_id: str
    stage: Stage = Stage.collecting
    declared: Declared = Field(default_factory=Declared)
    docs: list[StoredDoc] = Field(default_factory=list, max_length=40)
    messages: list[Message] = Field(default_factory=list)
    created: float
    updated: float
    submitted_at: float | None = None
    last_reported: str | None = None   # last claim status the bot told the claimant about


class Chip(BaseModel):
    label: str
    send: str                          # text sent when the claimant taps it


class Checklist(BaseModel):
    item: str
    state: Literal["done", "needed", "optional"]
    detail: str = ""


class IntakeReply(BaseModel):
    session_id: str
    claim_id: str
    stage: Stage
    messages: list[str]
    chips: list[Chip] = Field(default_factory=list)
    checklist: list[Checklist] = Field(default_factory=list)
    declared: Declared
    docs: list[StoredDoc] = Field(default_factory=list)
    claim_status: Status | None = None
    progress: dict | None = None


class TextIn(BaseModel):
    text: str = Field(default="", max_length=4000)
