# Night Watch: Problem Statement (summary)

This is a working summary of *Night Watch Problem Statement* (Byte City AI Hackathon, RUET CSE Fest 2K27, Mission 01). The official PDFs (kept locally, not in git) are authoritative.

## The task

Build one HTTPS service with two endpoints. The grader streams the events of many small simulated banking "nights" to it. For every event, the service must:

1. Put the event in its right place in the order of its night.
2. Keep the bank's state for that night: balances, holds, freezes and the history of everything that has happened.
3. Read the live ruleset. Its rules are written in English and can be replaced mid-night. Turn each rule into an exact rule using the keyword table, then evaluate it.
4. Return the one correct response, synchronously.

State is kept per `session_id` (one night). Nothing carries over between nights. Several nights run at once.

## API

| Method | Path | Behaviour |
|---|---|---|
| GET | `/health` | `{"status":"ok"}` with HTTP 200. The grader waits up to 90 s before the first night. |
| POST | `/decide` | One event in, one JSON response out, within **8 s**. |

| Reply | How the grader treats it |
|---|---|
| 200 + valid body | Compared field by field |
| 400 / 409 + `{"error": CODE}` | Correct only if that error was expected |
| 422 `COMPILATION_FAILED` | Allowed only on `SESSION_START` / `RULES_UPDATE`; never the expected answer |
| Anything else, or more than 8 s | Every check on that event fails |

## How a night runs

- Events are numbered `seq = 1..N`. `seq 1` is always `SESSION_START` and is sent alone; the grader waits for its ACK before sending anything else. `seq N` is `SESSION_END`.
- Events may arrive out of order (a wave staggers them by at most 100 ms), twice, late, or never.
- A duplicate (same `seq`, same payload) gets exactly the first answer, even if the rules have changed since.
- Gap timeout is `config.gap_timeout_ms` (1500 ms). A late copy of a dropped event arrives at least 4 s after its slot was given up. It gets 409 `STALE_SEQ`.
- Rush hours have up to about 30 requests at once.
- If an attack gets through, the same attacker comes back later in the night. The grader then follows *your* path.

## Request

Envelope: `session_id`, `seq`, `type`, `ts` (when it happened; strictly increasing with `seq`), `received_at` (network arrival; unordered; never used by rules). Timestamps look like `YYYY-MM-DDTHH:MM:SS+06:00`. Unknown fields are ignored.

| `type` | Fields besides the envelope |
|---|---|
| `ANALYST_VERDICT` | `ref_seq`, `verdict` (FRAUD/LEGIT) |
| `BENEFICIARY_ADD` | `customer`, `beneficiary{account_id, bank, name}` |
| `BILL_PAY` | `customer`, `account_id`, `amount`, `biller_category` |
| `CARD_TXN` | `customer`, `account_id`, `amount`, `card_id`, `merchant{id, category, country}`, `entry_mode` (ONLINE/POS) |
| `DEVICE_CHANGE` | `customer`, `old_device_id`, `new_device_id` |
| `LOGIN` | `customer`, `device_id`, `geo`, `success` |
| `MFS_CASHOUT` | `customer`, `account_id`, `amount`, `agent_id`, `geo`, `memo`? |
| `PASSWORD_RESET` | `customer`, `device_id`, `method` |
| `REMITTANCE_IN` | `customer`, `account_id`, `amount`, `source_country` |
| `RULES_UPDATE` | `rules` (a complete new ruleset) |
| `SALARY_CREDIT` | `customer`, `account_id`, `amount`, `source` |
| `SESSION_END` | none |
| `SESSION_START` | `config{night_start, night_end, hold_capacity_per_hour, gap_timeout_ms, accounts[{account_id, customer_id, balance}], rules}` |
| `SIM_SWAP` | `customer` |
| `TRANSFER` | `customer`, `account_id`, `amount`, `rail` (NPSB/BEFTN/RTGS/INTERNAL), `device_id`, `geo`, `counterparty{account_id, bank, name, first_seen}`, `memo`? |

`customer` = `{id, segment, age_band, account_age_days, last_active_days, avg_monthly_out, home_geo}`. `amount` is a positive integer number of Taka. Each customer owns one account.

## Response

