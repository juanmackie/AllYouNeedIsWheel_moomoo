"""
Shared Config Service

Provides a singleton Config instance to avoid repeated config file parsing.
All services should use get_config() instead of creating new Config() instances.
"""

from config import Config as BaseConfig

# Singleton instance
_config_instance = None


def get_config():
    """
    Get or create the singleton Config instance.

    This ensures the config file is only read once at startup,
    avoiding repeated file I/O and environment variable parsing.

    Returns:
        Config: The singleton Config instance

    Example:
        from api.services.config import get_config

        config = get_config()
        db_path = config.get('db_path')
        host = config.get('host')
    """
    global _config_instance
    if _config_instance is None:
        _config_instance = BaseConfig()
    return _config_instance


def _is_opaque_account_id(value) -> bool:
    """Whether ``value`` is an opaque broker identity (12 lowercase hex chars)."""
    if not isinstance(value, str):
        return False
    text = value.strip()
    return len(text) == 12 and all(char in "0123456789abcdef" for char in text)


def stored_portfolio_identity(db, env):
    """Return the opaque account last resolved for ``env``, or '' when unknown.

    Writes remember the resolved broker account in the settings table; reads
    use it when no ``account_id`` is configured, so both sides scope to the
    same book. A missing handle, an unreadable setting, or a malformed value
    is unknown (empty), never a guess.
    """
    reader = getattr(db, "get_portfolio_identity", None)
    if not callable(reader):
        return ""
    try:
        stored = reader(env)
    except Exception:
        return ""
    return stored.strip() if _is_opaque_account_id(stored) else ""


def get_current_identity(db=None):
    """Return the (env, opaque_account_id) identity for the current runtime.

    Used to scope history/journal reads to this environment and account (C04).
    A configured ``account_id`` wins. Without one, the identity last resolved
    by a refresh (persisted per env, read through ``db``) is used so reads and
    writes agree on the same book. Never-refreshed and legacy databases keep
    the empty-account fallback.
    """
    from core.wheel_runner import opaque_account_id

    cfg = get_config()
    env = str(cfg.get("portfolio_env", "SIMULATE")).strip().upper()
    account = str(cfg.get("account_id", "") or "").strip()
    if account:
        return env, opaque_account_id(account)
    return env, stored_portfolio_identity(db, env)
