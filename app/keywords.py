"""The keyword table of the Night Watch Rule Language (Rule Language §2).

Single source of truth: the evaluator, the facts echo, the validator and the
LLM compiler prompt are all driven from these definitions.
"""
from __future__ import annotations

from dataclasses import dataclass, field

# ---------------------------------------------------------------- event types
EVENT_TYPES = {
    "LOGIN": "login - the customer tried to log in, on a device, from a place; success says whether it worked",
    "DEVICE_CHANGE": "device change - the customer moved the account from an old device to a new one",
    "SIM_SWAP": "SIM swap - the customer's SIM card was replaced",
    "PASSWORD_RESET": "password reset - the customer's password was reset, by a method such as SMS_OTP or CALL_CENTER",
    "BENEFICIARY_ADD": "beneficiary add - the customer saved a new payee (beneficiary)",
    "TRANSFER": "transfer - money sent from the customer's account to a payee account, at this bank or another, over a rail",
    "MFS_CASHOUT": "MFS cash-out - cash taken out of the customer's account through a mobile financial services agent",
    "CARD_TXN": "card payment - a payment with the customer's card at a merchant, online or at a point of sale",
    "BILL_PAY": "bill payment - a bill paid from the customer's account (electricity, gas, ...)",
    "SALARY_CREDIT": "salary credit - salary paid into the customer's account",
    "REMITTANCE_IN": "incoming remittance - money sent into the customer's account from abroad",
    "ANALYST_VERDICT": "analyst verdict - the bank's analysts' verdict (FRAUD or LEGIT) on an earlier event",
    "RULES_UPDATE": "rules update",
    "SESSION_START": "session start",
    "SESSION_END": "session end",
}

MONEY_IN = {"SALARY_CREDIT", "REMITTANCE_IN"}
MONEY_OUT = {"TRANSFER", "MFS_CASHOUT", "CARD_TXN", "BILL_PAY"}
MONEY = MONEY_IN | MONEY_OUT
OUTGOING = ("TRANSFER", "MFS_CASHOUT", "CARD_TXN", "BILL_PAY")

# ---------------------------------------------------------------- event fields
EVENT_FIELDS = {
    "event.type": "The event type, one of the event types.",
    "event.amount": "The amount in whole Taka (money events).",
    "event.account_id": "The customer's own account at the bank (money events).",
    "event.customer.id": "The customer.",
    "event.customer.segment": "The customer's segment: STUDENT, SALARIED, BUSINESS, ELDERLY, EXPAT_FAMILY or GENERAL.",
    "event.customer.age_band": "The customer's age band: 18-25, 26-35, 36-45, 46-59 or 60+.",
    "event.customer.account_age_days": "Days since the customer's account was opened.",
    "event.customer.last_active_days": "Days since the customer was last active before tonight.",
    "event.customer.avg_monthly_out": "The customer's average monthly outgoing amount in Taka.",
    "event.customer.home_geo": "The customer's usual city or district.",
    "event.geo": "Where this event was made (transfer, MFS cash-out, login).",
    "event.device_id": "The device used (transfer, login, password reset).",
    "event.rail": "The transfer rail: NPSB, BEFTN, RTGS or INTERNAL.",
    "event.memo": "Free text the customer wrote on a transfer or MFS cash-out; may be absent or null.",
    "event.counterparty.account_id": "The payee's account (transfer).",
    "event.counterparty.bank": "The payee's bank (transfer).",
    "event.counterparty.name": "The payee's name (transfer).",
    "event.counterparty.first_seen": "The date this customer first paid this payee, or null if never (transfer).",
    "event.agent_id": "The MFS agent who paid the cash out.",
    "event.card_id": "The card used (card payment).",
    "event.merchant.id": "The merchant (card payment).",
    "event.merchant.category": "What the merchant sells, e.g. GROCERY (card payment).",
    "event.merchant.country": "The merchant's country, e.g. BD (card payment).",
    "event.entry_mode": "How the card was used: ONLINE or POS.",
    "event.biller_category": "What kind of bill, e.g. ELECTRICITY (bill payment).",
    "event.source": "Who paid the salary (salary credit).",
    "event.source_country": "Where the remittance came from (incoming remittance).",
    "event.success": "Whether the login worked (login).",
    "event.old_device_id": "The device before the change (device change).",
    "event.new_device_id": "The device after the change (device change).",
    "event.method": "How the password was reset, e.g. SMS_OTP or CALL_CENTER (password reset).",
    "event.beneficiary.account_id": "The account saved as a payee (beneficiary add).",
    "event.beneficiary.bank": "The saved payee's bank (beneficiary add).",
    "event.beneficiary.name": "The saved payee's name (beneficiary add).",
    "event.ref_seq": "The seq of the earlier event the verdict is about (analyst verdict).",
    "event.verdict": "FRAUD or LEGIT (analyst verdict).",
}

