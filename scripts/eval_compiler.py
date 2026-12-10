"""Measure the LLM rule compiler on tests/compiler_eval.json (needs ANTHROPIC_API_KEY).

Compiled conditions are compared by meaning: both are evaluated on many random
fact assignments; any disagreement is a failure.
    NW_NO_SEED=1 NW_RULE_CACHE=/tmp/nw_eval_cache.json python scripts/eval_compiler.py
"""
import asyncio, itertools, json, random, sys, time
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from app import compiler
from app.features import MISSING
from app.rules import eval_leaf


def facts_of(c, out):
    if isinstance(c, dict):
        if "fact" in c:
            out.setdefault(c["fact"], set()).add(json.dumps(c.get("value")))
        for k in ("all", "any"):
            for x in c.get(k, []):
                facts_of(x, out)
        if "not" in c:
            facts_of(c["not"], out)


def ev(c, env):
    if "all" in c: return all(ev(x, env) for x in c["all"])
    if "any" in c: return any(ev(x, env) for x in c["any"])
    if "not" in c: return not ev(c["not"], env)
    return eval_leaf(c["op"], env.get(c["fact"], MISSING), c.get("value"))


def same_meaning(a, b, n=3000):
    vals = {}
    facts_of(a, vals); facts_of(b, vals)
    pool = {}
    for f, vs in vals.items():
        cand = [MISSING, True, False, "", "x"]
        for v in map(json.loads, vs):
            for s in (v if isinstance(v, list) else [v]):
                if isinstance(s, int) and not isinstance(s, bool):
                    cand += [s - 1, s, s + 1]
                elif s is not None:
                    cand += [s, f"zz{s}zz" if isinstance(s, str) else s]
        pool[f] = cand
    rnd = random.Random(7)
    for _ in range(n):
        env = {f: rnd.choice(c) for f, c in pool.items()}
        if ev(a, env) != ev(b, env):
            return False
    return True


async def main():
    cases = json.loads(Path("tests/compiler_eval.json").read_text())
    ok = 0
    for c in cases:
        t0 = time.monotonic()
        try:
            got = await compiler.compile_text(c["text"], time.monotonic() + 30)
        except Exception as e:
            print("ERROR", e, c["text"][:70]); continue
        good = same_meaning(got["when"], c["when"]) and all(got[k] == c[k] for k in ("decision", "reason", "freeze", "stop"))
        ok += good
        print(f"{'PASS' if good else 'FAIL'} {time.monotonic()-t0:5.1f}s  {c['text'][:70]}")
        if not good:
            print("   got:", json.dumps(got, ensure_ascii=False)); print("   exp:", json.dumps({k: c[k] for k in ('when','decision','reason','freeze','stop')}, ensure_ascii=False))
    print(f"{ok}/{len(cases)} correct")

asyncio.run(main())
