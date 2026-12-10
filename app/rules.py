"""Compiled-rule representation and the exact evaluator (Rule Language §1.2-1.4)."""
from __future__ import annotations

import unicodedata
from dataclasses import dataclass, field
from typing import Any

from .features import MISSING, FactContext, typed_key
from .keywords import ECHO_FACTS


@dataclass
class CompiledRule:
    id: str
    priority: int
    enabled: bool
    when: dict
    decision: str
    reason: str
    freeze: bool
    stop: bool
    text: str = ""


@dataclass
class Ruleset:
    version: str
    default_decision: str
    default_reason: str
    rules: list[CompiledRule] = field(default_factory=list)  # evaluation order
    failed_rule_ids: list[str] = field(default_factory=list)

    def enabled_rules(self) -> list[CompiledRule]:
        return [r for r in self.rules if r.enabled]

    def echo_fact_names(self) -> list[str]:
        """Built-in facts and features read by enabled rules, first-seen order."""
        out: list[str] = []
        for r in self.enabled_rules():
            for f in iter_facts(r.when):
                if f in ECHO_FACTS and f not in out:
                    out.append(f)
        return out


def iter_facts(cond: Any):
    if not isinstance(cond, dict):
        return
    if "fact" in cond:
        yield cond["fact"]
    for k in ("all", "any"):
        for c in cond.get(k, []) or []:
            yield from iter_facts(c)
    if "not" in cond:
        yield from iter_facts(cond["not"])


def _num(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def _same_type(a: Any, b: Any) -> bool:
    if isinstance(a, bool) or isinstance(b, bool):
        return isinstance(a, bool) and isinstance(b, bool)
    if _num(a) or _num(b):
        return _num(a) and _num(b)
    if isinstance(a, str) or isinstance(b, str):
        return isinstance(a, str) and isinstance(b, str)
    return False  # objects / arrays / null are never comparable


def _norm(s: str) -> str:
    return unicodedata.normalize("NFC", s).lower()


def eval_leaf(op: str, fact: Any, value: Any) -> bool:
    if op == "is_missing":
        return fact is MISSING
    if fact is MISSING:
        return False
    if op in ("eq", "neq"):
        if not _same_type(fact, value):
            return False
        return (fact == value) if op == "eq" else (fact != value)
    if op in ("gt", "gte", "lt", "lte"):
        if not (_num(fact) and _num(value)):
            return False
        return {"gt": fact > value, "gte": fact >= value,
                "lt": fact < value, "lte": fact <= value}[op]
    if op in ("in", "not_in"):
        if not isinstance(value, list) or isinstance(fact, (dict, list)):
            return False
        fk = typed_key(fact)
        hit = any(not isinstance(x, (dict, list)) and x is not None and typed_key(x) == fk for x in value)
        return hit if op == "in" else not hit
    if op == "contains_any":
        if not isinstance(value, list) or not isinstance(fact, str):
            return False
        nf = _norm(fact)
        return any(isinstance(x, str) and _norm(x) in nf for x in value)
    return False


def eval_cond(cond: Any, ctx: FactContext) -> bool:
    if not isinstance(cond, dict):
        return False
    if "all" in cond:
        return all(eval_cond(c, ctx) for c in cond["all"] or [])
    if "any" in cond:
        return any(eval_cond(c, ctx) for c in cond["any"] or [])
    if "not" in cond:
        return not eval_cond(cond["not"], ctx)
    if "fact" in cond:
        return eval_leaf(cond.get("op"), ctx.get(cond["fact"]), cond.get("value"))
    return False


SEVERITY = {"APPROVE": 0, "HOLD": 1, "DECLINE": 2}


@dataclass
class EngineResult:
    decision: str
    reason_codes: list[str]
    matched: list[CompiledRule]
    facts: dict[str, Any]


def run_engine(rs: Ruleset | None, ctx: FactContext, default: tuple[str, str]) -> EngineResult:
    """Evaluate in priority order. The strictest matched decision wins (DECLINE > HOLD > APPROVE);
    reason_codes come only from matched rules with that winning decision."""
    if rs is None:
        return EngineResult(default[0], [default[1]], [], {})
    facts = {}
    for name in rs.echo_fact_names():
        v = ctx.get(name)
        facts[name] = None if v is MISSING else v
    matched: list[CompiledRule] = []
    for r in rs.enabled_rules():
        if eval_cond(r.when, ctx):
            matched.append(r)
            if r.stop:
                break
    if not matched:
        return EngineResult(rs.default_decision, [rs.default_reason], [], facts)
    decision = max((r.decision for r in matched), key=lambda d: SEVERITY[d])
    reasons: list[str] = []
    for r in matched:  # only rules whose decision is the winning one
        if r.decision == decision and r.reason != "NONE" and r.reason not in reasons:
            reasons.append(r.reason)
    return EngineResult(decision, reasons or ["NONE"], matched, facts)
