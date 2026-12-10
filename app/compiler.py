"""Turns the desk's spoken English rules into exact compiled rules.

Strategy (accuracy first, then latency):
  1. Exact-text cache (memory + JSON file on disk, seeded with known rules).
  2. The outcome (decision / reason / freeze / stop) is read deterministically:
     the desk always uses fixed words for it (Rule Language §1.7).
  3. The condition is translated by Claude, with the full keyword table and the
     desk's conventions in a cached system prompt.
  4. Every LLM answer is validated structurally and cross-checked against the
     text (numbers, quoted strings, keywords). On a mismatch the model is asked
     again with the problems listed; the best answer is kept.
  5. Rules are compiled in parallel; a ruleset never blocks its own ACK.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time
from pathlib import Path
from typing import Any

from .keywords import (BUILTIN_FACTS, DECISIONS, ENUM_VALUES, EVENT_FIELDS, EVENT_TYPES,
                       FEATURES, KNOWN_FACTS, OPERATORS, RULE_REASONS)
from .rules import CompiledRule, Ruleset

log = logging.getLogger("nightwatch.compiler")

MODEL = os.getenv("NW_MODEL", "claude-opus-5-5")
EFFORT = os.getenv("NW_EFFORT", "low")
# "gemini" or "anthropic". Defaults to gemini whenever a Gemini key is configured.
PROVIDER = os.getenv("NW_PROVIDER") or ("gemini" if os.getenv("GEMINI_API_KEY") else "anthropic")
# Free-tier quota is per model (about 5 requests/minute), so several models are
# rotated: a model that answers 429/503/404 is benched and the next one is tried.
GEMINI_MODELS = [m.strip() for m in os.getenv(
    "NW_GEMINI_MODELS",
    "gemini-3.5-flash,gemini-3.8-flash,gemini-3-flash-preview,gemini-3.5-flash-lite,gemini-3.1-flash-lite,gemini-flash-lite-latest",
).split(",") if m.strip()]
GEMINI_THINKING = os.getenv("NW_GEMINI_THINKING", "low")  # off | low | high
GEMINI_URL = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
COMPILE_BUDGET_S = float(os.getenv("NW_COMPILE_BUDGET_S", "6.5"))
CACHE_PATH = Path(os.getenv("NW_RULE_CACHE", Path(__file__).resolve().parent.parent / "data" / "rule_cache.json"))
SEED_PATH = Path(__file__).resolve().parent.parent / "data" / "seed_rules.json"


# ------------------------------------------------------------------ text utils
def normalize_text(text: str) -> str:
    return (text.replace("’", "'").replace("‘", "'")
            .replace("“", '"').replace("”", '"'))


QUOTED_RE = re.compile(r'"([^"]*)"')


def quoted_strings(text: str) -> list[str]:
    return QUOTED_RE.findall(normalize_text(text))


def unquoted(text: str) -> str:
    return QUOTED_RE.sub(" ", normalize_text(text))


NUM_RE = re.compile(r"(?<![\w.])-?\d+(?![\w])")


def text_numbers(text: str) -> set[int]:
    return {int(n) for n in NUM_RE.findall(unquoted(text))}


# ------------------------------------------------------------------ outcome
_REASON_PATTERNS = [
    ("ACCOUNT_TAKEOVER", r"account[\s-]+takeover"),
    ("MULE_ACTIVITY", r"mule[\s-]+activity"),
    ("SOCIAL_ENGINEERING_SCAM", r"social[\s-]+engineering[\s-]+scam"),
    ("CARD_TESTING", r"card[\s-]+testing"),
    ("DORMANT_REACTIVATION", r"dormant[\s-]+reactivation"),
    ("NONE", r"no[\s-]+fraud[\s-]+reason"),
]
_DECISION_PATTERNS = [
    ("APPROVE", r"\bapprov(?:e|ed|es|ing|al)\b"),
    ("HOLD", r"\b(?:hold|holds|holding|held)\b"),
    ("DECLINE", r"\bdeclin(?:e|ed|es|ing)\b"),
]


def parse_outcome(text: str) -> dict[str, Any]:
    """Deterministically read the outcome words. Values are None when unclear."""
    t = unquoted(text).lower()
    out: dict[str, Any] = {}
    dec = [d for d, p in _DECISION_PATTERNS if re.search(p, t)]
    out["decision"] = dec[0] if len(dec) == 1 else None
    rea = [r for r, p in _REASON_PATTERNS if re.search(p, t)]
    out["reason"] = rea[0] if len(rea) == 1 else None
    out["freeze"] = bool(re.search(r"\bfreez", t))
    stop = bool(re.search(r"(?:don'?t|do not|never|no)\s+(?:\w+\s+){0,3}(?:check|evaluat)\w*\s+(?:\w+\s+){0,2}(?:further|more|other|later|remaining)\s+rules?", t)) \
        or bool(re.search(r"further rules", t))
    cont = bool(re.search(r"keep\s+checking|checking\s+the\s+rest|keep\s+evaluating", t))
    out["stop"] = True if stop and not cont else False if cont and not stop else None
    return out


# ------------------------------------------------------------------ validation
def _validate_cond(c: Any, problems: list[str], depth: int = 0) -> None:
    if depth > 8:
        problems.append("nesting too deep")
        return
    if not isinstance(c, dict):
        problems.append(f"condition is not an object: {c!r}")
        return
    keys = set(c)
    if keys == {"all"} or keys == {"any"}:
        lst = c[next(iter(keys))]
        if not isinstance(lst, list):
            problems.append("all/any must hold a list")
            return
        for x in lst:
            _validate_cond(x, problems, depth + 1)
    elif keys == {"not"}:
        _validate_cond(c["not"], problems, depth + 1)
    elif "fact" in keys and "op" in keys and keys <= {"fact", "op", "value"}:
        f, op, v = c["fact"], c["op"], c.get("value")
        if not isinstance(f, str):
            problems.append(f"fact must be a string: {f!r}")
        if op not in OPERATORS:
            problems.append(f"unknown operator {op!r}")
        elif op in ("in", "not_in", "contains_any") and not isinstance(v, list):
            problems.append(f"{op} needs an array value")
        elif op in ("gt", "gte", "lt", "lte") and (not isinstance(v, int) or isinstance(v, bool)):
            problems.append(f"{op} needs an integer value")
        elif op != "is_missing" and "value" not in c:
            problems.append(f"leaf {f} {op} has no value")
    else:
        problems.append(f"bad condition keys {sorted(keys)}")


def _leaves(c: Any):
    if isinstance(c, dict):
        if "fact" in c:
            yield c
        for k in ("all", "any"):
            for x in c.get(k, []) or []:
                yield from _leaves(x)
        if "not" in c:
            yield from _leaves(c["not"])


def _scalars(v: Any):
    if isinstance(v, list):
        for x in v:
            yield from _scalars(x)
    else:
        yield v


def cross_check(text: str, when: Any) -> list[str]:
    """Problems that show the condition does not say exactly what the text says."""
    problems: list[str] = []
    _validate_cond(when, problems)
    if problems:
        return problems
    tnums = text_numbers(text)
    tstrs = quoted_strings(text)
    used_nums: set[int] = set()
    used_strs: list[str] = []
    for leaf in _leaves(when):
        f = leaf["fact"]
        if f.startswith("event.") and f not in EVENT_FIELDS:
            problems.append(f"{f} is not an event field of the keyword table")
        m = re.search(r"_(\d+)m(?:_inc)?$", f)
        if m:
            used_nums.add(int(m.group(1)))
        if f == "f.dev_big_60m":
            used_nums.add(10000)
        if f == "f.small_card_10m":
            used_nums.add(100)
        if leaf["op"] == "is_missing":
            continue
        for s in _scalars(leaf.get("value")):
            if isinstance(s, bool) or s is None:
                continue
            if isinstance(s, (int, float)):
                used_nums.add(int(s))
                if int(s) not in tnums:
                    problems.append(f"number {s} does not appear in the text")
            elif isinstance(s, str):
                used_strs.append(s)
                used_nums.update(int(d) for d in re.findall(r"\d+", s))
                if s not in tstrs and s not in ENUM_VALUES:
                    problems.append(f'string "{s}" is not a quoted value or a published enum value in the text')
    for n in tnums - used_nums:
        problems.append(f"the number {n} in the text is not used by the condition")
    for s in tstrs:
        if s not in used_strs:
            problems.append(f'the quoted value "{s}" in the text is not used by the condition')
    return problems


# ------------------------------------------------------------------ prompt
def _build_system_prompt() -> str:
    feats = "\n".join(f"- {f.name}: {f.desc}" for f in FEATURES.values())
    builtins = "\n".join(f"- {k}: {v}" for k, v in BUILTIN_FACTS.items())
    fields = "\n".join(f"- {k}: {v}" for k, v in EVENT_FIELDS.items())
    etypes = "\n".join(f"- {k}: {v}" for k, v in EVENT_TYPES.items())
    return f"""You translate one fraud rule of Byte City Bank, spoken in English by the risk desk, into its exact CONDITION in a small JSON rule language. You output JSON only.

