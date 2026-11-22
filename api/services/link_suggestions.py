"""Confirm-prompt read for the desk: unlinked recent short fills that match a published pick."""

from api.services.outcome_service import build_link_suggestions
from api.services.taken_links import read_taken_links

SNAPSHOT_LIMIT = 100
FILL_LIMIT = 500


def suggest_links(db, env, account_id) -> list:
    """Suggest, never record, links. A bounded local-SQLite read: recent runs and fills only."""
    fills = db.get_fills(env=env, account_id=account_id, security_type="OPT", limit=FILL_LIMIT)
    snapshots = db.get_run_snapshots(env=env, account_id=account_id, limit=SNAPSHOT_LIMIT)
    return build_link_suggestions(snapshots, fills, taken_links=read_taken_links(db, env, account_id))
