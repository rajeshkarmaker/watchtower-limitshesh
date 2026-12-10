"""Static definitions: event types, enums, schemas, keyword table."""
from __future__ import annotations

EVENT_TYPES = (
    "SESSION_START", "SESSION_END", "RULES_UPDATE", "ANALYST_VERDICT",
    "BENEFICIARY_ADD", "BILL_PAY", "CARD_TXN", "DEVICE_CHANGE", "LOGIN",
    "MFS_CASHOUT", "PASSWORD_RESET", "REMITTANCE_IN", "SALARY_CREDIT",
    "SIM_SWAP", "TRANSFER",
)
EVENT_TYPE_SET = frozenset(EVENT_TYPES)

MONEY_IN = frozenset({"SALARY_CREDIT", "REMITTANCE_IN"})
MONEY_OUT = frozenset({"TRANSFER", "MFS_CASHOUT", "CARD_TXN", "BILL_PAY"})
MONEY_TYPES = MONEY_IN | MONEY_OUT
OUT_TYPES = MONEY_OUT

RAILS = frozenset({"NPSB", "BEFTN", "RTGS", "INTERNAL"})
ENTRY_MODES = frozenset({"ONLINE", "POS"})
VERDICTS = frozenset({"FRAUD", "LEGIT"})
SEGMENTS = frozenset({"STUDENT", "SALARIED", "BUSINESS", "ELDERLY", "EXPAT_FAMILY", "GENERAL"})
AGE_BANDS = frozenset({"18-25", "26-35", "36-45", "46-59", "60+"})
DECISIONS = frozenset({"APPROVE", "HOLD", "DECLINE"})
REASONS = frozenset({
    "ACCOUNT_TAKEOVER", "MULE_ACTIVITY", "SOCIAL_ENGINEERING_SCAM",
    "CARD_TESTING", "DORMANT_REACTIVATION", "NONE",
})
OPS = frozenset({
    "eq", "neq", "gt", "gte", "lt", "lte", "in", "not_in",
    "contains_any", "is_missing",
})

TS_RE = r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\+06:00$"
DATE_RE = r"^\d{4}-\d{2}-\d{2}$"

ENVELOPE = ("session_id", "seq", "type", "ts", "received_at")


def ack() -> dict:
    return {"decision": "ACK", "reason_codes": ["NONE"], "matched_rules": [], "actions": []}


# ---------------------------------------------------------------------------
# Field specs. Token kinds:
#   "str" | "str_ne" | "int_pos" | "int_nn" | "int_ge1" | "bool" | "ts"
#   | "date_null"  (key required, value null or YYYY-MM-DD)
#   | frozenset    (enum of strings)
#   | dict         (nested block)
# A trailing "?" in the field name = optional (absent / null OK).
# ---------------------------------------------------------------------------
CUSTOMER = {
    "id": "str",
    "segment": SEGMENTS,
    "age_band": AGE_BANDS,
    "account_age_days": "int_nn",
    "last_active_days": "int_nn",
    "avg_monthly_out": "int_nn",
    "home_geo": "str",
}
COUNTERPARTY = {"account_id": "str", "bank": "str", "name": "str", "first_seen": "date_null"}
BENEFICIARY = {"account_id": "str", "bank": "str", "name": "str"}
MERCHANT = {"id": "str", "category": "str", "country": "str"}