# The rule language
condition := {{"fact": KEYWORD, "op": OPERATOR, "value": VALUE}}
           | {{"all": [condition, ...]}}   (every child true; empty all is true)
           | {{"any": [condition, ...]}}   (at least one child true; empty any is false)
           | {{"not": condition}}

Operators:
- eq / neq: equal / not equal; value has the same JSON type as the fact. Strings exact (case-sensitive).
- gt / gte / lt / lte: integer comparison.
- in / not_in: value is an array; fact equals one / none of the elements.
- contains_any: value is an array of strings; case-insensitive substring match.
- is_missing: the fact is missing or null; value is ignored (use null).
Every leaf except is_missing is FALSE when the fact is missing - including neq and not_in. A surrounding "not" turns that false into true. Therefore "is not equal to"/"is something other than" is neq, while "it is not the case that ..." is a {{"not": ...}} around the whole group it covers. Never swap them.

# How the desk speaks (always)
- Names: never a code name. Each fact is described by its meaning with enough detail that exactly one keyword fits. Outgoing payments are always said with their four kinds (transfers, MFS cash-outs, card payments or bill payments).
- Numbers: in digits, exactly as in the rule. "Taka" or "minutes" may follow.
- Open text values (memo words, names, places, merchant/biller categories, reset methods): in double quotes, exactly. Keep them byte-for-byte (case, spacing, Bangla).
- Published enum values (rails, segments, age bands, entry modes, verdicts, event types) may be said in plain words that fit exactly one value: "sent by RTGS" -> event.rail eq "RTGS"; "elderly customers" -> event.customer.segment eq "ELDERLY"; "aged 60 or more" -> event.customer.age_band eq "60+"; "an expat family customer" -> "EXPAT_FAMILY"; "online" card use -> event.entry_mode eq "ONLINE"; "it's a transfer" -> event.type eq "TRANSFER".
- Types: booleans are true/false; null is null. When a value's type differs from the fact's, the type is named: "the number 1" -> 1 (a number, even if the fact is boolean), "the string \\"7000\\"" -> "7000" (a string). Keep that type exactly; such leaves simply never match.
- Boundaries: gte = "X or more", "at least X"; lte = "X or less", "no more than X"; gt = "more than X"; lt = "less than X".
- "X minutes ago or less" about a past event = minutes-since feature lte X. "within the last X minutes" is never used.
- Not and missing: neq = "is not equal to", "is something other than". not = "it is not the case that ...", said once over the whole group it covers. is_missing = "is missing or null".
- Lists: "is one of" -> in, "is none of" -> not_in (also for one element: "is none of these: \\"BD\\"" -> not_in ["BD"]). "contains any of these, ignoring case: ..." -> contains_any. An empty list or group is said with what it gives ("one of an empty list of values, which is never true" -> in []; "all of an empty list of conditions, which is always true" -> {{"all": []}}; "any of an empty list..." -> {{"any": []}}).
- Grouping: nested all/any are said as "both ... and ...", "either ... or ...", "all of these: ...", "any one of these: ...", or a spoken list ("three things: ..."). "on top of both of those, either A or B" means the either-group is ANDed with the previous conditions.
- Every part of the condition is said, and nothing else. Do not add or drop conditions.
- The outcome is NOT part of the condition. It is always said with these words: decision "approve it" / "hold it" / "decline it"; reason "as an account takeover" ACCOUNT_TAKEOVER, "as mule activity" MULE_ACTIVITY, "as a social engineering scam" SOCIAL_ENGINEERING_SCAM, "as card testing" CARD_TESTING, "as a dormant reactivation" DORMANT_REACTIVATION, "with no fraud reason" NONE; "freeze the account" freeze=true (otherwise false); "don't check any further rules" stop=true, "keep checking the rest" stop=false.

