from __future__ import annotations

from collections import Counter, defaultdict
from decimal import Decimal
from typing import Iterable

from .models import CanonicalPayment, PipelineRecord


def quality_metrics(records: Iterable[PipelineRecord]) -> dict[str, object]:
    items = list(records)
    reasons = Counter(record.reason for record in items if record.disposition == "quarantined")
    return {
        "received": len(items),
        "accepted": sum(record.disposition == "accepted" for record in items),
        "quarantined": sum(record.disposition == "quarantined" for record in items),
        "duplicate_deliveries": sum(record.disposition == "duplicate-delivery" for record in items),
        "conflicting_deliveries": sum(record.disposition == "conflicting-delivery" for record in items),
        "quarantine_reasons": dict(sorted((key or "unknown", value) for key, value in reasons.items())),
    }


def reconciliation(payments: Iterable[CanonicalPayment]) -> list[dict[str, object]]:
    grouped: dict[tuple[str, str], list[CanonicalPayment]] = defaultdict(list)
    for payment in payments:
        grouped[(payment.rail, payment.currency)].append(payment)
    return [
        {
            "rail": rail,
            "currency": currency,
            "payment_count": len(items),
            "total_amount": str(sum((item.amount for item in items), Decimal("0.00"))),
            "success_count": sum(item.status == "SUCCESS" for item in items),
        }
        for (rail, currency), items in sorted(grouped.items())
    ]
