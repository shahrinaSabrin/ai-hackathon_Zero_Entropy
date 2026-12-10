"""Stateless request validation (Problem Statement §7, §8.4).

Returns an error code string, or None when the event is well-formed.
Session-dependent checks (UNKNOWN_SESSION / UNKNOWN_ACCOUNT) live in the store.
"""
from __future__ import annotations

import re
from datetime import date, datetime
from typing import Any

from .keywords import AGE_BANDS, DECISIONS, ENTRY_MODES, EVENT_TYPES, RAILS, RULE_REASONS, SEGMENTS, VERDICTS

TS_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\+06:00$")
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


class Invalid(Exception):
    def __init__(self, code: str):
        self.code = code


def _missing(obj: dict, key: str) -> bool:
    return key not in obj or obj[key] is None


def _int(v: Any) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def _ts(v: Any) -> bool:
    if not isinstance(v, str) or not TS_RE.match(v):
        return False
    try:
        datetime.fromisoformat(v)
        return True
    except ValueError:
        return False


def parse_ts(v: str) -> int:
    return int(datetime.fromisoformat(v).timestamp())


# field -> checker
def _str(v): return isinstance(v, str)
def _pos_int(v): return _int(v) and v > 0
def _nonneg_int(v): return _int(v) and v >= 0
def _bool(v): return isinstance(v, bool)
def _enum(*vals): return lambda v: isinstance(v, str) and v in vals


CUSTOMER = {
    "id": _str, "segment": _enum(*SEGMENTS), "age_band": _enum(*AGE_BANDS),
    "account_age_days": _nonneg_int, "last_active_days": _nonneg_int,
    "avg_monthly_out": _nonneg_int, "home_geo": _str,
}


def _counterparty(v):
    _block(v, {"account_id": _str, "bank": _str, "name": _str})
    if "first_seen" not in v:
        raise Invalid("MISSING_FIELD")
    fs = v["first_seen"]
    if fs is not None:
        if not isinstance(fs, str) or not DATE_RE.match(fs):
            raise Invalid("INVALID_FIELD")
        try:
            date.fromisoformat(fs)
        except ValueError:
            raise Invalid("INVALID_FIELD")
    return True


def _block(v, spec):
    if not isinstance(v, dict):
        raise Invalid("INVALID_FIELD")
    for k in spec:
        if _missing(v, k):
            raise Invalid("MISSING_FIELD")
    for k, chk in spec.items():
        if not chk(v[k]):
            raise Invalid("INVALID_FIELD")
    return True


def _customer(v): return _block(v, CUSTOMER)
def _beneficiary(v): return _block(v, {"account_id": _str, "bank": _str, "name": _str})
def _merchant(v): return _block(v, {"id": _str, "category": _str, "country": _str})


def _ruleset(v):
    if not isinstance(v, dict):
        raise Invalid("INVALID_FIELD")
    for k in ("version", "default", "rules"):
        if _missing(v, k):
            raise Invalid("MISSING_FIELD")
    d = v["default"]
    if not isinstance(d, dict) or d.get("decision") not in DECISIONS or d.get("reason") not in RULE_REASONS:
        raise Invalid("INVALID_FIELD")
    if not isinstance(v["rules"], list):
        raise Invalid("INVALID_FIELD")
    for r in v["rules"]:
        if not isinstance(r, dict):
            raise Invalid("INVALID_FIELD")
        for k in ("id", "priority", "enabled", "text"):
            if _missing(r, k):
                raise Invalid("MISSING_FIELD")
        if not (_str(r["id"]) and _int(r["priority"]) and _bool(r["enabled"]) and _str(r["text"])):
            raise Invalid("INVALID_FIELD")
    return True