# SESSION_START / RULES_UPDATE are handled by custom code (config / rules).
TYPE_SCHEMA: dict[str, dict] = {
    "SESSION_START": {"config": "custom"},
    "SESSION_END": {},
    "RULES_UPDATE": {"rules": "custom"},
    "ANALYST_VERDICT": {"ref_seq": "int_ge1", "verdict": VERDICTS},
    "BENEFICIARY_ADD": {"customer": CUSTOMER, "beneficiary": BENEFICIARY},
    "BILL_PAY": {"customer": CUSTOMER, "account_id": "str", "amount": "int_pos",
                 "biller_category": "str"},
    "CARD_TXN": {"customer": CUSTOMER, "account_id": "str", "amount": "int_pos",
                 "card_id": "str", "merchant": MERCHANT, "entry_mode": ENTRY_MODES},
    "DEVICE_CHANGE": {"customer": CUSTOMER, "old_device_id": "str", "new_device_id": "str"},
    "LOGIN": {"customer": CUSTOMER, "device_id": "str", "geo": "str", "success": "bool"},
    "MFS_CASHOUT": {"customer": CUSTOMER, "account_id": "str", "amount": "int_pos",
                    "agent_id": "str", "geo": "str", "memo?": "str"},
    "PASSWORD_RESET": {"customer": CUSTOMER, "device_id": "str", "method": "str"},
    "REMITTANCE_IN": {"customer": CUSTOMER, "account_id": "str", "amount": "int_pos",
                      "source_country": "str"},
    "SALARY_CREDIT": {"customer": CUSTOMER, "account_id": "str", "amount": "int_pos",
                      "source": "str"},
    "SIM_SWAP": {"customer": CUSTOMER},
    "TRANSFER": {"customer": CUSTOMER, "account_id": "str", "amount": "int_pos",
                 "rail": RAILS, "device_id": "str", "geo": "str",
                 "counterparty": COUNTERPARTY, "memo?": "str"},
}

# event.<path> keywords of the keyword table (everything else is missing).
EVENT_FIELD_PATHS = frozenset({
    "type", "amount", "account_id",
    "customer.id", "customer.segment", "customer.age_band",
    "customer.account_age_days", "customer.last_active_days",
    "customer.avg_monthly_out", "customer.home_geo",
    "geo", "device_id", "rail", "memo",
    "counterparty.account_id", "counterparty.bank", "counterparty.name",
    "counterparty.first_seen",
    "agent_id", "card_id",
    "merchant.id", "merchant.category", "merchant.country",
    "entry_mode", "biller_category", "source", "source_country", "success",
    "old_device_id", "new_device_id", "method",
    "beneficiary.account_id", "beneficiary.bank", "beneficiary.name",
    "ref_seq", "verdict",
})

BUILTIN_FACTS = (
    "account.balance", "txn.hour", "txn.geo_is_home",
    "txn.amount_pct_of_monthly_avg", "counterparty.is_new",
    "counterparty.first_seen_days", "counterparty.confirmed_fraud",
    "counterparty.mins_since_beneficiary_add",
)
BUILTIN_SET = frozenset(BUILTIN_FACTS)


# ---------------------------------------------------------------------------
# 49 features
# ---------------------------------------------------------------------------
def _fail(ev):  # login failed
    return ev.get("success") is False


def _ok(ev):  # login succeeded
    return ev.get("success") is True


def _is_int(v):
    return isinstance(v, int) and not isinstance(v, bool)


def _big(ev):
    a = ev.get("amount")
    return _is_int(a) and a >= 10000


def _small(ev):
    a = ev.get("amount")
    return _is_int(a) and a <= 100


def _new_cp(ev):
    cp = ev.get("counterparty")
    return not isinstance(cp, dict) or cp.get("first_seen") is None


OUT4 = frozenset({"TRANSFER", "MFS_CASHOUT", "CARD_TXN", "BILL_PAY"})


def _spec(kind, types, key, window=None, inc=False, target=None, filt=None, empty=0):
    return {"kind": kind, "types": frozenset(types), "key": key, "window": window,
            "inc": inc, "target": target, "filter": filt, "empty": empty}


FEATURE_SPECS: dict[str, dict] = {}


def _add(name, *a, **kw):
    FEATURE_SPECS["f." + name] = _spec(*a, **kw)


