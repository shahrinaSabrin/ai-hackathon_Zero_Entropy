"""Behaviour tests for ordering, idempotency, validation, ledger and rules.

Rules are injected through the compiler cache, so no LLM is needed.
Run:  python -m pytest -q
"""
from __future__ import annotations

import asyncio
import itertools
import json

import httpx
import pytest

from app import compiler
from app.features import MISSING
from app.main import app
from app.rules import eval_leaf

_sid = itertools.count(1)
CUST = {"id": "C-1", "segment": "SALARIED", "age_band": "26-35", "account_age_days": 900,
        "last_active_days": 1, "avg_monthly_out": 20000, "home_geo": "Dhaka"}
CUST2 = dict(CUST, id="C-2")


def ts(minute: int) -> str:
    from datetime import datetime, timedelta
    return (datetime.fromisoformat("2026-12-10T22:00:00+06:00") + timedelta(minutes=minute)).isoformat()


def rule(text: str, when: dict, decision="DECLINE", reason="ACCOUNT_TAKEOVER", freeze=False, stop=False):
    compiler.CACHE.mem[text] = {"when": when, "decision": decision, "reason": reason,
                                "freeze": freeze, "stop": stop}
    return text


class Night:
    def __init__(self, rules: list[tuple[str, int]], balances=None, capacity=5, gap_ms=300,
                 default=("APPROVE", "NONE")):
        self.sid = f"T-{next(_sid)}"
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t")
        balances = balances or {"A-1": 100000, "A-2": 5000}
        owners = {"A-1": "C-1", "A-2": "C-2"}
        self.start = {
            "session_id": self.sid, "seq": 1, "type": "SESSION_START", "ts": ts(0), "received_at": ts(0),
            "config": {"night_start": ts(0), "night_end": ts(300), "hold_capacity_per_hour": capacity,
                       "gap_timeout_ms": gap_ms,
                       "accounts": [{"account_id": a, "customer_id": owners.get(a, "C-9"), "balance": b}
                                    for a, b in balances.items()],
                       "rules": self.ruleset(rules, default)}}

    @staticmethod
    def ruleset(rules, default=("APPROVE", "NONE"), version="R"):
        return {"version": version, "default": {"decision": default[0], "reason": default[1]},
                "rules": [{"id": f"R{i}", "priority": p, "enabled": True, "text": t}
                          for i, (t, p) in enumerate(rules)]}

    async def send(self, ev: dict):
        ev = {"session_id": self.sid, "received_at": ev["ts"], **ev}
        r = await self.client.post("/decide", content=json.dumps(ev))
        return r.status_code, r.json()


def transfer(seq, minute, amount, acct="A-1", cust=CUST, payee="X-9", first_seen=None, rail="NPSB", **kw):
    return {"seq": seq, "type": "TRANSFER", "ts": ts(minute), "customer": cust, "account_id": acct,
            "amount": amount, "rail": rail, "device_id": "D-1", "geo": "Dhaka",
            "counterparty": {"account_id": payee, "bank": "B", "name": "N", "first_seen": first_seen}, **kw}


def run(coro):
    return asyncio.run(coro)


# ------------------------------------------------------------------ ordering
def test_out_of_order_is_reordered():
    big = rule("t-ooo", {"fact": "f.out_count_10m", "op": "gte", "value": 1})

    async def go():
        n = Night([(big, 1)])
        assert (await n.send(n.start))[0] == 200
        # seq 3 arrives before seq 2; seq 3 must see seq 2 in its history.
        r3 = asyncio.create_task(n.send(transfer(3, 6, 100)))
        await asyncio.sleep(0.05)
        r2 = await n.send(transfer(2, 5, 100))
        s3, b3 = await r3
        assert r2[1]["decision"] == "APPROVE"
        assert b3["decision"] == "DECLINE" and b3["facts"]["f.out_count_10m"] == 1
        assert b3["balance_after"] == 100000 - 100 - 100 + 100  # declined: unchanged after seq 2
    run(go())


