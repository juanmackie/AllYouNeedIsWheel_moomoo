"""
Moomoo connection constants and pure utility functions.
Extracted from the decomposed connection modules for maintainability.
"""

import re

# isort: off
import core.moomoo_sdk_log  # noqa: F401 - prepares the SDK log dir before the moomoo import below

from moomoo import (
    SecurityFirm,
    TrdEnv,
)

# isort: on

from core.logging_config import get_logger
from core.utils import safe_float

logger = get_logger("ayniwheel.connection", "moomoo")


def _safe_close_context(context):
    if context is None:
        return
    try:
        context.close()
    except Exception:
        pass


def _is_truthy_flag(value):
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "y", "ok", "connected", "ready"}
    return False


def _clean_account_id(value):
    if value is None:
        return ""

    account_id = str(value).strip()
    if not account_id or account_id.upper() == "YOUR_MOOMOO_ACCOUNT_ID":
        return ""

    return account_id


def _env_name(trd_env):
    return "SIMULATE" if trd_env == TrdEnv.SIMULATE else "REAL"


def _normalize_trd_env(value, default_env):
    if value is None:
        return default_env

    if value in (TrdEnv.SIMULATE, TrdEnv.REAL):
        return value

    text = str(value).strip().upper()
    if text in {"SIM", "SIMULATE", "PAPER"}:
        return TrdEnv.SIMULATE
    if text in {"REAL", "LIVE"}:
        return TrdEnv.REAL

    return default_env


def _normalize_security_firm(value, default_firm=SecurityFirm.FUTUSECURITIES):
    if value is None:
        return default_firm

    if value in {
        SecurityFirm.FUTUSECURITIES,
        SecurityFirm.FUTUINC,
        SecurityFirm.FUTUSG,
        SecurityFirm.FUTUAU,
        SecurityFirm.FUTUCA,
        SecurityFirm.FUTUJP,
        SecurityFirm.FUTUMY,
    }:
        return value

    attr_name = str(value).strip().upper()
    if hasattr(SecurityFirm, attr_name):
        return getattr(SecurityFirm, attr_name)

    logger.warning(f"Unknown moomoo security firm '{value}', falling back to {default_firm}")
    return default_firm


_EXCHANGE_PREFIXES = frozenset({"US", "HK", "SZ", "SH", "SS", "SG", "JP", "UK", "DE", "FR", "IT", "CA", "AU", "NZ"})


def _strip_exchange_prefix(code):
    """Drop a known leading exchange prefix, keeping class-share dots.

    ``US.BRK.B260102C00100000`` -> ``BRK.B260102C00100000``;
    ``BRK.B`` stays ``BRK.B`` because ``BRK`` is not an exchange.
    """
    text = str(code or "").strip()
    head, sep, rest = text.partition(".")
    if sep and head.upper() in _EXCHANGE_PREFIXES:
        return rest
    return text


def infer_security_type_from_code(code):
    if not code:
        return ""

    normalized = str(code).strip()
    if not re.match(r"^[A-Z]{2}\.", normalized):
        return ""

    root = _strip_exchange_prefix(normalized)
    if re.match(r"^[A-Z]+(?:\.[A-Z]+)*\d{6}[CP]\d+$", root):
        return "OPT"

    if re.match(r"^[A-Z]+(?:\.[A-Z]+)*$", root):
        return "STK"

    return ""


def parse_option_code_metadata(code):
    if not code:
        return None

    suffix = _strip_exchange_prefix(code)
    match = re.match(r"^(?P<underlying>[A-Z]+(?:\.[A-Z]+)*)(?P<expiry>\d{6})(?P<right>[CP])(?P<strike>\d+)$", suffix)
    if not match:
        return None

    expiry = match.group("expiry")
    year = 2000 + int(expiry[0:2])
    month = expiry[2:4]
    day = expiry[4:6]

    strike_digits = match.group("strike")
    strike_price = int(strike_digits) / 1000

    return {
        "underlying": match.group("underlying"),
        "expiration": f"{year:04d}{month}{day}",
        "strike": strike_price,
        "option_type": "CALL" if match.group("right") == "C" else "PUT",
    }


def _first_non_zero(*values):
    for value in values:
        numeric_value = safe_float(value, None)
        if numeric_value is not None and numeric_value != 0:
            return numeric_value

    for value in values:
        numeric_value = safe_float(value, None)
        if numeric_value is not None:
            return numeric_value

    return 0.0