_add("agents_90m", "distinct", {"MFS_CASHOUT"}, "account_id", 90, True, "agent_id", None, 0)
_add("bills_20m", "count", {"BILL_PAY"}, "account_id", 20)
_add("card_30m", "count", {"CARD_TXN"}, "card_id", 30)
_add("card_cnt_5m", "count", {"CARD_TXN"}, "card_id", 5)
_add("card_count_10m", "count", {"CARD_TXN"}, "card_id", 10)
_add("card_max_120m", "max", {"CARD_TXN"}, "card_id", 120, True, "amount", None, None)
_add("card_max_30m", "max", {"CARD_TXN"}, "card_id", 30, False, "amount", None, None)
_add("card_txn_15m", "count", {"CARD_TXN"}, "card_id", 15)
_add("cash_count_60m", "count", {"MFS_CASHOUT"}, "customer.id", 60)
_add("cash_max_45m", "max", {"MFS_CASHOUT"}, "account_id", 45, False, "amount", None, None)
_add("cashouts_10m", "count", {"MFS_CASHOUT"}, "account_id", 10)
_add("cp_senders_30m", "distinct", {"TRANSFER"}, "counterparty.account_id", 30, True, "account_id")
_add("cust_amt_60m", "sum", {"TRANSFER", "LOGIN"}, "customer.id", 60, False, "amount")
_add("dev_big_60m", "count", {"TRANSFER", "MFS_CASHOUT"}, "device_id", 60, False, None, _big)
_add("dev_fail_30m", "count", {"LOGIN"}, "device_id", 30, False, None, _fail)
_add("dev_people_60m", "distinct", {"LOGIN", "TRANSFER"}, "device_id", 60, False, "customer.id")
_add("devices_60m", "distinct", {"LOGIN"}, "customer.id", 60, False, "device_id")
_add("failed_25m", "count", {"LOGIN"}, "customer.id", 25, False, None, _fail)
for _n in (20, 30, 45, 60):
    _add(f"failed_logins_{_n}m", "count", {"LOGIN"}, "customer.id", _n, False, None, _fail)
_add("last_memo", "last", {"TRANSFER"}, "account_id", None, False, "memo", None, None)
_add("last_out_memo", "last", {"TRANSFER", "MFS_CASHOUT"}, "account_id", None, False, "memo", None, None)
_add("last_reset_method", "last", {"PASSWORD_RESET"}, "customer.id", None, False, "method", None, None)
_add("mins_since_device_change", "mins_since", {"DEVICE_CHANGE"}, "customer.id", empty=None)
_add("mins_since_fail", "mins_since", {"LOGIN"}, "customer.id", filt=_fail, empty=None)
_add("mins_since_login", "mins_since", {"LOGIN"}, "customer.id", filt=_ok, empty=None)
_add("mins_since_out", "mins_since", OUT4, "account_id", empty=None)
_add("mins_since_reset", "mins_since", {"PASSWORD_RESET"}, "customer.id", empty=None)
_add("mins_since_sim_swap", "mins_since", {"SIM_SWAP"}, "customer.id", empty=None)
_add("new_device", "last", {"DEVICE_CHANGE"}, "customer.id", None, False, "new_device_id", None, None)
_add("out_cnt_60m", "count", OUT4, "account_id", 60)
for _n in (10, 15, 20, 25, 30):
    _add(f"out_count_{_n}m", "count", OUT4, "account_id", _n)
_add("out_new_sum_90m", "sum", {"TRANSFER"}, "account_id", 90, False, "amount", _new_cp)
_add("out_sum_30m_inc", "sum", OUT4, "account_id", 30, True, "amount")
for _n in (15, 30, 60, 90):
    _add(f"out_sum_{_n}m", "sum", OUT4, "account_id", _n, False, "amount")
_add("payers_60m", "distinct", {"TRANSFER"}, "counterparty.account_id", 60, False, "account_id")
_add("senders_15m", "distinct", {"TRANSFER"}, "counterparty.account_id", 15, True, "account_id")
_add("senders_to_cp_60m", "distinct", {"TRANSFER"}, "counterparty.account_id", 60, True, "account_id")
_add("small_card_10m", "count", {"CARD_TXN"}, "card_id", 10, False, None, _small)
_add("tr_max_60m", "max", {"TRANSFER"}, "account_id", 60, False, "amount", None, None)

assert len(FEATURE_SPECS) == 49, len(FEATURE_SPECS)
assert len(BUILTIN_FACTS) == 8
assert len(EVENT_FIELD_PATHS) == 36, len(EVENT_FIELD_PATHS)