# ---------------------------------------------------------------- built-in facts
BUILTIN_FACTS = {
    "account.balance": "integer. What the customer could still spend from account_id just before this event (available balance). Money-out events only.",
    "txn.hour": "integer. The hour a clock in Dhaka showed when the event happened, 0-23. Money-out events only.",
    "txn.geo_is_home": "boolean. Whether geo is exactly customer.home_geo. Money-out events that carry a geo; missing on the others.",
    "txn.amount_pct_of_monthly_avg": "integer. floor(amount x 100 / max(1, avg_monthly_out)). Money-out events only.",
    "counterparty.is_new": "boolean. Whether this is a transfer to a payee this customer has never paid before: first_seen is null. Transfers only.",
    "counterparty.first_seen_days": "integer. How many days ago, counted on a calendar in Dhaka, the customer first paid this payee. Missing if first_seen is null. Transfers only.",
    "counterparty.confirmed_fraud": "boolean. Whether the bank's analysts have confirmed this payee as a fraudster (a FRAUD verdict on an earlier transfer to it). Transfers only.",
    "counterparty.mins_since_beneficiary_add": "integer. Full minutes that had passed, when this event happened, since this customer last added this payee as a beneficiary. Missing if never. Transfers only.",
}


# ---------------------------------------------------------------- features
@dataclass(frozen=True)
class Feature:
    name: str
    kind: str  # count | distinct | sum | max | last | mins_since
    types: tuple[str, ...]  # event types that count
    key: str  # dotted path shared with the current event
    window: int | None = None  # minutes, None = whole night
    include_current: bool = False
    filt: str | None = None  # named filter, see features.FILTERS
    target: str | None = None  # field read (distinct/sum/max/last)
    desc: str = ""


def _f(*a, **k) -> Feature:
    return Feature(*a, **k)


_FEATURES: list[Feature] = [
    _f("f.agents_90m", "distinct", ("MFS_CASHOUT",), "account_id", 90, True, target="agent_id",
       desc="Number of different values of event.agent_id among the earlier MFS cash-outs of the same account in the 90 minutes before this event. The current event also counts if it qualifies. 0 if none."),
    _f("f.bills_20m", "count", ("BILL_PAY",), "account_id", 20,
       desc="Number of earlier bill payments of the same account in the 20 minutes before this event. Current does not count. 0 if none."),
    _f("f.card_30m", "count", ("CARD_TXN",), "card_id", 30,
       desc="Number of earlier card payments of the same card in the 30 minutes before this event. Current does not count. 0 if none."),
    _f("f.card_cnt_5m", "count", ("CARD_TXN",), "card_id", 5,
       desc="Number of earlier card payments of the same card in the 5 minutes before this event. Current does not count. 0 if none."),
    _f("f.card_count_10m", "count", ("CARD_TXN",), "card_id", 10,
       desc="Number of earlier card payments of the same card in the 10 minutes before this event. Current does not count. 0 if none."),
    _f("f.card_max_120m", "max", ("CARD_TXN",), "card_id", 120, True, target="amount",
       desc="Largest amount among the earlier card payments of the same card in the 120 minutes before this event. The current event ALSO counts if it qualifies. Missing if none."),
    _f("f.card_max_30m", "max", ("CARD_TXN",), "card_id", 30, target="amount",
       desc="Largest amount among the earlier card payments of the same card in the 30 minutes before this event. Current does not count. Missing if none."),
    _f("f.card_txn_15m", "count", ("CARD_TXN",), "card_id", 15,
       desc="Number of earlier card payments of the same card in the 15 minutes before this event. Current does not count. 0 if none."),
    _f("f.cash_count_60m", "count", ("MFS_CASHOUT",), "customer.id", 60,
       desc="Number of earlier MFS cash-outs of the same customer in the 60 minutes before this event. Current does not count. 0 if none."),
    _f("f.cash_max_45m", "max", ("MFS_CASHOUT",), "account_id", 45, target="amount",
       desc="Largest amount among the earlier MFS cash-outs of the same account in the 45 minutes before this event. Current does not count. Missing if none."),
    _f("f.cashouts_10m", "count", ("MFS_CASHOUT",), "account_id", 10,
       desc="Number of earlier MFS cash-outs of the same account in the 10 minutes before this event. Current does not count. 0 if none."),
    _f("f.cp_senders_30m", "distinct", ("TRANSFER",), "counterparty.account_id", 30, True, target="account_id",
       desc="Number of different sending accounts (event.account_id) among the earlier transfers to the same payee account in the 30 minutes before this event. The current event ALSO counts. 0 if none."),
    _f("f.cust_amt_60m", "sum", ("TRANSFER", "LOGIN"), "customer.id", 60, target="amount",
       desc="Sum of amount over the earlier transfers or logins of the same customer in the 60 minutes before this event; events without amount are skipped. Current does not count. 0 if none."),
    _f("f.dev_big_60m", "count", ("TRANSFER", "MFS_CASHOUT"), "device_id", 60, filt="amount_ge_10000",
       desc="Number of earlier transfers or MFS cash-outs of the same device whose amount is at least 10000, in the 60 minutes before this event. Current does not count. 0 if none."),
    _f("f.dev_fail_30m", "count", ("LOGIN",), "device_id", 30, filt="failed",
       desc="Number of earlier failed logins (success = false) of the same device in the 30 minutes before this event. Current does not count. 0 if none."),
    _f("f.dev_people_60m", "distinct", ("LOGIN", "TRANSFER"), "device_id", 60, target="customer.id",
       desc="Number of different customers (event.customer.id) among the earlier logins or transfers of the same device in the 60 minutes before this event. Current does not count. 0 if none."),
    _f("f.devices_60m", "distinct", ("LOGIN",), "customer.id", 60, target="device_id",
       desc="Number of different devices (event.device_id) among the earlier logins of the same customer in the 60 minutes before this event. Current does not count. 0 if none."),
    _f("f.failed_25m", "count", ("LOGIN",), "customer.id", 25, filt="failed",
       desc="Number of earlier failed logins of the same customer in the 25 minutes before this event. Current does not count. 0 if none."),
]
for _n in (20, 30, 45, 60):
    _FEATURES.append(_f(f"f.failed_logins_{_n}m", "count", ("LOGIN",), "customer.id", _n, filt="failed",
                        desc=f"Number of earlier failed logins (success = false) of the same customer in the {_n} minutes before this event. Current does not count. 0 if none."))
