"""Built-in facts and history features (Rule Language §1.5, §1.6, §2)."""
from __future__ import annotations

from datetime import date, datetime
from typing import Any, Callable

from .keywords import BUILTIN_FACTS, FEATURES, MONEY_OUT, Feature

MISSING = object()  # sentinel: the fact is missing (rendered as null)


def get_path(obj: Any, path: str) -> Any:
    """Dotted-path lookup. Returns MISSING when absent or null."""
    cur = obj
    for part in path.split("."):
        if not isinstance(cur, dict) or part not in cur:
            return MISSING
        cur = cur[part]
    return MISSING if cur is None else cur


def typed_key(v: Any) -> tuple[str, Any]:
    """Equality key where values of different JSON types never match."""
    if isinstance(v, bool):
        return ("bool", v)
    if isinstance(v, (int, float)):
        return ("num", v)
    if isinstance(v, str):
        return ("str", v)
    return (type(v).__name__, repr(v))


def _is_num(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


FILTERS: dict[str, Callable[[dict], bool]] = {
    "failed": lambda e: e.get("success") is False,
    "succeeded": lambda e: e.get("success") is True,
    "amount_ge_10000": lambda e: _is_num(e.get("amount")) and e["amount"] >= 10000,
    "amount_le_100": lambda e: _is_num(e.get("amount")) and e["amount"] <= 100,
    "new_payee": lambda e: get_path(e, "counterparty.first_seen") is MISSING,
}


class Rec:
    """One processed event of the night, with its parsed time (epoch seconds)."""
    __slots__ = ("seq", "type", "ev", "t")

    def __init__(self, seq: int, ev: dict, t: int):
        self.seq, self.type, self.ev, self.t = seq, ev["type"], ev, t


def compute_feature(feat: Feature, ev: dict, t: int, history: list[Rec]) -> Any:
    key_val = get_path(ev, feat.key)
    if key_val is MISSING:
        return MISSING
    kk = typed_key(key_val)
    lo = t - feat.window * 60 if feat.window is not None else None
    filt = FILTERS.get(feat.filt) if feat.filt else None

    def qualifies(e: dict, te: int) -> bool:
        if e.get("type") not in feat.types:
            return False
        if lo is not None and not (lo <= te <= t):
            return False
        v = get_path(e, feat.key)
        if v is MISSING or typed_key(v) != kk:
            return False
        return filt is None or filt(e)

    rows = [(r.ev, r.t) for r in history if qualifies(r.ev, r.t)]
    if feat.include_current and qualifies(ev, t):
        rows.append((ev, t))

    k = feat.kind
    if k == "count":
        return len(rows)
    if k == "distinct":
        vals = {typed_key(v) for e, _ in rows if (v := get_path(e, feat.target)) is not MISSING}
        return len(vals)
    if k == "sum":
        return sum(e["amount"] for e, _ in rows if _is_num(e.get("amount")))
    if k == "max":
        amts = [e["amount"] for e, _ in rows if _is_num(e.get("amount"))]
        return max(amts) if amts else MISSING
    if k == "last":
        if not rows:
            return MISSING
        return get_path(rows[-1][0], feat.target)
    if k == "mins_since":
        if not rows:
            return MISSING
        return (t - rows[-1][1]) // 60
    raise ValueError(k)


def compute_builtin(name: str, ev: dict, t: int, ctx: "FactContext") -> Any:
    etype = ev.get("type")
    money_out = etype in MONEY_OUT
    if name == "account.balance":
        return ctx.balance_before if money_out else MISSING
    if name == "txn.hour":
        return ctx.dhaka_dt.hour if money_out else MISSING
    if name == "txn.geo_is_home":
        if not money_out:
            return MISSING
        geo = get_path(ev, "geo")
        if geo is MISSING:
            return MISSING
        return geo == get_path(ev, "customer.home_geo")
    if name == "txn.amount_pct_of_monthly_avg":
        if not money_out or not _is_num(ev.get("amount")):
            return MISSING
        avg = get_path(ev, "customer.avg_monthly_out")
        avg = avg if _is_num(avg) else 0
        return (ev["amount"] * 100) // max(1, avg)
    if etype != "TRANSFER":
        return MISSING
    cp = ev.get("counterparty") or {}
    if name == "counterparty.is_new":
        return cp.get("first_seen") is None
    if name == "counterparty.first_seen_days":
        fs = cp.get("first_seen")
        if fs is None:
            return MISSING
        try:
            return (ctx.dhaka_dt.date() - date.fromisoformat(fs)).days
        except (TypeError, ValueError):
            return MISSING
    if name == "counterparty.confirmed_fraud":
        acct = cp.get("account_id")
        return acct in ctx.fraud_payees
    if name == "counterparty.mins_since_beneficiary_add":
        acct = cp.get("account_id")
        cust = get_path(ev, "customer.id")
        last = None
        for r in ctx.history:
            if (r.type == "BENEFICIARY_ADD" and get_path(r.ev, "beneficiary.account_id") == acct
                    and get_path(r.ev, "customer.id") == cust):
                last = r.t
        return MISSING if last is None else (t - last) // 60
    return MISSING


class FactContext:
    """Lazily computes and memoises every fact for one event."""

    def __init__(self, ev: dict, t: int, dhaka_dt: datetime, history: list[Rec],
                 balance_before: int | None, fraud_payees: set):
        self.ev, self.t, self.dhaka_dt, self.history = ev, t, dhaka_dt, history
        self.balance_before = balance_before
        self.fraud_payees = fraud_payees
        self._cache: dict[str, Any] = {}

    def get(self, name: str) -> Any:
        if name in self._cache:
            return self._cache[name]
        if name.startswith("event."):
            from .keywords import EVENT_FIELDS
            val = get_path(self.ev, name[6:]) if name in EVENT_FIELDS else MISSING
        elif name in FEATURES:
            val = compute_feature(FEATURES[name], self.ev, self.t, self.history)
        elif name in BUILTIN_FACTS:
            val = compute_builtin(name, self.ev, self.t, self)
        else:
            val = MISSING  # not in the keyword table: always missing
        self._cache[name] = val
        return val
