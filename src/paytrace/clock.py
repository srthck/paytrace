"""Pinned temporal configuration.

Every time-dependent decision in PayTrace reads from this module rather than the
system clock. That is what makes a batch reproducible: regenerate with the same
seed on any machine in any year and the timeliness verdicts are identical.

In production, ``BATCH_ANCHOR`` would be the batch ingestion timestamp supplied
by the scheduler. It is pinned here so that published quality scores remain
verifiable after the fact.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

#: Reference "now" for a batch. Timeliness is judged against this, not the host clock.
BATCH_ANCHOR = datetime(2026, 11, 1, 0, 0, tzinfo=timezone.utc)

#: Offset assumed when a UPI timestamp carries no UTC offset (IST, +05:30).
#: A fixed offset is used instead of a named zone so the project needs no
#: ``tzdata`` dependency on Windows. India has no daylight saving, so a fixed
#: offset is exactly correct for this rail -- it would not be for a UK rail.
SOURCE_UTC_OFFSET = timedelta(hours=5, minutes=30)

#: Tolerance for sender clock drift before a timestamp counts as future-dated.
CLOCK_SKEW_TOLERANCE = timedelta(minutes=5)

#: Events older than this relative to the anchor are flagged as stale.
RETENTION_WINDOW = timedelta(days=180)

#: Earliest timestamp considered plausible at all (guards epoch-zero defaults).
EPOCH_FLOOR = datetime(2015, 1, 1, tzinfo=timezone.utc)


def future_limit() -> datetime:
    return BATCH_ANCHOR + CLOCK_SKEW_TOLERANCE


def stale_limit() -> datetime:
    return BATCH_ANCHOR - RETENTION_WINDOW