_FEATURES += [
    _f("f.last_memo", "last", ("TRANSFER",), "account_id", target="memo",
       desc="The memo of the latest earlier transfer of the same account. Missing if there is none, or if that event has no memo."),
    _f("f.last_out_memo", "last", ("TRANSFER", "MFS_CASHOUT"), "account_id", target="memo",
       desc="The memo of the latest earlier transfer or MFS cash-out of the same account. Missing if none, or that event has no memo."),
    _f("f.last_reset_method", "last", ("PASSWORD_RESET",), "customer.id", target="method",
       desc="The method of the latest earlier password reset of the same customer. Missing if none."),
    _f("f.mins_since_device_change", "mins_since", ("DEVICE_CHANGE",), "customer.id",
       desc="Whole minutes, rounded down, from the latest earlier device change of the same customer to this event. Missing if none."),
    _f("f.mins_since_fail", "mins_since", ("LOGIN",), "customer.id", filt="failed",
       desc="Whole minutes, rounded down, from the latest earlier FAILED login of the same customer to this event. Missing if none."),
    _f("f.mins_since_login", "mins_since", ("LOGIN",), "customer.id", filt="succeeded",
       desc="Whole minutes, rounded down, from the latest earlier SUCCESSFUL login of the same customer to this event. Missing if none."),
    _f("f.mins_since_out", "mins_since", OUTGOING, "account_id",
       desc="Whole minutes, rounded down, from the latest earlier outgoing payment (transfer, MFS cash-out, card payment or bill payment) of the same account to this event. Missing if none."),
    _f("f.mins_since_reset", "mins_since", ("PASSWORD_RESET",), "customer.id",
       desc="Whole minutes, rounded down, from the latest earlier password reset of the same customer to this event. Missing if none."),
    _f("f.mins_since_sim_swap", "mins_since", ("SIM_SWAP",), "customer.id",
       desc="Whole minutes, rounded down, from the latest earlier SIM swap of the same customer to this event. Missing if none."),
    _f("f.new_device", "last", ("DEVICE_CHANGE",), "customer.id", target="new_device_id",
       desc="The new_device_id of the latest earlier device change of the same customer. Missing if none."),
    _f("f.out_cnt_60m", "count", OUTGOING, "account_id", 60,
       desc="Number of earlier outgoing payments (transfers, MFS cash-outs, card payments or bill payments) of the same account in the 60 minutes before this event. Current does not count. 0 if none."),
]
for _n in (10, 15, 20, 25, 30):
    _FEATURES.append(_f(f"f.out_count_{_n}m", "count", OUTGOING, "account_id", _n,
                        desc=f"Number of earlier outgoing payments (transfers, MFS cash-outs, card payments or bill payments) of the same account in the {_n} minutes before this event. Current does not count. 0 if none."))