def test_gap_timeout_then_stale_and_duplicates():
    async def go():
        n = Night([], gap_ms=200)
        await n.send(n.start)
        s, b = await n.send(transfer(3, 6, 100))  # seq 2 is lost
        assert s == 200 and b["balance_after"] == 99900
        assert await n.send(transfer(2, 5, 100)) == (409, {"error": "STALE_SEQ"})
        # duplicate returns the first answer; a changed payload is a mismatch
        assert await n.send(transfer(3, 6, 100)) == (200, b)
        assert (await n.send(transfer(3, 6, 999)))[1] == {"error": "PAYLOAD_MISMATCH"}
        assert (await n.send(dict(n.start)))[1]["decision"] == "ACK"
    run(go())


def test_duplicate_answer_survives_rules_update():
    r1 = rule("t-dup-1", {"fact": "event.amount", "op": "gte", "value": 50})

    async def go():
        n = Night([(r1, 1)])
        await n.send(n.start)
        first = await n.send(transfer(2, 5, 100))
        assert first[1]["decision"] == "DECLINE"
        await n.send({"seq": 3, "type": "RULES_UPDATE", "ts": ts(6), "rules": Night.ruleset([])})
        assert await n.send(transfer(2, 5, 100)) == first
    run(go())


def test_sessions_are_isolated():
    async def go():
        a, b = Night([]), Night([])
        await a.send(a.start)
        await b.send(b.start)
        await a.send(transfer(2, 5, 1000))
        s, body = await b.send(transfer(2, 5, 10))
        assert body["balance_after"] == 99990
    run(go())


# ------------------------------------------------------------------ validation
@pytest.mark.parametrize("mutate,code", [
    (lambda e: e.pop("amount"), "MISSING_FIELD"),
    (lambda e: e.update(amount=0), "INVALID_FIELD"),
    (lambda e: e.update(amount=10.5), "INVALID_FIELD"),
    (lambda e: e.update(amount=True), "INVALID_FIELD"),
    (lambda e: e.update(rail="SWIFT"), "INVALID_FIELD"),
    (lambda e: e.update(ts="2026-12-10 22:05:00"), "INVALID_FIELD"),
    (lambda e: e.update(type="TELEPORT"), "UNKNOWN_TYPE"),
    (lambda e: e.update(account_id="A-404"), "UNKNOWN_ACCOUNT"),
    (lambda e: e.update(rail="INTERNAL"), "UNKNOWN_ACCOUNT"),  # payee X-9 is not ours
    (lambda e: e["counterparty"].pop("first_seen"), "MISSING_FIELD"),
    (lambda e: e.update(memo=None), None),
])
def test_validation(mutate, code):
    async def go():
        n = Night([])
        await n.send(n.start)
        ev = transfer(2, 5, 100)
        mutate(ev)
        s, b = await n.send(ev)
        if code is None:
            assert s == 200
        else:
            assert (s, b) == (400, {"error": code})
            # an invalid event does not take its seq: the valid one is processed
            s2, b2 = await n.send(transfer(2, 5, 100))
            assert s2 == 200 and b2["balance_after"] == 99900
    run(go())


def test_malformed_and_unknown_session():
    async def go():
        n = Night([])
        r = await n.client.post("/decide", content=b"{not json")
        assert (r.status_code, r.json()) == (400, {"error": "MALFORMED_JSON"})
        r = await n.client.post("/decide", content=b"[1,2]")
        assert r.json() == {"error": "MALFORMED_JSON"}
        assert await n.send(transfer(2, 5, 100)) == (400, {"error": "UNKNOWN_SESSION"})
    run(go())


