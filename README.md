# Night Watch: a real-time fraud rule engine for Byte City Bank

This is a submission for **Byte City AI Hackathon, Mission 01: Night Watch** (RUET CSE Fest 2K27).

Night Watch is one HTTP service. It replays each simulated banking night in the right order, keeps an exact ledger, reads fraud rules that the risk desk speaks in plain English, and returns the single correct decision for every event within 8 seconds.

- `GET /health` returns `{"status":"ok"}`.
- `POST /decide` takes one event and returns one decision (spec: [docs/PROBLEM.md](docs/PROBLEM.md)).

## Architecture

```text
POST /decide
  │  parse JSON ── 400 MALFORMED_JSON
  │  validate  ── 400 MISSING_FIELD / INVALID_FIELD / UNKNOWN_TYPE      app/validation.py
  ▼
Store ── 400 UNKNOWN_SESSION / UNKNOWN_ACCOUNT                          app/session.py
  ▼
Session (one per night, isolated)
  ├─ seen seq?       → stored answer, or 409 PAYLOAD_MISMATCH
  ├─ already passed? → 409 STALE_SEQ
  └─ buffer ─► sequencer: processes strictly in seq order;
               a gap waits ≤ gap_timeout_ms, then the missing seqs are given up
                 ▼
         decision pipeline: money-in → frozen → funds → RULE ENGINE
                            → hold capacity → freeze → apply & store
                 │
                 ├─ facts & features from the night's history       app/features.py
                 └─ exact evaluator (missing/type rules, priority)  app/rules.py
                                     ▲
RULES_UPDATE / SESSION_START ─► rule compiler (English → JSON rule)  app/compiler.py
```

### Why it is built this way

| Requirement | Design choice |
|---|---|
| Exact, deterministic answers | The engine, ledger and features are plain deterministic Python. Only the English → rule translation uses an LLM, and every translation is cached by exact text, so the same text always gives the same rule. |
| Free wording of rules | An LLM (Gemini by default, Claude optionally) translates each rule's **condition** using a system prompt that holds the full keyword table, the desk's conventions and worked examples. On the Gemini free tier (about 5 requests a minute per model), several models are rotated and a rate-limited model is benched until its quota resets. |
| Fixed outcome words | The **outcome** (decision, reason, freeze, stop) is read with deterministic regexes. The desk always uses fixed words for it, so it needs no model. The LLM's answer is used only if the words are ambiguous. |
| Catching translation mistakes | Each translation is **cross-checked against the text**. Every number and every quoted string in the text must appear in the rule (feature windows count), and nothing may be invented. Only `event.*` fields from the table are allowed. On a mismatch, the model is asked again with the failures listed. |
| The 8 s limit | Rules compile **in parallel** and start as soon as a `RULES_UPDATE` arrives, even out of order. The ACK never waits for the compile: only the next money event waits, for up to about 7 s. |
| 422 never scores | The service never answers 422. A rule that cannot be translated is dropped on its own, and the rest of the ruleset stays live. |
| Out of order, duplicates, gaps | A per-session sequencer runs on one asyncio loop, so state needs no locks. Duplicates replay the stored answer byte for byte, even after the rules change. |
| Concurrency and isolation | Nights are fully independent objects. Bursts of about 30 requests and many concurrent nights are handled by one async worker. |
| Persistence | Translations are written to `data/rule_cache.json`, so a restart or a repeated ruleset costs no LLM calls. |

## Quick start

```bash
uv venv --python 3.12 .venv && uv pip install --python .venv/bin/python -r requirements-dev.txt
# or: python3 -m venv .venv && .venv/bin/pip install -r requirements-dev.txt

cp .env.example .env   # then put your GEMINI_API_KEY in .env (loaded automatically)
.venv/bin/uvicorn app.main:app --port 8000 --workers 1
```

Keep **`--workers 1`**. Each night's state lives in process memory, so a second worker would split it.

### Configuration