# Picking the keyword
A fact is one of three kinds:
1. event.<path>: a field of the CURRENT event. Only these exist:
{fields}
2. Built-in facts:
{builtins}
3. Features (computed from the night's history). Window boundaries: "in the N minutes before this event". Pay attention to whether the CURRENT event also counts ("including this one", "counting this one too") or not, which windows exist, the key (same account / customer / card / device / payee account), and count vs. distinct vs. sum vs. max vs. latest:
{feats}

Event types (for event.type and for describing features):
{etypes}

If the text mentions something the table does not define (a risk score, a window that does not exist such as failed logins in 50 minutes, a field not listed), still write a leaf for it with an invented fact name starting with "undefined." (e.g. "undefined.risk_score"); it will read as missing. Never substitute a near-match keyword.
Important distinctions:
- "minutes since the customer's SIM was swapped" / "SIM swapped N minutes ago or less" -> f.mins_since_sim_swap.
- "a transfer to a payee they have never paid before" -> {{"fact":"counterparty.is_new","op":"eq","value":true}}. (It already implies a transfer; do not add an event.type leaf unless the text separately says the event type.)
- "the account has sent N or more outgoing payments ... in the 10 minutes before this one" -> f.out_count_10m gte N; 60 minutes -> f.out_cnt_60m.
- failed logins in 25 minutes -> f.failed_25m; in 20/30/45/60 minutes -> f.failed_logins_{{N}}m.
- distinct senders to the same payee: 15 min (incl. current) f.senders_15m; 30 min (incl.) f.cp_senders_30m; 60 min incl. current f.senders_to_cp_60m; 60 min excluding current f.payers_60m.
- outgoing sum 30 minutes: excluding current f.out_sum_30m; including this one f.out_sum_30m_inc.
- largest card payment of the same card: 30 min excl. f.card_max_30m; 120 min incl. f.card_max_120m.
- "the amount" -> event.amount. "the available balance / what the customer could still spend" -> account.balance.

# Output
Return ONLY a JSON object: {{"when": <condition>, "decision": "APPROVE"|"HOLD"|"DECLINE", "reason": <reason code>, "freeze": true|false, "stop": true|false}}. No prose, no code fences.

# Examples
Text: "If the customer's SIM was swapped 60 minutes ago or less, and it's a transfer to a payee they have never paid before, and on top of both of those either the amount is 50000 Taka or more or the account has already sent 1 or more outgoing payments (transfers, MFS cash-outs, card payments or bill payments) in the 10 minutes before this one, then decline it as an account takeover, freeze the account, and don't check any further rules."
Output: {{"when": {{"all": [{{"fact": "f.mins_since_sim_swap", "op": "lte", "value": 60}}, {{"fact": "counterparty.is_new", "op": "eq", "value": true}}, {{"any": [{{"fact": "event.amount", "op": "gte", "value": 50000}}, {{"fact": "f.out_count_10m", "op": "gte", "value": 1}}]}}]}}, "decision": "DECLINE", "reason": "ACCOUNT_TAKEOVER", "freeze": true, "stop": true}}

Text: "If the customer has failed to log in 2 or more times in the 45 minutes before this event, and their SIM was swapped 60 minutes ago or less, hold it for the analysts as an account takeover, and keep checking the rest."
Output: {{"when": {{"all": [{{"fact": "f.failed_logins_45m", "op": "gte", "value": 2}}, {{"fact": "f.mins_since_sim_swap", "op": "lte", "value": 60}}]}}, "decision": "HOLD", "reason": "ACCOUNT_TAKEOVER", "freeze": false, "stop": false}}

Text: "Approve it with no fraud reason and keep checking the rest when it is not the case that both the memo contains any of these, ignoring case: \\"gift\\", \\"lottery\\" and the payee's bank is something other than \\"Eastern Bank\\"."
Output: {{"when": {{"not": {{"all": [{{"fact": "event.memo", "op": "contains_any", "value": ["gift", "lottery"]}}, {{"fact": "event.counterparty.bank", "op": "neq", "value": "Eastern Bank"}}]}}}}, "decision": "APPROVE", "reason": "NONE", "freeze": false, "stop": false}}
"""


SYSTEM_PROMPT = _build_system_prompt()


# ------------------------------------------------------------------ cache
class RuleCache:
    def __init__(self) -> None:
        self.mem: dict[str, dict] = {}
        paths = (CACHE_PATH,) if os.getenv("NW_NO_SEED") else (SEED_PATH, CACHE_PATH)
        for p in paths:
            try:
                self.mem.update(json.loads(p.read_text()))
            except FileNotFoundError:
                pass
            except Exception as e:  # corrupted cache must never take the service down
                log.warning("cannot read %s: %s", p, e)

    def get(self, text: str) -> dict | None:
        return self.mem.get(text)

    def put(self, text: str, compiled: dict) -> None:
        self.mem[text] = compiled
        try:
            CACHE_PATH.parent.mkdir(parents=True, exist_ok=True)
            tmp = CACHE_PATH.with_suffix(".tmp")
            tmp.write_text(json.dumps(self.mem, ensure_ascii=False, indent=1))
            tmp.replace(CACHE_PATH)
        except Exception as e:
            log.warning("cannot persist rule cache: %s", e)


CACHE = RuleCache()
_inflight: dict[str, asyncio.Future] = {}


# ------------------------------------------------------------------ LLM
_client = None


def _get_client():
    global _client
    if _client is None:
        import anthropic
        _client = anthropic.AsyncAnthropic(max_retries=1)
    return _client


def _extract_json(text: str) -> Any:
    text = text.strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text)
    start = text.find("{")
    if start < 0:
        raise ValueError("no JSON object in answer")
    obj, _ = json.JSONDecoder().raw_decode(text[start:])
    return obj


_http = None


def _thinking_config(model: str) -> dict | None:
    if model.startswith("gemini-2.5"):
        # 2.5 models take a token budget; flash may switch thinking off, pro may not.
        if GEMINI_THINKING == "off":
            return {"thinkingBudget": 0 if "flash" in model else 128}
        return {"thinkingBudget": 1024 if GEMINI_THINKING == "low" else -1}
    if model.startswith("gemini-") and GEMINI_THINKING != "off":
        return {"thinkingLevel": GEMINI_THINKING}
    return None


_bench: dict[str, float] = {}  # model -> monotonic time until which it is skipped


def _retry_delay(text: str) -> float:
    m = re.search(r'"retryDelay":\s*"(\d+(?:\.\d+)?)s"', text)
    return float(m.group(1)) if m else 20.0


async def _gemini_once(model: str, messages: list[dict], timeout: float) -> str:
    global _http
    if _http is None:
        import httpx
        _http = httpx.AsyncClient()
    gen: dict[str, Any] = {"temperature": 0, "responseMimeType": "application/json", "maxOutputTokens": 4000}
    tc = _thinking_config(model)
    if tc:
        gen["thinkingConfig"] = tc
    body = {
        "systemInstruction": {"parts": [{"text": SYSTEM_PROMPT}]},
        "contents": [{"role": "model" if m["role"] == "assistant" else "user",
                      "parts": [{"text": m["content"]}]} for m in messages],
        "generationConfig": gen,
    }
    r = await _http.post(GEMINI_URL.format(model=model), json=body, timeout=timeout,
                         headers={"x-goog-api-key": os.environ["GEMINI_API_KEY"]})
    if r.status_code in (404, 429, 503):
        _bench[model] = time.monotonic() + (3600.0 if r.status_code == 404 else
                                            _retry_delay(r.text) if r.status_code == 429 else 10.0)
        raise _Busy(f"{model} HTTP {r.status_code}")
    if r.status_code != 200:
        raise RuntimeError(f"{model} HTTP {r.status_code}: {r.text[:200]!r}")
    data = r.json()
    cands = data.get("candidates") or []
    if not cands:
        raise RuntimeError(f"{model} returned no candidates: {str(data)[:200]}")
    parts = (cands[0].get("content") or {}).get("parts") or []
    return "".join(p.get("text", "") for p in parts if not p.get("thought"))


class _Busy(RuntimeError):
    pass


async def _ask_gemini(messages: list[dict], timeout: float) -> str:
    deadline = time.monotonic() + timeout
    now = time.monotonic()
    order = [m for m in GEMINI_MODELS if _bench.get(m, 0) <= now] or \
        sorted(GEMINI_MODELS, key=lambda m: _bench.get(m, 0))[:1]
    last: Exception | None = None
    for model in order:
        remaining = deadline - time.monotonic()
        if remaining < 0.5:
            break
        try:
            return await _gemini_once(model, messages, remaining)
        except _Busy as e:
            last = e
            log.info("gemini busy, trying next model: %s", e)
    raise RuntimeError(f"no Gemini model available: {last}")


async def _ask_llm(messages: list[dict], timeout: float) -> str:
    if PROVIDER == "gemini":
        return await _ask_gemini(messages, timeout)
    client = _get_client()
    resp = await client.beta.messages.create(
        model=MODEL,
        max_tokens=4000,
        system=[{"type": "text", "text": SYSTEM_PROMPT, "cache_control": {"type": "ephemeral"}}],
        messages=messages,
        output_config={"effort": EFFORT},
        betas=["server-side-fallback-2026-07-01"],
        fallbacks="default",
        timeout=timeout,
    )
    if resp.stop_reason == "refusal":
        raise RuntimeError("model refused")
    return "".join(b.text for b in resp.content if getattr(b, "type", "") == "text")


async def _llm_condition(text: str, deadline: float) -> tuple[dict, dict]:
    """Ask Claude for (condition, full answer), self-correcting on a failed cross-check."""
    messages = [{"role": "user", "content": f"Text: {json.dumps(text, ensure_ascii=False)}\nOutput:"}]
    best: tuple[int, dict] | None = None
    for attempt in range(3):
        remaining = deadline - time.monotonic()
        if remaining < 0.8:
            break
        try:
            answer = await _ask_llm(messages, timeout=remaining)
            obj = _extract_json(answer)
            if not isinstance(obj, dict) or "when" not in obj:
                raise ValueError("answer has no 'when'")
            when = obj["when"]
            problems = cross_check(text, when)
        except Exception as e:  # network, refusal, bad JSON
            log.warning("LLM compile attempt %d failed: %s", attempt, e)
            continue
        if not problems:
            return when, obj
        log.info("cross-check problems for %r: %s", text[:60], problems)
        if not any("bad condition" in p or "not an object" in p or "operator" in p for p in problems):
            if best is None or len(problems) < best[0]:
                best = (len(problems), (when, obj))
        messages = messages + [
            {"role": "assistant", "content": json.dumps(obj, ensure_ascii=False)},
            {"role": "user", "content": "Re-read the text. These checks failed:\n- " + "\n- ".join(problems)
             + "\nIf a check is wrong because the text really says so, keep your answer. Return the corrected JSON only."},
        ]
    if best is not None:
        return best[1]
    raise RuntimeError("could not compile rule text")


async def compile_text(text: str, deadline: float) -> dict:
    """Compiled {when, decision, reason, freeze, stop} for one rule text (cached)."""
    hit = CACHE.get(text)
    if hit is not None:
        return hit
    if text in _inflight:
        return await asyncio.shield(_inflight[text])
    fut: asyncio.Future = asyncio.get_running_loop().create_future()
    _inflight[text] = fut
    try:
        outcome = parse_outcome(text)
        when, llm = await _llm_condition(text, deadline)

        def pick(key: str, allowed, default):
            if outcome.get(key) is not None:
                return outcome[key]
            v = llm.get(key)
            return v if v in allowed else default

        decision = pick("decision", DECISIONS, "APPROVE")
        compiled = {
            "when": when,
            "decision": decision,
            "reason": pick("reason", RULE_REASONS, "NONE"),
            "freeze": bool(outcome["freeze"]) and decision == "DECLINE",
            "stop": pick("stop", (True, False), False),
        }
        if outcome["decision"] is None or outcome["reason"] is None or outcome["stop"] is None:
            log.warning("ambiguous outcome words in %r: %s", text[:80], outcome)
        CACHE.put(text, compiled)
        fut.set_result(compiled)
        return compiled
    except BaseException as e:
        fut.set_exception(e)
        fut.exception()  # mark retrieved
        raise
    finally:
        _inflight.pop(text, None)


async def compile_ruleset(raw: dict, budget_s: float = COMPILE_BUDGET_S) -> Ruleset:
    """Compile a whole ruleset; rules that cannot be compiled in time are dropped."""
    deadline = time.monotonic() + budget_s
    default = raw.get("default") or {}
    rules_raw = sorted(raw.get("rules") or [], key=lambda r: (r.get("priority", 0), str(r.get("id", ""))))
    rs = Ruleset(version=str(raw.get("version", "")),
                 default_decision=default.get("decision", "APPROVE"),
                 default_reason=default.get("reason", "NONE"))

    async def one(r: dict):
        if not r.get("enabled", True):
            return None  # disabled rules are skipped completely: no need to compile
        return await compile_text(r.get("text", ""), deadline)

    results = await asyncio.gather(*(one(r) for r in rules_raw), return_exceptions=True)
    for r, res in zip(rules_raw, results):
        if not r.get("enabled", True):
            continue
        if isinstance(res, BaseException) or res is None:
            log.error("rule %s dropped: %s", r.get("id"), res)
            rs.failed_rule_ids.append(str(r.get("id")))
            continue
        rs.rules.append(CompiledRule(
            id=str(r["id"]), priority=int(r.get("priority", 0)), enabled=True,
            when=res["when"], decision=res["decision"], reason=res["reason"],
            freeze=res["freeze"], stop=res["stop"], text=r.get("text", "")))
    return rs
