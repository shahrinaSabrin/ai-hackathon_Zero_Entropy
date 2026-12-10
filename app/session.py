"""Per-night state, in-order delivery and the bank's decision pipeline.

Ordering model (Problem Statement §6):
  * Each session processes events strictly in seq order, one at a time.
  * An event ahead of the next expected seq is buffered until the gap fills.
  * If the gap is not filled within gap_timeout_ms of the first buffered
    arrival, the missing seqs are given up and processing moves on.
  * A given-up seq that arrives later gets 409 STALE_SEQ.
  * A duplicate gets exactly the stored first answer (409 PAYLOAD_MISMATCH if
    its payload differs); a duplicate of a still-buffered event waits for it.
All of this runs on one asyncio loop, so state needs no locks.
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

from .compiler import compile_ruleset
from .features import MISSING, FactContext, Rec
from .keywords import MONEY, MONEY_IN, MONEY_OUT
from .rules import Ruleset, run_engine
from .validation import parse_ts

log = logging.getLogger("nightwatch.session")
DHAKA = timezone(timedelta(hours=6))
ACK = {"decision": "ACK", "reason_codes": ["NONE"], "matched_rules": [], "actions": []}
# How long an event may wait for its ruleset to finish compiling (8 s HTTP limit).
RULES_WAIT_S = 7.0


def fingerprint(ev: dict) -> str:
    """Payload identity of a delivery. received_at is network metadata, not payload."""
    return json.dumps({k: v for k, v in ev.items() if k != "received_at"}, sort_keys=True,
                      ensure_ascii=False, separators=(",", ":"))


@dataclass
class Pending:
    ev: dict
    fp: str
    arrived: float
    fut: asyncio.Future


@dataclass
class Hold:
    account_id: str
    amount: int
    internal_to: str | None
    open: bool = True


class Session:
    def __init__(self, sid: str, start_ev: dict):
        cfg = start_ev["config"]
        self.sid = sid
        self.gap_s = max(0, cfg.get("gap_timeout_ms", 1500)) / 1000.0
        self.hold_capacity = cfg.get("hold_capacity_per_hour", 0)
        self.available: dict[str, int] = {a["account_id"]: a["balance"] for a in cfg["accounts"]}
        self.frozen: set[str] = set()
        self.fraud_payees: set[str] = set()
        self.holds: dict[int, Hold] = {}
        self.hold_used: dict[str, int] = {}  # "YYYY-MM-DDTHH" (Dhaka) -> holds taken
        self.history: list[Rec] = []
        self.by_seq: dict[int, Rec] = {}
        self.responses: dict[int, tuple[int, dict, str]] = {}  # seq -> (status, body, fp)
        self.pending: dict[int, Pending] = {}
        self.next_seq = 1
        self.default = (cfg["rules"]["default"]["decision"], cfg["rules"]["default"]["reason"])
        self.ruleset_task: asyncio.Task | None = None
        self.ruleset: Ruleset | None = None
        self._wake = asyncio.Event()
        self._pump: asyncio.Task | None = None
        self.ended = False
        self.created = time.monotonic()

    # -------------------------------------------------------------- delivery
    async def deliver(self, ev: dict) -> tuple[int, dict]:
        seq = ev["seq"]
        fp = fingerprint(ev)
        if seq in self.responses:
            status, body, first_fp = self.responses[seq]
            if fp != first_fp:
                return 409, {"error": "PAYLOAD_MISMATCH"}
            return status, body
        if seq in self.pending:
            p = self.pending[seq]
            if fp != p.fp:
                return 409, {"error": "PAYLOAD_MISMATCH"}
            return await asyncio.shield(p.fut)
        if seq < self.next_seq:
            return 409, {"error": "STALE_SEQ"}
        fut = asyncio.get_running_loop().create_future()
        self.pending[seq] = Pending(ev, fp, time.monotonic(), fut)
        if ev["type"] == "RULES_UPDATE":
            # Start translating right away, even if it arrived early.
            ev["_compile"] = asyncio.ensure_future(compile_ruleset(ev["rules"]))
        self._ensure_pump()
        self._wake.set()
        return await asyncio.shield(fut)

    def _ensure_pump(self) -> None:
        if self._pump is None or self._pump.done():
            self._pump = asyncio.ensure_future(self._run_pump())

    async def _run_pump(self) -> None:
        while self.pending:
            if self.next_seq in self.pending:
                p = self.pending.pop(self.next_seq)
                try:
                    status, body = await self._process(p.ev)
                except Exception:  # never wedge a night on a bug
                    log.exception("processing failed for %s seq %s", self.sid, p.ev.get("seq"))
                    status, body = 200, dict(ACK)
                self.responses[p.ev["seq"]] = (status, body, p.fp)
                self.next_seq += 1
                if not p.fut.done():
                    p.fut.set_result((status, body))
                continue
            # Gap: wait for the missing seq, at most gap_timeout after the
            # earliest buffered arrival, then give it up.
            deadline = min(p.arrived for p in self.pending.values()) + self.gap_s
            now = time.monotonic()
            if now >= deadline:
                skip_to = min(self.pending)
                log.info("session %s: giving up seqs %d..%d", self.sid, self.next_seq, skip_to - 1)
                self.next_seq = skip_to
                continue
            self._wake.clear()
            try:
                await asyncio.wait_for(self._wake.wait(), timeout=deadline - now)
            except asyncio.TimeoutError:
                pass

    # -------------------------------------------------------------- pipeline
    async def _live_ruleset(self) -> Ruleset | None:
        if self.ruleset_task is not None:
            try:
                self.ruleset = await asyncio.wait_for(asyncio.shield(self.ruleset_task), RULES_WAIT_S)
            except Exception as e:
                log.error("session %s: ruleset unavailable (%s); keeping previous", self.sid, e)
                if self.ruleset_task.done():
                    self.ruleset_task = None
                return self.ruleset
            self.ruleset_task = None
        return self.ruleset

    async def _process(self, ev: dict) -> tuple[int, dict]:
        etype = ev["type"]
        seq = ev["seq"]
        t = parse_ts(ev["ts"])
        if etype == "SESSION_START":
            self.ruleset_task = asyncio.ensure_future(compile_ruleset(ev["config"]["rules"]))
            return 200, dict(ACK)
        if etype == "RULES_UPDATE":
            task = ev.pop("_compile", None) or asyncio.ensure_future(compile_ruleset(ev["rules"]))
            self.ruleset_task = task
            return 200, dict(ACK)
        if etype == "SESSION_END":
            self.ended = True
            self._record(ev, t)
            return 200, dict(ACK)
        if etype == "ANALYST_VERDICT":
            self._verdict(ev)
            self._record(ev, t)
            return 200, dict(ACK)
        if etype not in MONEY:
            self._record(ev, t)
            return 200, dict(ACK)

        acct = ev["account_id"]
        amount = ev["amount"]
        if etype in MONEY_IN:
            self.available[acct] = self.available.get(acct, 0) + amount
            self._record(ev, t)
            return 200, self._money_body("APPROVE", ["NONE"], [], [], acct, None,
                                         f"APPROVE: money in, {amount} credited.")
        # ---- money out
        before = self.available.get(acct, 0)
        if acct in self.frozen:
            self._record(ev, t)
            return 200, self._money_body("DECLINE", ["ACCOUNT_FROZEN"], [], [], acct, None,
                                         "DECLINE: the source account is frozen.")
        if before < amount:
            self._record(ev, t)
            return 200, self._money_body("DECLINE", ["INSUFFICIENT_FUNDS"], [], [], acct, None,
                                         f"DECLINE: available balance {before} is lower than {amount}.")
        rs = await self._live_ruleset()
        dhaka = datetime.fromtimestamp(t, DHAKA)
        ctx = FactContext(ev, t, dhaka, self.history, before, self.fraud_payees)
        res = run_engine(rs, ctx, self.default)
        decision, reasons = res.decision, list(res.reason_codes)
        matched_ids = [r.id for r in res.matched]
        if decision == "HOLD":
            hour_key = dhaka.strftime("%Y-%m-%dT%H")
            used = self.hold_used.get(hour_key, 0)
            if used >= self.hold_capacity:
                decision, reasons = "APPROVE", ["HOLD_CAPACITY_EXCEEDED"]
            else:
                self.hold_used[hour_key] = used + 1
        actions = []
        if decision == "DECLINE" and any(r.decision == "DECLINE" and r.freeze for r in res.matched):
            actions = [{"type": "FREEZE", "account_id": acct}]
        # apply
        internal_to = None
        if etype == "TRANSFER" and ev.get("rail") == "INTERNAL":
            internal_to = (ev.get("counterparty") or {}).get("account_id")
        if decision == "APPROVE":
            self.available[acct] = before - amount
            if internal_to in self.available:
                self.available[internal_to] += amount
        elif decision == "HOLD":
            self.available[acct] = before - amount
            self.holds[seq] = Hold(acct, amount, internal_to)
        if actions:
            self.frozen.add(acct)
        self._record(ev, t)
        expl = self._explain(decision, reasons, res, rs)
        return 200, self._money_body(decision, reasons, matched_ids, actions, acct, res.facts, expl)

    def _money_body(self, decision, reasons, matched, actions, acct, facts, expl) -> dict:
        body = {"decision": decision, "reason_codes": reasons, "matched_rules": matched,
                "actions": actions, "balance_after": self.available.get(acct, 0)}
        if facts is not None:
            body["facts"] = facts
        body["explanation"] = expl
        return body

    @staticmethod
    def _explain(decision, reasons, res, rs) -> str:
        facts = ", ".join(f"{k}={json.dumps(v)}" for k, v in res.facts.items())
        if res.matched:
            who = ", ".join(r.id for r in res.matched)
            head = f"{decision} by {who} ({', '.join(reasons)})"
        else:
            head = f"{decision} by default of ruleset {rs.version if rs else '-'} ({', '.join(reasons)})"
        return head + (f"; facts: {facts}." if facts else ".")

    def _record(self, ev: dict, t: int) -> None:
        clean = {k: v for k, v in ev.items() if not k.startswith("_")}
        rec = Rec(ev["seq"], clean, t)
        self.history.append(rec)
        self.by_seq[ev["seq"]] = rec

    def _verdict(self, ev: dict) -> None:
        ref = ev["ref_seq"]
        rec = self.by_seq.get(ref)
        if rec is None:
            return  # never processed, given up, or in the future
        hold = self.holds.get(ref)
        if hold is not None and hold.open:
            hold.open = False
            if ev["verdict"] == "FRAUD":
                self.available[hold.account_id] = self.available.get(hold.account_id, 0) + hold.amount
            elif hold.internal_to in self.available:
                self.available[hold.internal_to] += hold.amount
        if ev["verdict"] == "FRAUD" and rec.type == "TRANSFER":
            payee = (rec.ev.get("counterparty") or {}).get("account_id")
            if payee is not None:
                self.fraud_payees.add(payee)


class Store:
    """All sessions of the service, isolated by session_id."""

    def __init__(self) -> None:
        self.sessions: dict[str, Session] = {}
        self.start_fp: dict[str, str] = {}

    async def handle(self, ev: dict) -> tuple[int, dict]:
        sid = ev["session_id"]
        sess = self.sessions.get(sid)
        if ev["type"] == "SESSION_START":
            if sess is None:
                sess = Session(sid, ev)
                self.sessions[sid] = sess
                self._gc()
            return await sess.deliver(ev)
        if sess is None:
            return 400, {"error": "UNKNOWN_SESSION"}
        if ev["type"] in MONEY:
            if ev["account_id"] not in sess.available:
                return 400, {"error": "UNKNOWN_ACCOUNT"}
            if ev["type"] == "TRANSFER" and ev.get("rail") == "INTERNAL":
                if ev["counterparty"].get("account_id") not in sess.available:
                    return 400, {"error": "UNKNOWN_ACCOUNT"}
        return await sess.deliver(ev)

    def _gc(self, max_sessions: int = 5000) -> None:
        if len(self.sessions) <= max_sessions:
            return
        for sid, _ in sorted(self.sessions.items(), key=lambda kv: kv[1].created)[: len(self.sessions) - max_sessions]:
            del self.sessions[sid]