| Variable | Default | Meaning |
|---|---|---|
| `NW_PROVIDER` | `gemini` if `GEMINI_API_KEY` is set, else `anthropic` | LLM used by the rule compiler |
| `GEMINI_API_KEY` | none | Gemini API key |
| `NW_GEMINI_MODELS` | six flash models | Comma-separated models, tried in order when one is rate-limited |
| `NW_GEMINI_THINKING` | `low` | `off` / `low` / `high`: trades accuracy against latency |
| `ANTHROPIC_API_KEY` | none | Claude API key (when `NW_PROVIDER=anthropic`) |
| `NW_MODEL` | `claude-opus-5-5` | Claude model (when `NW_PROVIDER=anthropic`) |
| `NW_EFFORT` | `low` | Claude effort: `low` / `medium` / `high` |
| `NW_COMPILE_BUDGET_S` | `6.5` | Time budget to compile one ruleset |
| `NW_RULE_CACHE` | `data/rule_cache.json` | Translation cache on disk |
| `LOG_LEVEL` | `INFO` | Logging level |

Variables set in the real environment override `.env`.

## Testing

```bash
.venv/bin/python -m pytest -q                                   # 23 behaviour tests, no API key needed
.venv/bin/python scripts/replay.py tests/night_0.json -v        # Night 0, graded field by field
.venv/bin/python scripts/replay.py tests/night_0.json --repeat 50   # 50 concurrent nights
.venv/bin/python scripts/replay.py tests/night_0.json --url https://your-service   # deployed service
NW_NO_SEED=1 NW_RULE_CACHE=/tmp/eval.json .venv/bin/python scripts/eval_compiler.py # LLM accuracy (8/8 with Gemini)
```

- `replay.py` sends the deliveries the way the grader does: out-of-order blocks are sent concurrently with a stagger. It compares status, decision, reasons, matched rules, actions, balance and every fact.
- `eval_compiler.py` checks the LLM against [`tests/compiler_eval.json`](tests/compiler_eval.json). The cases are paraphrased rules that test the hard conventions: `not` vs `neq`, inclusive and exclusive windows, typed values, undefined facts and Bangla strings. A translation passes if it has the same **meaning** as the expected rule, checked on thousands of random fact assignments. Add cases there when you see a new wording.

Current status:

- Night 0 passes **7/7 responses**, including all facts.
- The test suite covers re-ordering, gap give-up and `STALE_SEQ`, duplicates and `PAYLOAD_MISMATCH`, every validation code, holds and verdicts, INTERNAL credits, hold capacity per Dhaka hour, freezes, confirmed-fraud payees, multi-rule matches and the strict operator semantics.

## Deployment

The service is a single Docker container (see `Dockerfile`):

```bash
docker build -t night-watch . && docker run -p 8000:8000 -e ANTHROPIC_API_KEY=... night-watch
```

On Render, `render.yaml` is included: connect the repo and set `ANTHROPIC_API_KEY`. The same image runs on Railway, Fly.io or any VM.

> **Use an always-on instance for the whole 48-hour evaluation window.** Free tiers that sleep after a period of inactivity restart the process and lose any night in progress. Keep one replica: a load balancer across replicas would split a night's state.

After deploying, run `scripts/replay.py tests/night_0.json --url <base-url>` once. This checks the service end to end and warms the translation cache.

## Spec clarifications and interpretation decisions

Confirmed by the organizers:

1. **Several matched rules**: the strictest decision wins (DECLINE > HOLD > APPROVE). `reason_codes` holds the reasons **only of the matched rules whose decision is the winning one**, in evaluation order, with duplicates and `NONE` removed, or `["NONE"]` if nothing is left.
2. **Duplicates** have the same `session_id`, `seq` and payload; only `received_at` may differ. Payloads are compared without `received_at`.

Our own readings of points the spec leaves open:

3. **Gap give-up**: a missing seq is given up once the earliest buffered later event has waited `gap_timeout_ms`.
4. **A `received_at` earlier than `ts`** is rejected as `INVALID_FIELD`, because the spec says it is never earlier.
5. **A FRAUD verdict** marks the payee of the referenced transfer only if that transfer was processed.

## Project layout

```text
app/
  main.py         FastAPI app: /health, /decide
  validation.py   400 error codes
  session.py      sequencer, idempotency, ledger, decision pipeline
  features.py     built-in facts and history features
  rules.py        compiled-rule model and exact evaluator
  compiler.py     English → rule (Claude + deterministic outcome + cross-checks + cache)
  keywords.py     the keyword table (single source of truth)
data/seed_rules.json   pre-translated Night 0 rules
docs/                  problem statement and rule language summaries
scripts/               replay harness, compiler evaluation
tests/                 behaviour tests, Night 0, compiler eval set
```

The official PDFs go in `problem_set/` locally. That folder is git-ignored; [docs/](docs/) has the summaries, and `tests/night_0.json` is a copy of Night 0.