def _config(v):
    if not isinstance(v, dict):
        raise Invalid("INVALID_FIELD")
    for k in ("night_start", "night_end", "hold_capacity_per_hour", "gap_timeout_ms", "accounts", "rules"):
        if _missing(v, k):
            raise Invalid("MISSING_FIELD")
    if not (_ts(v["night_start"]) and _ts(v["night_end"])):
        raise Invalid("INVALID_FIELD")
    if not (_nonneg_int(v["hold_capacity_per_hour"]) and _nonneg_int(v["gap_timeout_ms"])):
        raise Invalid("INVALID_FIELD")
    if not isinstance(v["accounts"], list):
        raise Invalid("INVALID_FIELD")
    for a in v["accounts"]:
        _block(a, {"account_id": _str, "customer_id": _str, "balance": _int})
    _ruleset(v["rules"])
    return True


TYPE_FIELDS: dict[str, dict] = {
    "ANALYST_VERDICT": {"ref_seq": _int, "verdict": _enum(*VERDICTS)},
    "BENEFICIARY_ADD": {"customer": _customer, "beneficiary": _beneficiary},
    "BILL_PAY": {"customer": _customer, "account_id": _str, "amount": _pos_int, "biller_category": _str},
    "CARD_TXN": {"customer": _customer, "account_id": _str, "amount": _pos_int, "card_id": _str,
                 "merchant": _merchant, "entry_mode": _enum(*ENTRY_MODES)},
    "DEVICE_CHANGE": {"customer": _customer, "old_device_id": _str, "new_device_id": _str},
    "LOGIN": {"customer": _customer, "device_id": _str, "geo": _str, "success": _bool},
    "MFS_CASHOUT": {"customer": _customer, "account_id": _str, "amount": _pos_int, "agent_id": _str, "geo": _str},
    "PASSWORD_RESET": {"customer": _customer, "device_id": _str, "method": _str},
    "REMITTANCE_IN": {"customer": _customer, "account_id": _str, "amount": _pos_int, "source_country": _str},
    "RULES_UPDATE": {"rules": _ruleset},
    "SALARY_CREDIT": {"customer": _customer, "account_id": _str, "amount": _pos_int, "source": _str},
    "SESSION_END": {},
    "SESSION_START": {"config": _config},
    "SIM_SWAP": {"customer": _customer},
    "TRANSFER": {"customer": _customer, "account_id": _str, "amount": _pos_int, "rail": _enum(*RAILS),
                 "device_id": _str, "geo": _str, "counterparty": _counterparty},
}
OPTIONAL_STR = {"MFS_CASHOUT": ("memo",), "TRANSFER": ("memo",)}


def validate(ev: Any) -> None:
    """Raise Invalid(code) when the event is malformed."""
    if not isinstance(ev, dict):
        raise Invalid("MALFORMED_JSON")
    for k in ("session_id", "seq", "type", "ts", "received_at"):
        if _missing(ev, k):
            raise Invalid("MISSING_FIELD")
    if not isinstance(ev["type"], str):
        raise Invalid("INVALID_FIELD")
    if ev["type"] not in EVENT_TYPES:
        raise Invalid("UNKNOWN_TYPE")
    if not isinstance(ev["session_id"], str) or not ev["session_id"]:
        raise Invalid("INVALID_FIELD")
    if not _int(ev["seq"]) or ev["seq"] < 1:
        raise Invalid("INVALID_FIELD")
    if not (_ts(ev["ts"]) and _ts(ev["received_at"])):
        raise Invalid("INVALID_FIELD")
    if parse_ts(ev["received_at"]) < parse_ts(ev["ts"]):
        raise Invalid("INVALID_FIELD")
    spec = TYPE_FIELDS[ev["type"]]
    for k in spec:
        if _missing(ev, k):
            raise Invalid("MISSING_FIELD")
    for k, chk in spec.items():
        if not chk(ev[k]):
            raise Invalid("INVALID_FIELD")
    for k in OPTIONAL_STR.get(ev["type"], ()):
        if ev.get(k) is not None and not isinstance(ev[k], str):
            raise Invalid("INVALID_FIELD")
    if ev["type"] == "SESSION_START" and ev["seq"] != 1:
        raise Invalid("INVALID_FIELD")
