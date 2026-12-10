"""Built-in facts, the 49 night-history features, and fact lookup."""
from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import Any

from .constants import (
    BUILTIN_SET, EVENT_FIELD_PATHS, FEATURE_SPECS, MONEY_OUT,
)


def jtype(x: Any) -> str:
    if isinstance(x, bool):
        return "bool"
    if isinstance(x, int):
        return "int"
    if isinstance(x, str):
        return "str"
    if isinstance(x, list):
        return "list"
    return "other"


def get_path(d: Any, dotted: str) -> Any:
    cur = d
    for part in dotted.split("."):
        if not isinstance(cur, dict):
            return None
        cur = cur.get(part)
        if cur is None:
            return None
    return cur


def parse_ts(s: str) -> datetime:
    return datetime.fromisoformat(s)


def _is_int(v):
    return isinstance(v, int) and not isinstance(v, bool)


# ---------------------------------------------------------------------------
def compute_feature(name: str, history: list, ev: dict, t: datetime) -> Any:
    spec = FEATURE_SPECS[name]
    cur = get_path(ev, spec["key"])
    if cur is None:
        return None
    ckey = (jtype(cur), cur)
    types = spec["types"]
    filt = spec["filter"]
    window = spec["window"]
    lo = t - timedelta(minutes=window) if window is not None else None

    matches: list[tuple[datetime, dict]] = []
    for pt, pev in history:
        if pev.get("type") not in types:
            continue
        pk = get_path(pev, spec["key"])
        if pk is None or (jtype(pk), pk) != ckey:
            continue
        if filt is not None and not filt(pev):
            continue
        if lo is not None and not (lo <= pt <= t):
            continue
        matches.append((pt, pev))
    if spec["inc"] and ev.get("type") in types and (filt is None or filt(ev)):
        matches.append((t, ev))

    kind = spec["kind"]
    if kind == "count":
        return len(matches)
    if kind == "sum":
        return sum(m[1]["amount"] for m in matches if _is_int(m[1].get("amount")))
    if kind == "max":
        vals = [get_path(m[1], spec["target"]) for m in matches]
        vals = [v for v in vals if _is_int(v)]
        return max(vals) if vals else None
    if kind == "distinct":
        s = set()
        for _, m in matches:
            v = get_path(m, spec["target"])
            if v is not None:
                s.add((jtype(v), v))
        return len(s)
    if not matches:
        return None
    pt, pev = matches[-1]
    if kind == "last":
        return get_path(pev, spec["target"])
    if kind == "mins_since":
        return int((t - pt).total_seconds()) // 60
    return None


def compute_builtin(name: str, session: Any, ev: dict, t: datetime) -> Any:
    etype = ev.get("type")
    if name.startswith("counterparty."):
        if etype != "TRANSFER":
            return None
        cp = ev.get("counterparty")
        if not isinstance(cp, dict):
            return None
        if name == "counterparty.is_new":
            return cp.get("first_seen") is None
        if name == "counterparty.first_seen_days":
            fs = cp.get("first_seen")
            if fs is None:
                return None
            return (date.fromisoformat(ev["ts"][:10]) - date.fromisoformat(fs)).days
        if name == "counterparty.confirmed_fraud":
            return cp.get("account_id") in session.fraud_payees
        if name == "counterparty.mins_since_beneficiary_add":
            cid = get_path(ev, "customer.id")
            cpa = cp.get("account_id")
            if cid is None or cpa is None:
                return None
            for pt, pev in reversed(session.history):
                if pev.get("type") != "BENEFICIARY_ADD":
                    continue
                if get_path(pev, "customer.id") == cid and \
                        get_path(pev, "beneficiary.account_id") == cpa:
                    return int((t - pt).total_seconds()) // 60
            return None
        return None
    if etype not in MONEY_OUT:
        return None
    if name == "account.balance":
        return session.accounts.get(ev.get("account_id"))
    if name == "txn.hour":
        return int(ev["ts"][11:13])
    if name == "txn.geo_is_home":
        if etype not in ("TRANSFER", "MFS_CASHOUT"):
            return None
        geo = ev.get("geo")
        home = get_path(ev, "customer.home_geo")
        if geo is None or home is None:
            return None
        return geo == home
    if name == "txn.amount_pct_of_monthly_avg":
        amt = ev.get("amount")
        avg = get_path(ev, "customer.avg_monthly_out")
        if not _is_int(amt) or not _is_int(avg):
            return None
        return (amt * 100) // max(1, avg)
    return None


def lookup(name: str, session: Any, ev: dict, t: datetime, cache: dict) -> Any:
    if name in cache:
        return cache[name]
    if name.startswith("event."):
        path = name[6:]
        val = get_path(ev, path) if path in EVENT_FIELD_PATHS else None
    elif name in BUILTIN_SET:
        val = compute_builtin(name, session, ev, t)
    elif name in FEATURE_SPECS:
        val = compute_feature(name, session.history, ev, t)
    else:
        val = None
    cache[name] = val
    return val


def collect_fact_names(rules: list) -> list[str]:
    """Built-in + feature names read anywhere in enabled rules (first-seen order)."""
    seen: dict[str, None] = {}

    def walk(c):
        if not isinstance(c, dict):
            return
        if "all" in c and isinstance(c["all"], list):
            for x in c["all"]:
                walk(x)
        elif "any" in c and isinstance(c["any"], list):
            for x in c["any"]:
                walk(x)
        elif "not" in c:
            walk(c["not"])
        elif "fact" in c:
            n = c["fact"]
            if isinstance(n, str) and (n in BUILTIN_SET or n in FEATURE_SPECS):
                seen.setdefault(n, None)

    for r in rules:
        walk(r["when"])
    return list(seen)
