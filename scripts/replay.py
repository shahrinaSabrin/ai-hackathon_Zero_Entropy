"""Replay a Night Watch night file against a service and grade it like the grader.

    python scripts/replay.py tests/night_0.json                    # in-process
    python scripts/replay.py tests/night_0.json --url https://...  # deployed
    python scripts/replay.py nights/*.json --repeat 5               # many nights at once

Deliveries are sent in file order. Consecutive deliveries of one out-of-order
block (wave "ooo", same "block") are sent concurrently with a small stagger, as
the grader does; everything else is sent one at a time.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time
import uuid
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

GRADED = ("decision", "reason_codes", "matched_rules", "actions", "balance_after")


def compare(exp_status, exp_body, status, body) -> list[str]:
    errs = []
    if status != exp_status:
        errs.append(f"status {status} != {exp_status}")
    if not isinstance(body, dict):
        return errs + ["body is not an object"]
    if "error" in exp_body or exp_status != 200:
        if body.get("error") != exp_body.get("error"):
            errs.append(f"error {body.get('error')} != {exp_body.get('error')}")
        return errs
    for k in GRADED:
        if k in exp_body and body.get(k) != exp_body[k]:
            errs.append(f"{k}: {body.get(k)!r} != {exp_body[k]!r}")
    for k, v in (exp_body.get("facts") or {}).items():
        got = (body.get("facts") or {}).get(k)
        if got != v or type(got) is not type(v):
            errs.append(f"facts[{k}]: {got!r} != {v!r}")
    return errs


def groups(deliveries):
    out, cur, key = [], [], None
    for d in deliveries:
        k = (d.get("wave"), d.get("block")) if d.get("wave") == "ooo" else None
        if cur and (k is None or k != key):
            out.append(cur)
            cur = []
        cur.append(d)
        key = k
        if k is None:
            out.append(cur)
            cur = []
    if cur:
        out.append(cur)
    return out


async def run_night(client: httpx.AsyncClient, night: dict, sid: str | None, verbose: bool):
    checks = fails = 0
    t0 = time.monotonic()
    slow = 0.0

    async def send(d, delay):
        nonlocal checks, fails, slow
        await asyncio.sleep(delay)
        ev = dict(d["event"])
        if sid:
            ev["session_id"] = sid
        st = time.monotonic()
        r = await client.post("/decide", content=json.dumps(ev), headers={"content-type": "application/json"})
        slow = max(slow, time.monotonic() - st)
        try:
            body = r.json()
        except ValueError:
            body = None
        errs = compare(d["status"], d["body"], r.status_code, body)
        checks += 1
        if errs:
            fails += 1
            print(f"  [{night.get('night')}] seq {ev['seq']} {ev['type']}: " + "; ".join(errs))
        elif verbose:
            print(f"  [{night.get('night')}] seq {ev['seq']} {ev['type']}: ok {body}")

    for g in groups(night["deliveries"]):
        await asyncio.gather(*(send(d, i * 0.05) for i, d in enumerate(g)))
    return checks, fails, time.monotonic() - t0, slow


async def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("files", nargs="+")
    ap.add_argument("--url")
    ap.add_argument("--repeat", type=int, default=1, help="run each night N times concurrently (fresh sessions)")
    ap.add_argument("-v", "--verbose", action="store_true")
    a = ap.parse_args()

    if a.url:
        client = httpx.AsyncClient(base_url=a.url, timeout=10)
        h = await client.get("/health")
        print("health:", h.status_code, h.text)
    else:
        from app.main import app
        client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://local", timeout=10)

    nights = [json.loads(Path(f).read_text()) for f in a.files]
    jobs = []
    for n in nights:
        for i in range(a.repeat):
            sid = None if (a.repeat == 1 and not a.url) else f"{n['deliveries'][0]['event']['session_id']}-{uuid.uuid4().hex[:8]}"
            jobs.append(run_night(client, n, sid, a.verbose))
    res = await asyncio.gather(*jobs)
    checks = sum(r[0] for r in res)
    fails = sum(r[1] for r in res)
    print(f"{len(res)} night runs, {checks} responses, {fails} wrong, "
          f"longest night {max(r[2] for r in res):.2f}s, slowest request {max(r[3] for r in res):.2f}s")
    await client.aclose()
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
