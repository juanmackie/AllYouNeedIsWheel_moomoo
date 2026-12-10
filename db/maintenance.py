"""Time-gated retention pruning for a long-running dashboard process.

``OptionsDatabase`` construction used to prune unconditionally, but a
container that stays up for months never constructs another one, so
``option_chain_snapshots`` (14-day retention) and ``option_contracts``
(7-day) would grow without bound. This module therefore gates the prune on
the run path AND at construction: at most once per ``PRUNE_INTERVAL_HOURS``
shared through the stamp below, whichever path gets there first.

The gate is the ``settings`` row that ``prune_retained_data`` stamps on every
successful prune, so:

- a restart cannot cause a second prune inside the interval;
- the run path reads one row and one timestamp, nothing else, per refresh;
- a failed prune leaves the old stamp in place and is retried on the next run.

Retention windows are unchanged; they stay in ``db.database.DEFAULT_RETENTION_DAYS``.
"""

from __future__ import annotations

import logging
import threading
from datetime import datetime, timedelta, timezone

from db.database import PRUNE_GATE_KEY

logger = logging.getLogger("db.maintenance")

PRUNE_INTERVAL_HOURS = 24

# One prune at a time per process. Two refreshes overlapping (a manual run while
# a scheduled one is in flight) must not both sweep the same rows.
_prune_lock = threading.Lock()


def last_prune_at(db) -> datetime | None:
    """Return when retention last ran, or None when it never has."""
    raw = db.get_setting(PRUNE_GATE_KEY)
    if not raw:
        return None
    try:
        parsed = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
    except ValueError:
        # A corrupt stamp must not stop pruning forever; treat it as never run.
        logger.warning("Ignoring unparseable retention stamp %r", raw)
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def prune_is_due(db, *, now_utc: datetime | None = None, interval_hours: float = PRUNE_INTERVAL_HOURS) -> bool:
    """True when the interval has elapsed since the last recorded prune."""
    current = now_utc or datetime.now(timezone.utc)
    if current.tzinfo is None:
        current = current.replace(tzinfo=timezone.utc)
    last = last_prune_at(db)
    if last is None:
        return True
    return current - last >= timedelta(hours=float(interval_hours))


def maybe_prune_retained_data(
    db,
    *,
    now_utc: datetime | None = None,
    interval_hours: float = PRUNE_INTERVAL_HOURS,
) -> dict | None:
    """Prune expired retention rows when due; return the prune summary when it ran.

    Returns ``None`` when the interval has not elapsed or another thread is
    already pruning. Callers treat this as maintenance, not as part of the
    published run: an exception here must never fail a run that is already
    published.
    """
    if not _prune_lock.acquire(blocking=False):
        logger.debug("Retention prune skipped: another prune is in progress")
        return None
    try:
        if not prune_is_due(db, now_utc=now_utc, interval_hours=interval_hours):
            return None
        deleted = db.prune_retained_data()
        logger.info("Time-gated retention prune ran: %s", deleted)
        return deleted
    finally:
        _prune_lock.release()
