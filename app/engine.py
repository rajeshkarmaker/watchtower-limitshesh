"""Rule evaluation and the per-event decision pipeline."""
from __future__ import annotations

import json
import logging
import unicodedata
from typing import Any

from . import compiler
from .constants import MONEY_IN, MONEY_OUT, ack
from .features import collect_fact_names, jtype, lookup, parse_ts
from .validation import sanitize

log = logging.getLogger("watchtower.engine")


# ---------------------------------------------------------------------------
# condition evaluation (never raises, always returns bool)
# ---------------------------------------------------------------------------
def _same(a: Any, b: Any) -> bool:
    return jtype(a) == jtype(b) and a == b


def eval_leaf(fv: Any, op: Any, v: Any) -> bool:
    if op == "is_missing":
        return fv is None
    if fv is None:
        return False
    if op == "eq":
        return _same(fv, v)
    if op == "neq":
        return jtype(fv) == jtype(v) and fv != v
    if op in ("gt", "gte", "lt", "lte"):
        if jtype(fv) != "int" or jtype(v) != "int":
            return False
        if op == "gt":
            return fv > v
        if op == "gte":
            return fv >= v
        if op == "lt":
            return fv < v
        return fv <= v
    if op == "in":
        if not isinstance(v, list):
            return False
        return any(_same(fv, e) for e in v)
    if op == "not_in":
        if not isinstance(v, list):
            return False
        return not any(_same(fv, e) for e in v)
    if op == "contains_any":
        if not isinstance(fv, str) or not isinstance(v, list):
            return False
        hay = unicodedata.normalize("NFC", fv).lower()
        for e in v:
            if isinstance(e, str) and unicodedata.normalize("NFC", e).lower() in hay:
                return True
        return False
    return False


def eval_cond(c: Any, getter) -> bool:
    try:
        if not isinstance(c, dict):
            return False
        if "all" in c:
            xs = c["all"]
            return isinstance(xs, list) and all(eval_cond(x, getter) for x in xs)
        if "any" in c:
            xs = c["any"]
            return isinstance(xs, list) and any(eval_cond(x, getter) for x in xs)
        if "not" in c:
            return not eval_cond(c["not"], getter)
        if "fact" in c:
            name = c["fact"]
            if not isinstance(name, str):
                return False
            return eval_leaf(getter(name), c.get("op"), c.get("value"))
    except Exception:  # pragma: no cover - defensive
        log.exception("eval_cond failure")
    return False


# ---------------------------------------------------------------------------
def _resp(decision, reasons, matched, actions, balance=None, facts=None, expl=None):
    body = {"decision": decision, "reason_codes": reasons,
            "matched_rules": matched, "actions": actions}
    if balance is not None:
        body["balance_after"] = balance
    if facts is not None:
        body["facts"] = facts
    if expl is not None:
        body["explanation"] = expl
    return body


def _explain(decision, matched, reasons, facts, note=""):
    by = ", ".join(matched) if matched else "default"
    s = f"{decision} by {by} ({', '.join(reasons)})"
    if note:
        s += f" [{note}]"
    if facts:
        s += "; facts: " + ", ".join(
            f"{k}={json.dumps(v, ensure_ascii=False)}" for k, v in facts.items())
    return s + "."


def _run_rules(session, ev, t) -> tuple[str, list, list, dict, list]:
    rs = session.ruleset
    names = collect_fact_names(rs.rules)
    cache: dict = {}
    facts = {n: lookup(n, session, ev, t, cache) for n in names}
    getter = lambda n: lookup(n, session, ev, t, cache)  # noqa: E731

    matched_ids: list[str] = []
    matched: list[dict] = []
    for r in rs.rules:
        if eval_cond(r["when"], getter):
            matched_ids.append(r["id"])
            matched.append(r)
            if r["stop"]:
                break
    if not matched:
        return rs.default_decision, [rs.default_reason], [], facts, []
    decs = {r["then"]["decision"] for r in matched}
    decision = "DECLINE" if "DECLINE" in decs else "HOLD" if "HOLD" in decs else "APPROVE"
    reasons: list[str] = []
    for r in matched:
        rc = r["then"]["reason"]
        if rc != "NONE" and rc not in reasons:
            reasons.append(rc)
    if not reasons:
        reasons = ["NONE"]
    return decision, reasons, matched_ids, facts, matched


