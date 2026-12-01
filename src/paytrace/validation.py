"""Stage 4a: validation and canonicalisation.

Validation runs *after* cleaning, and that order is the whole point. The cleaner
has already repaired everything repairable and recorded what it did, so anything
validation rejects is genuinely unrecoverable rather than merely untidy. A
pipeline that validates first reports a quarantine rate that is really a
formatting-variance rate.

Both adapters converge on one :class:`~paytrace.models.CanonicalPayment`, with
deterministic identifiers derived only from stable source material, so replaying
a message always reproduces the same keys.

The XML adapter parses with entity resolution, DTD loading, network access and
huge-tree expansion all disabled. Those four switches are the standing defence
against XXE and billion-laughs attacks, and they are set explicitly rather than
relying on library defaults, which have changed between lxml releases.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from pathlib import Path

from lxml import etree
from pydantic import ValidationError

from .cleaning import (
    MAX_PAYLOAD_BYTES,
    RecordAssessment,
    assess_upi_payload,
    clean_amount,
    clean_currency,
    clean_name,
    clean_timestamp,
)
from .identifiers import payload_hash, stable_id
from .models import CanonicalPayment, UpiEvent

ISO_NAMESPACE = {"p": "urn:paytrace:pacs.008:v1"}


@dataclass(frozen=True)
class ValidationResult:
    accepted: bool
    source_message_id: str
    payload_hash: str
    payment: CanonicalPayment | None = None
    reason: str | None = None
    assessment: RecordAssessment | None = None


def _token(value: str) -> str:
    """Keyed pseudonym for a party identifier.

    Deterministic so the party dimension joins across batches, and derived from
    the lower-cased identifier so case variance cannot split one party into two.
    This is a demonstration pseudonym, not production cryptography: there is no
    secret key, so it resists casual inspection but not a dictionary attack over
    a known identifier space.
    """
    return stable_id("token-v1", value.strip().lower())


def load_schema() -> etree.XMLSchema:
    path = Path(__file__).parents[2] / "schemas" / "iso20022" / "pacs.008.demo.xsd"
    return etree.XMLSchema(etree.parse(str(path)))


# ---------------------------------------------------------------------------
# UPI JSON
# ---------------------------------------------------------------------------


def validate_upi(payload: bytes, assessment: RecordAssessment | None = None) -> ValidationResult:
    """Clean, validate and canonicalise one UPI-shaped JSON message.

    ``assessment`` lets a caller that has already run the detector pass the
    result in. Ingestion always has, so re-deriving it here would double the
    parsing and repair work for every message in the batch.
    """
    digest = payload_hash(payload)
    assessment = assessment or assess_upi_payload(payload)

    if not assessment.repairable or assessment.cleaned is None:
        return ValidationResult(
            False,
            f"invalid-{digest[:16]}",
            digest,
            reason=assessment.quarantine_reason or "unknown_defect",
            assessment=assessment,
        )

    cleaned = assessment.cleaned
    try:
        event = UpiEvent.model_validate(cleaned)
    except ValidationError as exc:
        # The cleaner should have caught everything the contract rejects. If
        # this fires, the contract and the cleaner have drifted apart, so the
        # reason is surfaced verbatim rather than being swallowed.
        location = exc.errors()[0]["loc"]
        return ValidationResult(
            False,
            str(cleaned.get("txn_id") or f"invalid-{digest[:16]}"),
            digest,
            reason=f"contract_error:{location}",
            assessment=assessment,
        )

    return ValidationResult(
        True,
        event.txn_id,
        digest,
        CanonicalPayment(
            source_message_id=event.txn_id,
            business_payment_id=stable_id("UPI", event.txn_id),
            event_id=stable_id("UPI", event.txn_id, event.status, event.timestamp.isoformat()),
            rail=event.rail,
            amount=event.amount,
            currency=event.currency,
            status=event.status,
            debtor_token=_token(event.payer_vpa),
            creditor_token=_token(event.payee_vpa),
            debtor_handle=event.payer_vpa,
            creditor_handle=event.payee_vpa,
            debtor_name=event.payer_name or event.payer_vpa,
            creditor_name=event.payee_name or event.payee_vpa,
            occurred_at=event.timestamp,
            payload_hash=digest,
        ),
        assessment=assessment,
    )


# ---------------------------------------------------------------------------
# ISO 20022 XML
# ---------------------------------------------------------------------------


def _text(root: etree._Element, xpath: str) -> str | None:
    """Extract element text *without* stripping.

    Stripping here would silently repair whitespace padding before the cleaner
    could detect it, so the quality report would under-count a real defect
    class. Normalisation is the cleaner's job, and it records what it did.
    """
    value = root.xpath(xpath, namespaces=ISO_NAMESPACE)
    if isinstance(value, str):
        return value or None
    if value and isinstance(value[0], str):
        return value[0] or None
    return None


#: Maps an XSD violation onto the defect vocabulary.
#:
#: Without this, every schema violation collapses into "malformed payload",
#: which is useless: "the amount is not a number" and "the document is not
#: pacs.008" need completely different responses. The XSD is a detector like any
#: other, so its findings are translated into the same taxonomy.
_XSD_ELEMENT_DEFECTS: tuple[tuple[str, str, str], ...] = (
    ("IntrBkSttlmAmt", "decimal", "AMOUNT_NON_NUMERIC"),
    ("CreDtTm", "dateTime", "TIMESTAMP_UNPARSEABLE"),
)


def classify_xsd_error(detail: str) -> tuple[str, str]:
    """Translate an lxml schema error into (defect code, reason suffix)."""
    if "Missing child element" in detail or "This element is not expected" in detail:
        return "MISSING_REQUIRED_FIELD", "missing_mandatory_element"
    for element, type_name, code in _XSD_ELEMENT_DEFECTS:
        if element in detail and (type_name in detail or "not a valid value" in detail):
            return code, f"invalid_{element}"
    return "MALFORMED_PAYLOAD", "schema_violation"


def assess_iso_payload(payload: bytes, schema: etree.XMLSchema) -> RecordAssessment:
    """Detect and repair defects in one ISO 20022-shaped XML message."""
    assessment = RecordAssessment()

    if len(payload) > MAX_PAYLOAD_BYTES:
        assessment.detected.add("PAYLOAD_TOO_LARGE")
        assessment.quarantine_reason = "payload_too_large"
        return assessment

    try:
        payload.decode("utf-8")
    except UnicodeDecodeError:
        assessment.detected.add("WRONG_ENCODING")
        assessment.quarantine_reason = "wrong_encoding"
        return assessment

    parser = etree.XMLParser(
        resolve_entities=False,  # blocks XXE via entity substitution
        no_network=True,  # blocks external entity fetch
        load_dtd=False,  # blocks DTD-declared entities
        huge_tree=False,  # blocks billion-laughs expansion
        remove_comments=True,
    )
    try:
        root = etree.fromstring(payload, parser=parser)
    except (etree.XMLSyntaxError, ValueError) as exc:
        message = str(exc)
        if "Premature end" in message or "Extra content" in message or "truncated" in message.lower():
            assessment.detected.add("TRUNCATED_PAYLOAD")
            assessment.quarantine_reason = "truncated_payload"
        else:
            assessment.detected.add("MALFORMED_PAYLOAD")
            assessment.quarantine_reason = "malformed_xml"
        return assessment

    try:
        valid = schema.validate(root)
    except etree.XMLSchemaValidateError:
        # A document carrying unresolved entity references (the shape an XXE or
        # billion-laughs payload takes once entity resolution is disabled) makes
        # libxml2 raise instead of returning False. Letting that propagate would
        # let one hostile message abort the entire batch, so it is caught and
        # treated as what it is: a malformed payload.
        assessment.detected.add("MALFORMED_PAYLOAD")
        assessment.quarantine_reason = "xsd_error:validator_rejected_document"
        return assessment

    if not valid:
        last = schema.error_log.last_error
        detail = last.message if last is not None else "xsd_validation_failed"
        code, suffix = classify_xsd_error(detail)
        assessment.detected.add(code)
        assessment.quarantine_reason = f"xsd_error:{suffix}"
        return assessment

    message_id = _text(root, "string(/p:Document/p:FIToFICstmrCdtTrf/p:GrpHdr/p:MsgId)")
    transactions = root.xpath(
        "/p:Document/p:FIToFICstmrCdtTrf/p:CdtTrfTxInf", namespaces=ISO_NAMESPACE
    )
    if not message_id or len(transactions) != 1:
        assessment.detected.add("MISSING_REQUIRED_FIELD")
        assessment.quarantine_reason = "business_rule:one_transaction_required"
        return assessment

    transaction = transactions[0]
    cleaned: dict[str, object] = {"msg_id": message_id}
    cleaned["end_to_end_id"] = assessment.merge(
        "end_to_end_id",
        clean_name(_text(transaction, "string(p:PmtId/p:EndToEndId)"), "end_to_end_id"),
    )
    currency_outcome = clean_currency(
        transaction.xpath("string(p:IntrBkSttlmAmt/@Ccy)", namespaces=ISO_NAMESPACE)
    )
    cleaned["currency"] = assessment.merge("currency", currency_outcome)
    cleaned["amount"] = assessment.merge(
        "amount",
        clean_amount(_text(transaction, "string(p:IntrBkSttlmAmt)"), currency_outcome.value),
    )
    cleaned["created_at"] = assessment.merge(
        "created_at",
        clean_timestamp(
            _text(root, "string(/p:Document/p:FIToFICstmrCdtTrf/p:GrpHdr/p:CreDtTm)"), "created_at"
        ),
    )
    cleaned["debtor"] = assessment.merge("debtor", clean_name(_text(transaction, "string(p:Dbtr/p:Nm)"), "debtor"))
    cleaned["creditor"] = assessment.merge(
        "creditor", clean_name(_text(transaction, "string(p:Cdtr/p:Nm)"), "creditor")
    )

    for required in ("end_to_end_id", "debtor", "creditor"):
        if not cleaned.get(required):
            assessment.detected.add("MISSING_REQUIRED_FIELD")
            if assessment.quarantine_reason is None:
                assessment.quarantine_reason = f"business_rule:missing_{required}"

    if "UNICODE_CONFUSABLE" in assessment.detected:
        assessment.flags.append("confusable_party_name")

    if assessment.quarantine_reason is None:
        assessment.cleaned = cleaned
    return assessment


def validate_pacs008(
    payload: bytes,
    schema: etree.XMLSchema,
    assessment: RecordAssessment | None = None,
) -> ValidationResult:
    """Clean, validate and canonicalise one ISO 20022-shaped XML message.

    As with :func:`validate_upi`, a precomputed assessment is reused. For XML
    that matters more: re-deriving it would run the XSD validation twice.
    """
    digest = payload_hash(payload)
    assessment = assessment or assess_iso_payload(payload, schema)

    if not assessment.repairable or assessment.cleaned is None:
        identifier = f"invalid-{digest[:16]}"
        return ValidationResult(
            False,
            identifier,
            digest,
            reason=assessment.quarantine_reason or "unknown_defect",
            assessment=assessment,
        )

    cleaned = assessment.cleaned
    message_id = str(cleaned["msg_id"])
    end_to_end = str(cleaned["end_to_end_id"])
    amount = cleaned["amount"]
    occurred_at = cleaned["created_at"]
    assert isinstance(amount, Decimal) and isinstance(occurred_at, datetime)

    return ValidationResult(
        True,
        message_id,
        digest,
        CanonicalPayment(
            source_message_id=message_id,
            business_payment_id=stable_id("ISO20022", message_id, end_to_end),
            # RECEIVED is the only lifecycle state a pacs.008 instruction
            # evidences. It is explicitly not settlement completion, and the
            # reconciliation views never count it as one.
            event_id=stable_id("ISO20022", message_id, end_to_end, "RECEIVED"),
            rail="ISO20022",
            amount=amount,
            currency=str(cleaned["currency"]),
            status="RECEIVED",
            debtor_token=_token(str(cleaned["debtor"])),
            creditor_token=_token(str(cleaned["creditor"])),
            debtor_handle=str(cleaned["debtor"]),
            creditor_handle=str(cleaned["creditor"]),
            debtor_name=str(cleaned["debtor"]),
            creditor_name=str(cleaned["creditor"]),
            occurred_at=occurred_at,
            payload_hash=digest,
        ),
        assessment=assessment,
    )
