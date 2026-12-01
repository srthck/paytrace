"""Validation and canonicalisation, including the XML security posture."""

from __future__ import annotations

import json
from decimal import Decimal
from pathlib import Path

import pytest

from paytrace.validation import classify_xsd_error, load_schema, validate_pacs008, validate_upi

ROOT = Path(__file__).parents[1]
SAMPLES = ROOT / "data" / "samples"


@pytest.fixture(scope="module")
def schema():
    return load_schema()


def test_valid_upi_is_normalized():
    result = validate_upi((SAMPLES / "upi-success.json").read_bytes())
    assert result.accepted
    assert result.payment is not None
    assert result.payment.rail == "UPI"
    assert result.payment.currency == "INR"
    assert result.payment.debtor_token != "alice@example"


def test_invalid_upi_is_quarantined_with_a_field_scoped_reason():
    result = validate_upi((SAMPLES / "upi-invalid.json").read_bytes())
    assert not result.accepted
    # The reason names the field and the defect, not a generic schema error.
    assert result.reason == "timestamp:unparseable_timestamp"
    assert result.assessment is not None
    assert "TIMESTAMP_UNPARSEABLE" in result.assessment.detected


def test_demo_xml_is_namespace_aware_and_validated(schema):
    result = validate_pacs008((SAMPLES / "pacs-008-demo.xml").read_bytes(), schema)
    assert result.accepted
    assert result.payment.business_payment_id
    assert result.payment.amount == Decimal("250.00")
    assert result.payment.status == "RECEIVED", "a pacs.008 instruction is not a settlement"


def test_replaying_same_upi_has_same_identifiers():
    payload = json.dumps(
        {
            "txn_id": "UPI-REPLAY",
            "timestamp": "2026-10-27T06:00:00Z",
            "payer_vpa": "a@example",
            "payee_vpa": "b@example",
            "amount": "1.00",
            "currency": "INR",
            "status": "SUCCESS",
        }
    ).encode()
    first = validate_upi(payload).payment
    second = validate_upi(payload).payment
    assert first.business_payment_id == second.business_payment_id
    assert first.event_id == second.event_id


def test_identifiers_do_not_depend_on_field_order():
    """Two serialisations of the same event are the same payment."""
    base = {
        "txn_id": "UPI-ORDER",
        "timestamp": "2026-10-27T06:00:00Z",
        "payer_vpa": "a@example",
        "payee_vpa": "b@example",
        "amount": "1.00",
        "currency": "INR",
        "status": "SUCCESS",
    }
    reordered = dict(reversed(list(base.items())))
    first = validate_upi(json.dumps(base).encode()).payment
    second = validate_upi(json.dumps(reordered).encode()).payment
    assert first.business_payment_id == second.business_payment_id
    assert first.event_id == second.event_id


def test_oversized_payload_is_quarantined():
    result = validate_upi(b"x" * (5 * 1024 * 1024 + 1))
    assert not result.accepted
    assert result.reason == "payload_too_large"


def test_cleaning_runs_before_validation():
    """A messy but recoverable record must be accepted, not quarantined.

    Validating first would report this as a schema failure and inflate the
    quarantine rate with what is really formatting variance.
    """
    payload = json.dumps(
        {
            "txn_id": "UPI-MESSY",
            "timestamp": "27/10/2026 11:30:00",
            "payer_vpa": "  Alice@EXAMPLE ",
            "payee_vpa": "merchant@example",
            "amount": "₹1,250.50",
            "currency": " inr ",
            "status": "Successful",
        }
    ).encode()
    result = validate_upi(payload)
    assert result.accepted, result.reason
    assert result.payment.amount == Decimal("1250.50")
    assert result.payment.currency == "INR"
    assert result.payment.status == "SUCCESS"
    assert len(result.assessment.repairs) >= 5


# ---------------------------------------------------------------------------
# XML security
# ---------------------------------------------------------------------------