def _money_out(session, ev, t, seq) -> dict:
    acct = ev["account_id"]
    amount = ev["amount"]
    balance = session.accounts[acct]

    if acct in session.frozen:
        return _resp("DECLINE", ["ACCOUNT_FROZEN"], [], [], balance,
                     expl="DECLINE: account is frozen.")
    if balance < amount:
        return _resp("DECLINE", ["INSUFFICIENT_FUNDS"], [], [], balance,
                     expl="DECLINE: insufficient funds.")

    decision, reasons, matched_ids, facts, matched = _run_rules(session, ev, t)
    note = ""
    if decision == "HOLD":
        bucket = ev["ts"][:13]
        if session.holds_used.get(bucket, 0) >= session.hold_cap:
            decision = "APPROVE"
            reasons = ["HOLD_CAPACITY_EXCEEDED"]
            note = "analyst hold capacity used up this hour"
        else:
            session.holds_used[bucket] = session.holds_used.get(bucket, 0) + 1

    actions: list = []
    if decision == "DECLINE" and any(
            r["then"]["decision"] == "DECLINE" and r["then"]["freeze"] for r in matched):
        actions = [{"type": "FREEZE", "account_id": acct}]
        session.frozen.add(acct)

    internal = ev["type"] == "TRANSFER" and ev.get("rail") == "INTERNAL"
    receiver = ev["counterparty"]["account_id"] if internal else None
    if decision == "APPROVE":
        session.accounts[acct] -= amount
        if internal:
            session.accounts[receiver] += amount
    elif decision == "HOLD":
        session.accounts[acct] -= amount
        session.holds[seq] = {"account_id": acct, "amount": amount, "is_internal": internal,
                              "receiver": receiver, "resolved": False}
    return _resp(decision, reasons, matched_ids, actions, session.accounts[acct], facts,
                 _explain(decision, matched_ids, reasons, facts, note))


def _verdict(session, ev) -> None:
    ref = ev["ref_seq"]
    verdict = ev["verdict"]
    hold = session.holds.get(ref)
    if hold is not None and not hold["resolved"]:
        hold["resolved"] = True
        if verdict == "FRAUD":
            session.accounts[hold["account_id"]] += hold["amount"]
        elif hold["is_internal"]:
            session.accounts[hold["receiver"]] += hold["amount"]
    if verdict == "FRAUD":
        ref_ev = session.processed.get(ref)
        if ref_ev is not None and ref_ev.get("type") == "TRANSFER":
            cp = ref_ev.get("counterparty")
            if isinstance(cp, dict) and cp.get("account_id") is not None:
                session.fraud_payees.add(cp["account_id"])


async def process(session, raw_event: dict) -> tuple[int, dict]:
    """Execute one in-turn event. Appends it to history. Returns (status, body)."""
    etype = raw_event["type"]
    seq = raw_event["seq"]
    ev = sanitize(raw_event)
    t = parse_ts(ev["ts"])
    status, body = 200, None

    if etype == "SESSION_START":
        try:
            session.ruleset = await compiler.compile_ruleset(raw_event["config"]["rules"])
            body = ack()
        except compiler.CompilationError as exc:
            log.error("SESSION_START compilation failed sid=%s: %s", session.sid, exc)
            status, body = 422, {"error": "COMPILATION_FAILED"}
    elif etype == "RULES_UPDATE":
        try:
            session.ruleset = await compiler.compile_ruleset(raw_event["rules"])
            body = ack()
        except compiler.CompilationError as exc:
            log.error("RULES_UPDATE compilation failed sid=%s seq=%s: %s", session.sid, seq, exc)
            status, body = 422, {"error": "COMPILATION_FAILED"}
    elif etype == "ANALYST_VERDICT":
        _verdict(session, ev)
        body = ack()
    elif etype in MONEY_IN:
        acct = ev["account_id"]
        session.accounts[acct] += ev["amount"]
        body = _resp("APPROVE", ["NONE"], [], [], session.accounts[acct],
                     expl="APPROVE incoming credit.")
    elif etype in MONEY_OUT:
        body = _money_out(session, ev, t, seq)
        session.decisions[seq] = body["decision"]
    else:
        body = ack()

    session.history.append((t, ev))
    session.processed[seq] = ev
    return status, body