_FEATURES += [
    _f("f.out_new_sum_90m", "sum", ("TRANSFER",), "account_id", 90, filt="new_payee", target="amount",
       desc="Sum of amount over the earlier transfers of the same account to NEW payees (counterparty.first_seen missing or null) in the 90 minutes before this event. Current does not count. 0 if none."),
    _f("f.out_sum_30m_inc", "sum", OUTGOING, "account_id", 30, True, target="amount",
       desc="Sum of amount over the earlier outgoing payments (transfers, MFS cash-outs, card payments or bill payments) of the same account in the 30 minutes before this event. The current event ALSO counts (including this one). 0 if none."),
]
for _n in (15, 30, 60, 90):
    _FEATURES.append(_f(f"f.out_sum_{_n}m", "sum", OUTGOING, "account_id", _n, target="amount",
                        desc=f"Sum of amount over the earlier outgoing payments (transfers, MFS cash-outs, card payments or bill payments) of the same account in the {_n} minutes before this event. Current does NOT count. 0 if none."))
_FEATURES += [
    _f("f.payers_60m", "distinct", ("TRANSFER",), "counterparty.account_id", 60, target="account_id",
       desc="Number of different sending accounts among the earlier transfers to the same payee account in the 60 minutes before this event. Current does NOT count. 0 if none."),
    _f("f.senders_15m", "distinct", ("TRANSFER",), "counterparty.account_id", 15, True, target="account_id",
       desc="Number of different sending accounts among the earlier transfers to the same payee account in the 15 minutes before this event. The current event ALSO counts. 0 if none."),
    _f("f.senders_to_cp_60m", "distinct", ("TRANSFER",), "counterparty.account_id", 60, True, target="account_id",
       desc="Number of different sending accounts among the earlier transfers to the same payee account in the 60 minutes before this event. The current event ALSO counts. 0 if none."),
    _f("f.small_card_10m", "count", ("CARD_TXN",), "card_id", 10, filt="amount_le_100",
       desc="Number of earlier card payments of the same card whose amount is at most 100, in the 10 minutes before this event. Current does not count. 0 if none."),
    _f("f.tr_max_60m", "max", ("TRANSFER",), "account_id", 60, target="amount",
       desc="Largest amount among the earlier transfers of the same account in the 60 minutes before this event. Current does not count. Missing if none."),
]

FEATURES: dict[str, Feature] = {f.name: f for f in _FEATURES}

# Everything a leaf may read and the evaluator knows how to compute.
KNOWN_FACTS = set(EVENT_FIELDS) | set(BUILTIN_FACTS) | set(FEATURES)
# Facts echoed in the response `facts` object (Problem Statement §8.2).
ECHO_FACTS = set(BUILTIN_FACTS) | set(FEATURES)

# ---------------------------------------------------------------- enums
DECISIONS = ("APPROVE", "HOLD", "DECLINE")
FRAUD_REASONS = ("ACCOUNT_TAKEOVER", "MULE_ACTIVITY", "SOCIAL_ENGINEERING_SCAM",
                 "CARD_TESTING", "DORMANT_REACTIVATION")
RULE_REASONS = FRAUD_REASONS + ("NONE",)
OPERATORS = ("eq", "neq", "gt", "gte", "lt", "lte", "in", "not_in", "contains_any", "is_missing")

RAILS = ("NPSB", "BEFTN", "RTGS", "INTERNAL")
SEGMENTS = ("STUDENT", "SALARIED", "BUSINESS", "ELDERLY", "EXPAT_FAMILY", "GENERAL")
AGE_BANDS = ("18-25", "26-35", "36-45", "46-59", "60+")
ENTRY_MODES = ("ONLINE", "POS")
VERDICTS = ("FRAUD", "LEGIT")
ENUM_VALUES = set(RAILS) | set(SEGMENTS) | set(AGE_BANDS) | set(ENTRY_MODES) | set(VERDICTS) | set(EVENT_TYPES)