XXE_ATTACK = b"""<?xml version="1.0"?>
<!DOCTYPE Document [<!ENTITY xxe SYSTEM "file:///etc/hostname">]>
<Document xmlns="urn:paytrace:pacs.008:v1"><FIToFICstmrCdtTrf><GrpHdr>
<MsgId>&xxe;</MsgId><CreDtTm>2026-10-27T06:01:00Z</CreDtTm></GrpHdr>
</FIToFICstmrCdtTrf></Document>"""

BILLION_LAUGHS = b"""<?xml version="1.0"?>
<!DOCTYPE lolz [
 <!ENTITY lol "lol">
 <!ENTITY lol2 "&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;">
 <!ENTITY lol3 "&lol2;&lol2;&lol2;&lol2;&lol2;&lol2;&lol2;&lol2;&lol2;&lol2;">
 <!ENTITY lol4 "&lol3;&lol3;&lol3;&lol3;&lol3;&lol3;&lol3;&lol3;&lol3;&lol3;">
]>
<Document xmlns="urn:paytrace:pacs.008:v1"><FIToFICstmrCdtTrf><GrpHdr>
<MsgId>&lol4;</MsgId><CreDtTm>2026-10-27T06:01:00Z</CreDtTm></GrpHdr>
</FIToFICstmrCdtTrf></Document>"""

PADDED_NAME = b"""<Document xmlns="urn:paytrace:pacs.008:v1"><FIToFICstmrCdtTrf>
<GrpHdr><MsgId>MSG-PAD</MsgId><CreDtTm>2026-10-27T06:01:00Z</CreDtTm></GrpHdr>
<CdtTrfTxInf><PmtId><EndToEndId>E2E-PAD</EndToEndId></PmtId>
<IntrBkSttlmAmt Ccy="GBP">250.00</IntrBkSttlmAmt>
<Dbtr><Nm>  Padded Debtor Ltd </Nm></Dbtr>
<Cdtr><Nm>Clean Creditor Ltd</Nm></Cdtr>
</CdtTrfTxInf></FIToFICstmrCdtTrf></Document>"""


def test_external_entity_expansion_is_refused(schema):
    """XXE: the parser must not resolve an external entity."""
    result = validate_pacs008(XXE_ATTACK, schema)
    assert not result.accepted


def test_billion_laughs_is_refused(schema):
    """Entity-expansion denial of service must not be attempted."""
    result = validate_pacs008(BILLION_LAUGHS, schema)
    assert not result.accepted


def test_malformed_xml_is_quarantined(schema):
    result = validate_pacs008(b"<Document><unclosed>", schema)
    assert not result.accepted
    assert result.assessment is not None
    assert result.assessment.detected & {"MALFORMED_PAYLOAD", "TRUNCATED_PAYLOAD"}


def test_xsd_errors_map_onto_the_defect_taxonomy():
    """A schema violation is translated, not collapsed into 'malformed'."""
    assert classify_xsd_error("Missing child element(s). Expected is ( Dbtr )")[0] == (
        "MISSING_REQUIRED_FIELD"
    )
    amount_error = (
        "Element '{urn:paytrace:pacs.008:v1}IntrBkSttlmAmt': 'abc' is not a valid value "
        "of the atomic type 'xs:decimal'."
    )
    assert classify_xsd_error(amount_error)[0] == "AMOUNT_NON_NUMERIC"
    time_error = (
        "Element '{urn:paytrace:pacs.008:v1}CreDtTm': 'xyz' is not a valid value "
        "of the atomic type 'xs:dateTime'."
    )
    assert classify_xsd_error(time_error)[0] == "TIMESTAMP_UNPARSEABLE"
    assert classify_xsd_error("something else entirely")[0] == "MALFORMED_PAYLOAD"


def test_iso_whitespace_padding_is_detected_not_silently_stripped(schema):
    """Extracting element text must not pre-clean it.

    Stripping in the extractor would repair the defect before the cleaner could
    count it, under-reporting the consistency dimension.
    """
    result = validate_pacs008(PADDED_NAME, schema)
    assert result.accepted
    assert "WHITESPACE_PADDING" in result.assessment.detected
    assert result.payment.debtor_name == "Padded Debtor Ltd"