# ------------------------------------------------------------------ ledger
def test_hold_verdicts_internal_and_capacity():
    hold = rule("t-hold", {"fact": "event.amount", "op": "gte", "value": 1000}, decision="HOLD")

    async def go():
        n = Night([(hold, 1)], capacity=2)
        await n.send(n.start)
        s, b = await n.send(transfer(2, 5, 1000, rail="INTERNAL", payee="A-2"))
        assert b["decision"] == "HOLD" and b["balance_after"] == 99000
        s, b = await n.send(transfer(3, 6, 2000))
        assert b["decision"] == "HOLD" and b["balance_after"] == 97000
        s, b = await n.send(transfer(4, 7, 3000))  # capacity of this hour used up
        assert b["decision"] == "APPROVE" and b["reason_codes"] == ["HOLD_CAPACITY_EXCEEDED"]
        assert b["matched_rules"] == ["R0"] and b["balance_after"] == 94000
        await n.send({"seq": 5, "type": "ANALYST_VERDICT", "ts": ts(8), "ref_seq": 2, "verdict": "LEGIT"})
        await n.send({"seq": 6, "type": "ANALYST_VERDICT", "ts": ts(9), "ref_seq": 3, "verdict": "FRAUD"})
        await n.send({"seq": 7, "type": "ANALYST_VERDICT", "ts": ts(9), "ref_seq": 3, "verdict": "FRAUD"})
        s, b = await n.send(transfer(8, 10, 10))
        assert b["balance_after"] == 94000 + 2000 - 10
        s, b = await n.send({"seq": 9, "type": "BILL_PAY", "ts": ts(11), "customer": CUST2, "account_id": "A-2",
                             "amount": 5900, "biller_category": "GAS"})
        # same hour, capacity used: approved; A-2 got 1000 from the LEGIT internal hold
        assert b["reason_codes"] == ["HOLD_CAPACITY_EXCEEDED"] and b["balance_after"] == 100
        s, b = await n.send(transfer(10, 70, 1000))  # next hour: capacity is back
        assert b["decision"] == "HOLD"
    run(go())


def test_freeze_funds_and_money_in():
    fr = rule("t-freeze", {"fact": "event.amount", "op": "gte", "value": 50000}, freeze=True, stop=True)

    async def go():
        n = Night([(fr, 1)])
        await n.send(n.start)
        s, b = await n.send(transfer(2, 5, 200000))
        assert b["reason_codes"] == ["INSUFFICIENT_FUNDS"] and b["matched_rules"] == []
        s, b = await n.send(transfer(3, 6, 60000))
        assert b["decision"] == "DECLINE" and b["actions"] == [{"type": "FREEZE", "account_id": "A-1"}]
        s, b = await n.send(transfer(4, 7, 10))
        assert b["reason_codes"] == ["ACCOUNT_FROZEN"] and b["balance_after"] == 100000
        s, b = await n.send({"seq": 5, "type": "SALARY_CREDIT", "ts": ts(8), "customer": CUST,
                             "account_id": "A-1", "amount": 500, "source": "ACME"})
        assert (b["decision"], b["reason_codes"], b["balance_after"]) == ("APPROVE", ["NONE"], 100500)
    run(go())


def test_confirmed_fraud_payee_and_multi_match():
    r1 = rule("t-cf", {"fact": "counterparty.confirmed_fraud", "op": "eq", "value": True},
              decision="DECLINE", reason="MULE_ACTIVITY")
    r2 = rule("t-any", {"all": []}, decision="HOLD", reason="SOCIAL_ENGINEERING_SCAM")

    async def go():
        n = Night([(r2, 5), (r1, 9)])
        await n.send(n.start)
        s, b = await n.send(transfer(2, 5, 100, payee="X-BAD"))
        assert b["decision"] == "HOLD" and b["facts"]["counterparty.confirmed_fraud"] is False
        await n.send({"seq": 3, "type": "ANALYST_VERDICT", "ts": ts(6), "ref_seq": 2, "verdict": "FRAUD"})
        s, b = await n.send(transfer(4, 7, 100, payee="X-BAD"))
        assert b["decision"] == "DECLINE"
        assert b["matched_rules"] == ["R0", "R1"]
        assert b["reason_codes"] == ["MULE_ACTIVITY"]  # only the winning (DECLINE) rule's reason
        assert b["balance_after"] == 100000  # first hold released by FRAUD, second declined
    run(go())


