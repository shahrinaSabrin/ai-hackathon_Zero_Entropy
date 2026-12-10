# Night Watch: Rule Language (summary)

This is a working summary of *Night Watch Rule Language*. The official PDF (kept locally, not in git) is authoritative. The machine-readable keyword table lives in [`app/keywords.py`](../app/keywords.py).

## Ruleset

```text
ruleset { "version": str, "default": {"decision", "reason"}, "rules": [rule, ...] }
rule    { "id": str, "priority": int, "enabled": bool, "text": English }
```

- Lower `priority` is evaluated first. Ties are broken by `id` in code-point order.
- Disabled rules are skipped completely: they are not evaluated and their facts are not echoed.
- When no rule matches, `default` is used.

Each text means exactly one compiled rule:

```text
compiled  { "id", "when": condition,
            "then": {"decision": APPROVE|HOLD|DECLINE, "reason": family|NONE, "freeze": bool},
            "stop": bool }
condition { "fact": keyword, "op": operator, "value": v }
        | { "all": [c...] }   # empty = true
        | { "any": [c...] }   # empty = false
        | { "not": c }
```

- `freeze` appears only on DECLINE rules.
- `stop`: when the rule matches, no later rule is evaluated.

## Operators

| op | value | True when |
|---|---|---|
| `eq`, `neq` | same JSON type as the fact | equal / not equal (strings are case-sensitive and not trimmed) |
| `gt`, `gte`, `lt`, `lte` | integer | numeric comparison (the fact must be a number) |
| `in`, `not_in` | array | the fact equals one / none of the elements |
| `contains_any` | array of strings | NFC + lower-case substring match. `""` matches any present string. An empty list is false. |
| `is_missing` | ignored | the fact is missing or `null` |

**Missing facts and type mismatches make every leaf false except `is_missing`.** This includes `neq` and `not_in`; a surrounding `not` turns that false into true. Booleans are not numbers. Elements of a different type never compare equal.

## Facts

1. **`event.<path>`**: a field of the current event from the event-field table. A path that is absent or `null` is missing; `""` is present.
2. **Built-in facts**:
   - `account.balance`, `txn.hour`, `txn.geo_is_home`, `txn.amount_pct_of_monthly_avg` (money-out events only).
   - `counterparty.is_new`, `counterparty.first_seen_days`, `counterparty.confirmed_fraud`, `counterparty.mins_since_beneficiary_add` (transfers only).
3. **Features `f.*`**: computed from the night's history.
   - History is every valid, non-duplicate event already processed, in `seq` order, whatever decision it got. It includes events from before the `RULES_UPDATE` whose rule reads the feature.
   - A past event counts only if it shares the feature's key with the current event: account, customer, card, device or payee. If the current event has no key value, the feature is missing.
   - The window is "in the W minutes before this event" = `ts ∈ [t−W, t]`, both ends included. "Minutes since" is rounded down to whole minutes.
   - Features are computed only for events that reach the rule engine.
4. Anything else, such as a risk score or an undefined window, **reads as missing**. Never compute it.

The feature list (count / distinct / sum / max / latest / minutes-since, with window, key and whether the current event counts) is in `app/keywords.py`.

## How the desk speaks (conventions every hidden text follows)

| What | How it is said |
|---|---|
| Names | Never a code name. Each name is described by its meaning, precisely enough that exactly one keyword fits. Outgoing payments are always said with their four kinds. |
| Numbers | In digits, exactly as in the rule; "Taka" or "minutes" may follow |
| Open text values | In double quotes, exact (case, spacing, Bangla kept) |
| Enum values | Plain words that fit exactly one value ("sent by RTGS", "elderly customers", "aged 60 or more") |
| Types | A mismatched type is named: "the number 1", "the string \"7000\"" |
| Boundaries | `gte` "X or more / at least X", `lte` "X or less / no more than X", `gt` "more than X", `lt` "less than X" |
| Not / missing | `neq` "is not equal to / something other than"; `not` "it is not the case that …"; `is_missing` "is missing or null" |
| Lists | "is one of" → `in`, "is none of" → `not_in`, "contains any of these, ignoring case: …" → `contains_any` |
| Grouping | "both … and …", "either … or …", "all of these: …", "any one of these: …", "three things: …" |
| Outcome | approve / hold / decline it; "as an account takeover", "as mule activity", "as a social engineering scam", "as card testing", "as a dormant reactivation", "with no fraud reason"; "and freeze the account"; "don't check any further rules" / "keep checking the rest" (always said) |

## 422

The expected answer to `SESSION_START` and `RULES_UPDATE` is always the ACK.

- After a 422 on `SESSION_START`, the night has no rules: every money event gets the ruleset's `default`.
- After a 422 on `RULES_UPDATE`, the previous ruleset stays in force.

**This service never answers 422.** It always ACKs, and drops only the individual rules it could not translate.

## Night 0 (P-03), worked

The `R-2` ruleset compiles to:

```json
[{"id":"R-ATO-02","when":{"all":[{"fact":"f.mins_since_sim_swap","op":"lte","value":60},
   {"fact":"counterparty.is_new","op":"eq","value":true},
   {"any":[{"fact":"event.amount","op":"gte","value":50000},{"fact":"f.out_count_10m","op":"gte","value":1}]}]},
  "then":{"decision":"DECLINE","reason":"ACCOUNT_TAKEOVER","freeze":true},"stop":true},
 {"id":"R-ATO-03","when":{"all":[{"fact":"f.failed_logins_45m","op":"gte","value":2},
   {"fact":"f.mins_since_sim_swap","op":"lte","value":60}]},
  "then":{"decision":"HOLD","reason":"ACCOUNT_TAKEOVER"},"stop":false}]
```

The transfer at seq 6 (15 000 Taka to a new payee, 15 minutes after a SIM swap, 2 failed logins) gets `HOLD ["ACCOUNT_TAKEOVER"]`, matched `["R-ATO-03"]`, `balance_after` 65000. The test file is [`tests/night_0.json`](../tests/night_0.json).