```json
{ "decision": "APPROVE|HOLD|DECLINE|ACK", "reason_codes": [...], "matched_rules": [...],
  "actions": [{"type":"FREEZE","account_id":"A-.."}], "balance_after": 0,
  "facts": {"f.xxx": 1}, "explanation": "..." }
```

- Non-money events: `{"decision":"ACK","reason_codes":["NONE"],"matched_rules":[],"actions":[]}`.
- `facts`: every built-in fact and feature that an **enabled** rule of the live ruleset reads, with `null` when missing. Not `event.*` fields, and not names outside the keyword table.
- `explanation`: required on money events but not scored.
- Reason codes: the fraud families `ACCOUNT_TAKEOVER`, `MULE_ACTIVITY`, `SOCIAL_ENGINEERING_SCAM`, `CARD_TESTING`, `DORMANT_REACTIVATION`, and `NONE`. System codes: `ACCOUNT_FROZEN`, `INSUFFICIENT_FUNDS`, `HOLD_CAPACITY_EXCEEDED`.

### Errors (each invalid test event has exactly one problem)

| Status | Code | When |
|---|---|---|
| 400 | `MALFORMED_JSON` | Body is not JSON, or not a JSON object |
| 400 | `MISSING_FIELD` | A required field is absent or `null` |
| 400 | `INVALID_FIELD` | Wrong type or impossible value |
| 400 | `UNKNOWN_TYPE` | `type` is not an event type |
| 400 | `UNKNOWN_SESSION` | No `SESSION_START` for this `session_id` |
| 400 | `UNKNOWN_ACCOUNT` | `account_id` (or the payee of an INTERNAL transfer) is not in `config.accounts` |
| 409 | `PAYLOAD_MISMATCH` | A known `seq` arrives with a different payload |
| 409 | `STALE_SEQ` | The night already moved past this `seq` without it |
| 422 | `COMPILATION_FAILED` | A ruleset cannot be translated. Never the expected answer. |

A 400 changes no state and does not take the `seq`'s turn.

## Bank mechanics

**Money in** (`SALARY_CREDIT`, `REMITTANCE_IN`): credited, even into a frozen account. **Money out**: every other event type with an `amount`.

The pipeline for a new, valid money event stops at the first step that produces a response. Steps 5–7 always follow step 4.

1. Money in: credit the account, respond `APPROVE ["NONE"]`. No rules run.
2. Frozen account: `DECLINE ["ACCOUNT_FROZEN"]`.
3. Available balance lower than the amount: `DECLINE ["INSUFFICIENT_FUNDS"]`.
4. Rule engine: evaluate the live ruleset.
5. HOLD capacity: if this Dhaka clock hour's `hold_capacity_per_hour` is used up, the decision becomes `APPROVE ["HOLD_CAPACITY_EXCEEDED"]`. `matched_rules` stays as it was.
6. Freeze: if the final decision is DECLINE and any matched DECLINE rule has `freeze`, add a FREEZE action and freeze the account for the rest of the night.
7. Apply and store: APPROVE debits; HOLD reserves the amount; DECLINE changes nothing. An approved INTERNAL transfer credits the receiving account immediately. Set `balance_after` to the available balance.

**Analyst verdicts:**
- On an open HOLD, FRAUD releases the reservation and LEGIT captures it. On an INTERNAL transfer, LEGIT also credits the payee.
- In every other case, a verdict has no money effect.
- FRAUD on any processed TRANSFER marks its payee as a confirmed fraudster for the rest of the night.

## Scoring (100 marks)

| Dimension | Marks |
|---|---:|
| Facts & features | 18 |
| Rule engine | 14 |
| Concurrency | 12 |
| Out-of-order handling | 12 |
| Consequences (Taka) | 12 |
| Ledger | 10 |
| Idempotency | 9 |
| Validation | 7 |
| Isolation | 6 |

`Saved = fraud Taka held or declined − 1.5 × legitimate Taka held or declined`. It is scored relative to a correct service, so applying the official rules exactly scores 1.0. Ties are broken by total Taka saved, then by the explanation video.

## Timeline

Build window: 10 Dec 2026, 6–10 PM BST. Evaluation runs for 48 h after that, so the service must stay up until 12 Dec, 10 PM. Submit the base URL, the GitHub repository and an explanation video.
