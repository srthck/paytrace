"""Typed contracts for every grain the pipeline handles.

The models are the enforcement point for the data contract, not documentation
of it. ``extra="forbid"`` on :class:`UpiEvent` makes the contract closed-world:
an unmodelled field is a contract breach, not something to ignore. In payments
that is the safe default, because an unmodelled field can carry a mandate
reference or a fee that silently disappears if the reader shrugs it off.

Amounts are :class:`~decimal.Decimal` throughout and are never converted to
float. ``0.1 + 0.2 != 0.3`` in binary floating point, and a reconciliation that
disagrees with the ledger by a thousandth of a currency unit is a failed
reconciliation. The database columns are ``NUMERIC`` for the same reason.
"""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

Disposition = Literal["accepted", "quarantined", "duplicate-delivery", "conflicting-delivery"]
CanonicalStatus = Literal["SUCCESS", "FAILED", "PENDING", "REVERSED", "RECEIVED"]


class UpiEvent(BaseModel):
    """The agreed UPI source contract. Closed-world by design."""

    model_config = ConfigDict(extra="forbid")

    txn_id: str = Field(min_length=1)
    timestamp: datetime
    payer_vpa: str = Field(min_length=3)
    payee_vpa: str = Field(min_length=3)
    amount: Decimal = Field(gt=0)
    currency: str = Field(pattern=r"^[A-Z]{3}$")
    status: Literal["SUCCESS", "FAILED", "PENDING", "REVERSED"]
    payer_name: str | None = None
    payee_name: str | None = None
    rail: Literal["UPI"] = "UPI"


class CanonicalPayment(BaseModel):
    """One business payment observation, rail-independent."""

    source_message_id: str
    business_payment_id: str
    event_id: str
    rail: str
    amount: Decimal
    currency: str
    status: CanonicalStatus
    debtor_token: str
    creditor_token: str
    #: The source-form party identifier (VPA or legal name). Retained because
    #: screening needs the original spelling; the token is for joining.
    debtor_handle: str | None = None
    creditor_handle: str | None = None
    debtor_name: str | None = None
    creditor_name: str | None = None
    occurred_at: datetime
    payload_hash: str


class SanctionsEntry(BaseModel):
    entry_id: str = Field(min_length=1)
    name: str = Field(min_length=1)
    aliases: list[str] = Field(default_factory=list)
    country: str | None = None
    #: Programme or listing reference, carried through for reviewer context.
    programme: str | None = None


class ScreeningCandidate(BaseModel):
    business_payment_id: str
    party_role: Literal["debtor", "creditor"]
    party_token: str
    matched_entry_id: str
    matched_name: str
    score: float = Field(ge=0, le=1)
    method: Literal["exact", "alias", "fuzzy", "confusable"]
    disposition: Literal["review", "cleared"]
    #: The party name as screened, after comparison-key normalisation.
    screened_name: str | None = None


class PipelineRecord(BaseModel):
    """One received message with its disposition and full quality provenance."""

    source_message_id: str
    rail: str
    disposition: Disposition
    payload_hash: str
    payload: bytes = b""
    reason: str | None = None
    payment: CanonicalPayment | None = None
    source_name: str | None = None
    detected_defects: list[str] = Field(default_factory=list)
    repairs: list[dict[str, str]] = Field(default_factory=list)
    flags: list[str] = Field(default_factory=list)


class PipelineReport(BaseModel):
    received: int
    accepted: int
    quarantined: int
    duplicates: int
    conflicts: int
    payments_by_rail: dict[str, int]
    amounts_by_currency: dict[str, str]
    quarantine_reasons: dict[str, int]
    screening_candidates: int
    screening_reviews: int
    repairs_applied: int
    records_repaired: int
    defects_detected: dict[str, int]