# ------------------------------------------------------------------ operators
def test_operator_semantics():
    assert eval_leaf("neq", MISSING, "x") is False
    assert eval_leaf("not_in", MISSING, ["x"]) is False
    assert eval_leaf("eq", True, 1) is False
    assert eval_leaf("neq", True, 1) is False
    assert eval_leaf("gt", True, 0) is False
    assert eval_leaf("in", 1, [True, "1"]) is False
    assert eval_leaf("not_in", 1, [True, "1"]) is True
    assert eval_leaf("in", "a", []) is False and eval_leaf("not_in", "a", []) is True
    assert eval_leaf("contains_any", "Invest BONUS now", ["bonus"]) is True
    assert eval_leaf("contains_any", "abc", [""]) is True
    assert eval_leaf("contains_any", "abc", []) is False
    assert eval_leaf("contains_any", 5, ["5"]) is False
    assert eval_leaf("is_missing", MISSING, None) is True
    assert eval_leaf("eq", 2**40, 2**40) is True


def test_outcome_parser():
    o = compiler.parse_outcome('When the memo contains any of these, ignoring case: "hold", "freeze", '
                               'approve it with no fraud reason and keep checking the rest.')
    assert o == {"decision": "APPROVE", "reason": "NONE", "freeze": False, "stop": False}
    o = compiler.parse_outcome("Decline it as card testing and freeze the account if ...; "
                               "do not check any further rules.")
    assert o == {"decision": "DECLINE", "reason": "CARD_TESTING", "freeze": True, "stop": True}


def test_cross_check_flags_wrong_numbers_and_strings():
    text = 'If the amount is at least 5000 Taka and the memo contains any of these, ignoring case: "gift", hold it.'
    good = {"all": [{"fact": "event.amount", "op": "gte", "value": 5000},
                    {"fact": "event.memo", "op": "contains_any", "value": ["gift"]}]}
    assert compiler.cross_check(text, good) == []
    bad = {"all": [{"fact": "event.amount", "op": "gte", "value": 500}]}
    assert len(compiler.cross_check(text, bad)) == 3


def test_feature_windows_and_inclusion():
    names = ["f.out_sum_30m", "f.out_sum_30m_inc", "f.out_count_10m", "f.senders_15m", "f.payers_60m",
             "f.tr_max_60m", "f.mins_since_out", "f.last_memo", "f.out_new_sum_90m", "f.card_30m",
             "txn.amount_pct_of_monthly_avg", "account.balance", "txn.hour", "counterparty.first_seen_days",
             "f.failed_logins_50m"]
    r = rule("t-feat", {"all": [{"fact": n, "op": "is_missing"} for n in names]}, decision="APPROVE")

    async def go():
        n = Night([(r, 1)])
        await n.send(n.start)
        await n.send(transfer(2, 0, 700, payee="X-7", memo="rent"))           # 22:00, excluded from 10m window
        await n.send(transfer(3, 20, 300, acct="A-2", cust=CUST2, payee="X-7", first_seen="2026-12-01"))
        s, b = await n.send(transfer(4, 30, 1000, payee="X-7", first_seen="2026-11-30"))  # 22:30
        f = b["facts"]
        assert f["f.out_sum_30m"] == 700            # 22:00 is inside [22:00, 22:30] (both ends)
        assert f["f.out_sum_30m_inc"] == 1700
        assert f["f.out_count_10m"] == 0
        assert f["f.senders_15m"] == 2              # A-2 at 22:20 + current A-1
        assert f["f.payers_60m"] == 2               # A-1 at 22:00 and A-2, current excluded
        assert f["f.tr_max_60m"] == 700
        assert f["f.mins_since_out"] == 30
        assert f["f.last_memo"] == "rent"
        assert f["f.out_new_sum_90m"] == 700
        assert f["f.card_30m"] is None              # a transfer has no card_id: missing
        assert f["txn.amount_pct_of_monthly_avg"] == 5
        assert f["account.balance"] == 100000 - 700
        assert f["txn.hour"] == 22
        assert f["counterparty.first_seen_days"] == 10
        assert "f.failed_logins_50m" not in f       # not in the keyword table: not echoed
    run(go())
