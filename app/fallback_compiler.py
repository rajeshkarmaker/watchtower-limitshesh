"""Deterministic Rule Language §1.7 fallback compiler used when all Gemini endpoints return 503/429."""
from __future__ import annotations

import re
from typing import Any


# Phrases containing internal "and"/"or" that must NOT be split as boolean connectives.
_PROTECTED_PHRASES = (
    "transfers, mfs cash-outs, card payments or bill payments",
    "transfers, mfs cash-outs, card payments, or bill payments",
    "a transfer, mfs cash-out, card payment or bill payment",
    "a transfer, mfs cash-out, card payment, or bill payment",
    "transfer, mfs cash-out, card payment or bill payment",
    "transfers or mfs cash-outs",
    "transfer or mfs cash-out",
    "transfers or logins",
    "transfer or login",
    "logins or transfers",
    "login or transfer",
    "missing or null",
    "city or district",
    "online or at a point of sale",
    "at this bank or another",
    "sms_otp or call_center",
)


def _protect_quotes(text: str) -> tuple[str, list[str]]:
    quotes: list[str] = []

    def _repl(m: re.Match) -> str:
        idx = len(quotes)
        val = m.group(1) if m.group(1) is not None else m.group(2)
        quotes.append(val)
        return f" __Q{idx}__ "

    out = re.sub(r'"([^"]*)"|\u201c([^\u201d]*)\u201d', _repl, text)
    return out, quotes


def _extract_condition_span(text: str) -> str:
    """Isolate the condition portion from a §1.7 spoken rule sentence (with __Qi__ placeholders)."""
    s = text.strip()
    # Remove trailing "Once that matches, don't check..." or "and don't check..." / "and keep checking..."
    s = re.sub(
        r"\.\s*(?:once\s+that\s+matches,\s*)?(?:don['\u2019]t\s+check\s+any\s+further\s+rules|keep\s+checking\s+the\s+rest)\.?\s*$",
        "",
        s,
        flags=re.I,
    )

    # Outcome-first pattern: "<Outcome> when <condition>" or "<Outcome> if <condition>"
    m_when = re.match(
        r"^(?:approve|hold|decline)\b.*?\b(?:when|if)\s+(.+)$",
        s,
        flags=re.I | re.S,
    )
    if m_when:
        cond = m_when.group(1).strip()
        cond = re.sub(
            r",?\s*and\s+(?:don['\u2019]t\s+check\s+any\s+further\s+rules|keep\s+checking\s+the\s+rest)\.?\s*$",
            "",
            cond,
            flags=re.I,
        )
        return cond.rstrip(".").strip()

    # Condition-first pattern: "If/When <condition>, then <outcome>" or "If <condition>, approve/hold/decline..."
    s = re.sub(r"^(?:if|when)\s+", "", s, flags=re.I)
    m_then = re.split(
        r",?\s+then\s+(?:approve|hold|decline)\b|,\s*(?:approve|hold|decline)\s+it\b",
        s,
        maxsplit=1,
        flags=re.I,
    )
    cond = m_then[0].strip()
    return cond.rstrip(".").strip()


def _mask_protected(s: str) -> tuple[str, dict[str, str]]:
    masks: dict[str, str] = {}
    out = s
    # Protect "X or more", "X or less"
    def _num_bound(m: re.Match) -> str:
        tok = f"__BND{len(masks)}__"
        masks[tok] = m.group(0)
        return tok

    out = re.sub(
        r"(-?\d+)\s+(?:taka\s+|minutes?\s+(?:ago\s+)?|days?\s+(?:ago\s+)?|times?\s+)?or\s+(?:more|less)",
        _num_bound,
        out,
        flags=re.I,
    )
    out = re.sub(r"\baged\s+60\s+or\s+more\b", lambda m: _store(masks, m.group(0)), out, flags=re.I)

    for p in _PROTECTED_PHRASES:
        pat = re.compile(re.escape(p), flags=re.I)
        out = pat.sub(lambda m: _store(masks, m.group(0)), out)
    return out, masks


def _store(masks: dict[str, str], val: str) -> str:
    tok = f"__MSK{len(masks)}__"
    masks[tok] = val
    return tok


def _unmask(s: str, masks: dict[str, str]) -> str:
    out = s
    # Reverse order in case of nested masks
    for k, v in reversed(list(masks.items())):
        out = out.replace(k, v)
    return out


def _split_top(s: str, sep_re: str) -> list[str]:
    parts = [p.strip(" ,;.") for p in re.split(sep_re, s, flags=re.I) if p.strip(" ,;.")]
    return parts


def _parse_condition(raw: str, quotes: list[str], depth: int = 0) -> dict:
    if depth > 10:
        raise ValueError("fallback condition too deep")
    s = raw.strip().strip(".;")
    s = re.sub(r"^(?:on\s+top\s+of\s+(?:both|all)\s+of\s+those\s*,?\s*)", "", s, flags=re.I).strip()

    # Empty groups
    if re.search(r"\ball\s+of\s+an\s+empty\s+list\s+of\s+conditions\b", s, flags=re.I):
        return {"all": []}
    if re.search(r"\bany\s+(?:one\s+)?of\s+an\s+empty\s+list\s+of\s+conditions\b", s, flags=re.I):
        return {"any": []}

    # Negation group: "it is not the case that ..."
    m_not = re.match(r"^it\s+is\s+not\s+the\s+case\s+that\s+(.+)$", s, flags=re.I | re.S)
    if m_not:
        return {"not": _parse_condition(m_not.group(1), quotes, depth + 1)}

    # Explicit header groups:
    # "three things come together: A, B, and C" / "all of these: ..." / "two things: ..."
    m_all_hdr = re.match(
        r"^(?:(?:\w+\s+)?things?(?:\s+come\s+together)?|all\s+of\s+these(?:\s+are\s+met)?)\s*:\s*(.+)$",
        s,
        flags=re.I | re.S,
    )
    if m_all_hdr:
        inner = m_all_hdr.group(1)
        return _split_group(inner, "all", quotes, depth + 1)

    m_any_hdr = re.match(
        r"^any\s+(?:one\s+)?of\s+these(?:\s+is\s+met)?\s*:\s*(.+)$",
        s,
        flags=re.I | re.S,
    )
    if m_any_hdr:
        inner = m_any_hdr.group(1)
        return _split_group(inner, "any", quotes, depth + 1)

    # "either A or B" (only when it spans the whole clause)
    if re.match(r"^either\b", s, flags=re.I):
        body = re.sub(r"^either\s+", "", s, flags=re.I)
        masked, masks = _mask_protected(body)
        # Do not split if ", and " appears outside "either ... or ..."
        or_parts = _split_top(masked, r",?\s+\bor\b\s+")
        if len(or_parts) >= 2:
            return {"any": [_parse_condition(_unmask(p, masks), quotes, depth + 1) for p in or_parts]}

    # "both A and B"
    if re.match(r"^both\b", s, flags=re.I):
        body = re.sub(r"^both\s+", "", s, flags=re.I)
        masked, masks = _mask_protected(body)
        and_parts = _split_top(masked, r",?\s+\band\b\s+")
        if len(and_parts) >= 2:
            return {"all": [_parse_condition(_unmask(p, masks), quotes, depth + 1) for p in and_parts]}

    # General top-level conjunction / disjunction
    masked, masks = _mask_protected(s)
    # Protect list tails after "any of these, ignoring case:", "one of these:", "none of these:", "one of:", "none of:"
    list_tail_m = re.search(
        r"\b(?:contains\s+any\s+of\s+these,?\s*ignoring\s+case|is\s+one\s+of(?:\s+these)?|is\s+none\s+of(?:\s+these)?)\s*:?\s*(.+)$",
        masked,
        flags=re.I,
    )
    if list_tail_m and not re.search(r",\s+and\s+\b(?:the|their|this|it|whether|customer|account|amount|memo|merchant|payee|card|device)\b", list_tail_m.group(1), flags=re.I):
        # Entire remaining string is a single list-operator leaf unless followed by ", and <new clause>"
        tok = _store(masks, list_tail_m.group(1))
        masked = masked[: list_tail_m.start(1)] + tok

    # Check top-level ", and " / " and "
    if re.search(r"\band\b", masked, flags=re.I):
        # Split on ", and " first, or " and " when joining clauses
        parts = _split_top(masked, r",\s*and\s+|\s+and\s+")
        if len(parts) >= 2:
            return {"all": [_parse_condition(_unmask(p, masks), quotes, depth + 1) for p in parts]}

    if re.search(r"\bor\b", masked, flags=re.I):
        parts = _split_top(masked, r",\s*or\s+|\s+or\s+")
        if len(parts) >= 2:
            return {"any": [_parse_condition(_unmask(p, masks), quotes, depth + 1) for p in parts]}

    return _parse_leaf(_unmask(masked, masks), quotes)


def _split_group(inner: str, mode: str, quotes: list[str], depth: int) -> dict:
    masked, masks = _mask_protected(inner)
    # Protect "either ... or ..." sub-clauses from comma splitting
    def _mask_either(m: re.Match) -> str:
        return _store(masks, m.group(0))

    masked = re.sub(r"\beither\b.+?(?=(?:,\s*and\b|;\s*|$))", _mask_either, masked, flags=re.I)
    masked = re.sub(r"\bboth\b.+?(?=(?:,\s*or\b|;\s*|$))", _mask_either, masked, flags=re.I)

    if mode == "all":
        parts = _split_top(masked, r";\s*|,\s*and\s+|,\s+(?=(?:the|their|this|it|it's|whether|either|both|all|any)\b)|\s+and\s+")
    else:
        parts = _split_top(masked, r";\s*|,\s*or\s+|,\s+(?=(?:the|their|this|it|it's|whether|either|both|all|any)\b)|\s+or\s+")
    if len(parts) == 1:
        return _parse_condition(_unmask(parts[0], masks), quotes, depth + 1)
    return {mode: [_parse_condition(_unmask(p, masks), quotes, depth + 1) for p in parts]}


# ---------------------------------------------------------------------------
# Leaf parsing: map §1.7 spoken English phrase -> {"fact", "op", "value"}
# ---------------------------------------------------------------------------
def _resolve_scalar(token: str, quotes: list[str]) -> Any:
    t = token.strip().strip(".,;")
    m_num = re.match(r"^the\s+number\s+(-?\d+)\b", t, flags=re.I)
    if m_num:
        return int(m_num.group(1))
    m_str = re.match(r"^the\s+string\s+__Q(\d+)__$", t, flags=re.I)
    if m_str:
        return quotes[int(m_str.group(1))]
    m_q = re.match(r"^__Q(\d+)__$", t)
    if m_q:
        return quotes[int(m_q.group(1))]
    low = t.lower()
    if low == "true":
        return True
    if low == "false":
        return False
    if low == "null":
        return None
    m_int = re.match(r"^(-?\d+)(?:\s*(?:taka|minutes?|days?|times?|percent|%))?$", t, flags=re.I)
    if m_int:
        return int(m_int.group(1))
    # Plain-word published enums
    enum_map = {
        "rtgs": "RTGS", "npsb": "NPSB", "beftn": "BEFTN", "internal": "INTERNAL",
        "student": "STUDENT", "salaried": "SALARIED", "business": "BUSINESS",
        "elderly": "ELDERLY", "expat_family": "EXPAT_FAMILY", "expat family": "EXPAT_FAMILY",
        "general": "GENERAL", "online": "ONLINE", "pos": "POS", "point of sale": "POS",
        "fraud": "FRAUD", "legit": "LEGIT", "60+": "60+",
        "18-25": "18-25", "26-35": "26-35", "36-45": "36-45", "46-59": "46-59",
    }
    if low in enum_map:
        return enum_map[low]
    raise ValueError(f"cannot parse scalar value: {token!r}")


def _resolve_list(tail: str, quotes: list[str]) -> list[Any]:
    items: list[Any] = []
    # Split by comma / "or" / "and" outside placeholders
    raw_tokens = [x.strip(" ,;.") for x in re.split(r",|\bor\b|\band\b", tail) if x.strip(" ,;.")]
    for tok in raw_tokens:
        items.append(_resolve_scalar(tok, quotes))
    return items


def _identify_fact(subj: str) -> str:
    s = subj.lower().strip()

    # Windowed features (f.*)
    m_win = re.search(r"\b(\d+)\s+minutes?\b", s)
    if m_win or any(w in s for w in ("latest", "last", "minutes since", "minutes ago", "was swapped", "password was reset", "device was changed", "moved the account")):
        w = int(m_win.group(1)) if m_win else None
        inc = bool(re.search(r"\b(?:including\s+this|counting\s+this|current\s+event\s+also\s+counts|also\s+counts)\b", s))

        # SIM swap mins
        if "sim" in s and "swap" in s:
            return "f.mins_since_sim_swap"
        # Beneficiary add mins (built-in!)
        if "beneficiary" in s or ("saved" in s and "payee" in s):
            return "counterparty.mins_since_beneficiary_add"
        # Device change
        if "device change" in s or "device was changed" in s or ("moved" in s and "device" in s):
            if "device" in s and ("after" in s or "new device" in s) and "minute" not in s:
                return "f.new_device"
            return "f.mins_since_device_change"
        if "new device" in s and ("latest" in s or "last" in s or "earlier" in s):
            return "f.new_device"
        # Password reset
        if "password" in s and "reset" in s:
            if "method" in s or "how" in s:
                return "f.last_reset_method"
            return "f.mins_since_reset"
        # Latest memos
        if "memo" in s and ("latest" in s or "last" in s or "earlier" in s):
            if "cash-out" in s or "cash out" in s or "mfs" in s:
                return "f.last_out_memo"
            return "f.last_memo"

        # Windowed logins
        if "log in" in s or "login" in s or "logged in" in s:
            if "different" in s or "distinct" in s:
                if "customer" in s or "people" in s:
                    return "f.dev_people_60m" if w == 60 and not inc else f"f.unknown_dev_people_{w}m"
                return "f.devices_60m" if w == 60 and not inc else f"f.unknown_devices_{w}m"
            if "sum" in s or "total" in s:
                return "f.cust_amt_60m" if w == 60 and not inc else f"f.unknown_cust_amt_{w}m"
            if w is None:
                if "fail" in s or "unsuccessful" in s or "false" in s:
                    return "f.mins_since_fail"
                return "f.mins_since_login"
            if "device" in s and "same device" in s:
                return "f.dev_fail_30m" if w == 30 and not inc else f"f.unknown_dev_fail_{w}m"
            if w == 25 and not inc:
                return "f.failed_25m"
            if w in (20, 30, 45, 60) and not inc:
                return f"f.failed_logins_{w}m"
            return f"f.unknown_failed_logins_{w}m"

        # Outgoing payments (4 kinds)
        if "outgoing payment" in s or ("transfer" in s and "card payment" in s and "bill payment" in s):
            if w is None:
                return "f.mins_since_out"
            if "sum" in s or "total" in s:
                if w == 30 and inc:
                    return "f.out_sum_30m_inc"
                if w in (15, 30, 60, 90) and not inc:
                    return f"f.out_sum_{w}m"
                return f"f.unknown_out_sum_{w}m"
            if w == 60 and not inc:
                return "f.out_cnt_60m"
            if w in (10, 15, 20, 25, 30) and not inc:
                return f"f.out_count_{w}m"
            return f"f.unknown_out_count_{w}m"

        # Card payments
        if "card payment" in s or "same card" in s:
            if "largest" in s or "maximum" in s or "max" in s or "highest" in s:
                if w == 120 and inc:
                    return "f.card_max_120m"
                if w == 30 and not inc:
                    return "f.card_max_30m"
                return f"f.unknown_card_max_{w}m"
            if "100" in s or "small" in s:
                return "f.small_card_10m" if w == 10 and not inc else f"f.unknown_small_card_{w}m"
            cmap = {5: "f.card_cnt_5m", 10: "f.card_count_10m", 15: "f.card_txn_15m", 30: "f.card_30m"}
            if w in cmap and not inc:
                return cmap[w]
            return f"f.unknown_card_count_{w}m"

        # Bill payments
        if "bill payment" in s:
            return "f.bills_20m" if w == 20 and not inc else f"f.unknown_bills_{w}m"

        # MFS cash-outs (and transfers+cashouts on device)
        if "cash-out" in s or "cash out" in s or "mfs" in s:
            if "device" in s and ("10000" in s or "transfer" in s):
                return "f.dev_big_60m" if w == 60 and not inc else f"f.unknown_dev_big_{w}m"
            if "agent" in s and ("different" in s or "distinct" in s):
                return "f.agents_90m" if w == 90 and inc else f"f.unknown_agents_{w}m"
            if "largest" in s or "maximum" in s or "max" in s:
                return "f.cash_max_45m" if w == 45 and not inc else f"f.unknown_cash_max_{w}m"
            if "customer" in s and "account" not in s:
                return "f.cash_count_60m" if w == 60 and not inc else f"f.unknown_cash_count_{w}m"
            return "f.cashouts_10m" if w == 10 and not inc else f"f.unknown_cashouts_{w}m"

        # Transfers
        if "transfer" in s or "payee" in s or "sender" in s:
            if "different" in s or "distinct" in s:
                if w == 30 and inc:
                    return "f.cp_senders_30m"
                if w == 15 and inc:
                    return "f.senders_15m"
                if w == 60 and inc:
                    return "f.senders_to_cp_60m"
                if w == 60 and not inc:
                    return "f.payers_60m"
                return f"f.unknown_senders_{w}m"
            if "never paid" in s or "first_seen" in s or "new payee" in s or "missing or null" in s:
                return "f.out_new_sum_90m" if w == 90 and not inc else f"f.unknown_out_new_sum_{w}m"
            if "largest" in s or "maximum" in s or "max" in s:
                return "f.tr_max_60m" if w == 60 and not inc else f"f.unknown_tr_max_{w}m"

    # Built-in facts (8)
    if "balance" in s or "still spend" in s:
        return "account.balance"
    if "hour" in s and ("dhaka" in s or "clock" in s or "happened" in s):
        return "txn.hour"
    if ("usual city" in s or "usual district" in s or "home" in s) and ("same" in s or "whether" in s or "made in" in s):
        return "txn.geo_is_home"
    if ("percent" in s or "%" in s or "ratio" in s or "percentage" in s) and "monthly" in s:
        return "txn.amount_pct_of_monthly_avg"
    if ("never paid" in s or "payee is new" in s or "new payee" in s) and "minute" not in s:
        return "counterparty.is_new"
    if ("days ago" in s or "how many days" in s) and ("first paid" in s or "payee" in s):
        return "counterparty.first_seen_days"
    if "confirmed" in s and "fraud" in s:
        return "counterparty.confirmed_fraud"
    if "beneficiary" in s and "minute" in s:
        return "counterparty.mins_since_beneficiary_add"

    # Event fields (36)
    if "merchant" in s:
        if "country" in s:
            return "event.merchant.country"
        if "category" in s or "sells" in s:
            return "event.merchant.category"
        return "event.merchant.id"
    if "beneficiary" in s or "saved payee" in s:
        if "bank" in s:
            return "event.beneficiary.bank"
        if "name" in s:
            return "event.beneficiary.name"
        return "event.beneficiary.account_id"
    if "payee" in s or "counterparty" in s:
        if "first paid" in s or "date" in s:
            return "event.counterparty.first_seen"
        if "bank" in s:
            return "event.counterparty.bank"
        if "name" in s:
            return "event.counterparty.name"
        return "event.counterparty.account_id"
    if "segment" in s:
        return "event.customer.segment"
    if "age band" in s or "aged" in s:
        return "event.customer.age_band"
    if "account was opened" in s or "account age" in s:
        return "event.customer.account_age_days"
    if "last active" in s or "inactive" in s or "last activity" in s:
        return "event.customer.last_active_days"
    if "average monthly" in s or "monthly outgoing" in s:
        return "event.customer.avg_monthly_out"
    if "usual city" in s or "usual district" in s or "home city" in s:
        return "event.customer.home_geo"
    if "customer" in s and ("id" in s or s in ("the customer", "customer")):
        return "event.customer.id"
    if "rail" in s:
        return "event.rail"
    if "memo" in s:
        return "event.memo"
    if "agent" in s:
        return "event.agent_id"
    if "entry mode" in s or "how the card was used" in s:
        return "event.entry_mode"
    if "card" in s:
        return "event.card_id"
    if "biller" in s or "kind of bill" in s:
        return "event.biller_category"
    if "remittance" in s and "country" in s or "came from" in s:
        return "event.source_country"
    if "who paid the salary" in s or "salary source" in s:
        return "event.source"
    if "old device" in s or "device before" in s:
        return "event.old_device_id"
    if "new device" in s or "device after" in s:
        return "event.new_device_id"
    if "device" in s:
        return "event.device_id"
    if "method" in s or "how the password was reset" in s:
        return "event.method"
    if "where this event was made" in s or "city" in s or "place" in s or "district" in s:
        return "event.geo"
    if "login worked" in s or "login succeeded" in s:
        return "event.success"
    if "verdict" in s and "seq" in s:
        return "event.ref_seq"
    if "verdict" in s:
        return "event.verdict"
    if "account" in s and "amount" not in s:
        return "event.account_id"
    if "amount" in s:
        return "event.amount"
    if "event type" in s or "kind of event" in s:
        return "event.type"

    # Undefined feature fallback (Section 1.6 item 5: emit f.unknown_<slug>)
    slug = re.sub(r"[^a-z0-9]+", "_", s).strip("_")[:32] or "metric"
    return f"f.unknown_{slug}"


def _parse_leaf(clause: str, quotes: list[str]) -> dict:
    s = clause.strip().strip(".,;")
    low = s.lower()

    # Implicit whole-clause idioms (§1.7 published enum / built-in idioms)
    # 1. "the customer's SIM was swapped 60 minutes ago or less" / "latest SIM swap was 60 minutes ago or less"
    m_sim_ago = re.search(r"sim\s+(?:was\s+swapped|swap\s+was)\s+(\d+)\s+minutes?\s+(?:ago\s+)?or\s+(less|more)", low)
    if m_sim_ago:
        op = "lte" if m_sim_ago.group(2) == "less" else "gte"
        return {"fact": "f.mins_since_sim_swap", "op": op, "value": int(m_sim_ago.group(1))}

    # 2. "the customer has failed to log in 2 or more times in the 45 minutes before this event"
    m_flog = re.search(
        r"failed\s+to\s+log\s+in\s+(?:(at\s+least|no\s+more\s+than|more\s+than|less\s+than)\s+)?(-?\d+)\s*(?:(or\s+more|or\s+less)\s+)?times?.*?\b(\d+)\s+minutes?",
        low,
    )
    if m_flog:
        op = _bound_op(m_flog.group(1), m_flog.group(3))
        fact = _identify_fact(s)
        return {"fact": fact, "op": op, "value": int(m_flog.group(2))}

    # 3. "the account has already sent / made [at least] 1 [or more] outgoing payments (...) in the 10 minutes before this one"
    m_verb_cnt = re.search(
        r"\b(?:sent|made)\s+(?:(at\s+least|no\s+more\s+than|more\s+than|less\s+than)\s+)?(-?\d+)\s*(?:(or\s+more|or\s+less)\s+)?(.+)$",
        s,
        flags=re.I,
    )
    if m_verb_cnt and (m_verb_cnt.group(1) or m_verb_cnt.group(3)):
        op = _bound_op(m_verb_cnt.group(1), m_verb_cnt.group(3))
        fact = _identify_fact(m_verb_cnt.group(4))
        return {"fact": fact, "op": op, "value": int(m_verb_cnt.group(2))}

    # 4. Implicit built-in booleans
    if ("never paid before" in low or "payee is new" in low) and not re.search(r"\b(?:equals|equal\s+to|number|string|false)\b", low):
        return {"fact": "counterparty.is_new", "op": "eq", "value": True}
    if "confirmed" in low and "fraud" in low and not re.search(r"\b(?:equals|false|number)\b", low):
        return {"fact": "counterparty.confirmed_fraud", "op": "eq", "value": True}
    if ("made in" in low or "is in" in low) and ("usual city" in low or "usual district" in low):
        return {"fact": "txn.geo_is_home", "op": "eq", "value": True}

    # 5. Plain-word enum idioms
    m_rail = re.search(r"\bsent\s+(?:by|over|via)\s+(rtgs|npsb|beftn|internal)\b", low)
    if m_rail:
        return {"fact": "event.rail", "op": "eq", "value": m_rail.group(1).upper()}
    if re.search(r"\bpaid\s+online\b|\bused\s+online\b", low):
        return {"fact": "event.entry_mode", "op": "eq", "value": "ONLINE"}
    if re.search(r"\bat\s+a\s+point\s+of\s+sale\b", low):
        return {"fact": "event.entry_mode", "op": "eq", "value": "POS"}
    if re.search(r"\belderly\s+customers?\b|\bcustomer\s+is\s+elderly\b", low):
        return {"fact": "event.customer.segment", "op": "eq", "value": "ELDERLY"}
    if re.search(r"\baged\s+60\s+or\s+more\b", low):
        return {"fact": "event.customer.age_band", "op": "eq", "value": "60+"}
    for phrase, et in (
        (r"\b(?:it's|it\s+is|event\s+is)\s+a\s+card\s+payment\b", "CARD_TXN"),
        (r"\b(?:it's|it\s+is|event\s+is)\s+an?\s+mfs\s+cash-?out\b", "MFS_CASHOUT"),
        (r"\b(?:it's|it\s+is|event\s+is)\s+a\s+bill\s+payment\b", "BILL_PAY"),
        (r"\b(?:it's|it\s+is|event\s+is)\s+a\s+transfer\s*$", "TRANSFER"),
    ):
        if re.search(phrase, low):
            return {"fact": "event.type", "op": "eq", "value": et}

    # 6. Standard subject + operator + value patterns
    # is_missing
    m = re.match(r"^(.+?)\s+is\s+missing\s+or\s+null$", s, flags=re.I)
    if m:
        return {"fact": _identify_fact(m.group(1)), "op": "is_missing", "value": None}

    # contains_any
    m = re.match(r"^(.+?)\s+contains\s+any\s+of\s+these,?\s*ignoring\s+case\s*:?\s*(.+)$", s, flags=re.I)
    if m:
        if "empty list" in m.group(2).lower():
            return {"fact": _identify_fact(m.group(1)), "op": "contains_any", "value": []}
        vals = [str(x) for x in _resolve_list(m.group(2), quotes)]
        return {"fact": _identify_fact(m.group(1)), "op": "contains_any", "value": vals}

    # in / not_in (including empty list)
    m = re.match(r"^(.+?)\s+is\s+(one|none)\s+of(?:\s+these)?\s*:?\s*(.+)$", s, flags=re.I)
    if m:
        op = "in" if m.group(2).lower() == "one" else "not_in"
        tail = m.group(3)
        if "empty list" in tail.lower():
            return {"fact": _identify_fact(m.group(1)), "op": op, "value": []}
        return {"fact": _identify_fact(m.group(1)), "op": op, "value": _resolve_list(tail, quotes)}

    # Numeric boundaries: gte / lte / gt / lt
    for pat, op in (
        (r"^(.+?)\s+(?:is|was)\s+at\s+least\s+(-?\d+)\b.*$", "gte"),
        (r"^(.+?)\s+(?:is|was)\s+(-?\d+)\s+(?:taka\s+|minutes?\s+(?:ago\s+)?|days?\s+(?:ago\s+)?|times?\s+)?or\s+more\b.*$", "gte"),
        (r"^(.+?)\s+(?:is|was)\s+(?:no\s+more\s+than|at\s+most)\s+(-?\d+)\b.*$", "lte"),
        (r"^(.+?)\s+(?:is|was)\s+(-?\d+)\s+(?:taka\s+|minutes?\s+(?:ago\s+)?|days?\s+(?:ago\s+)?|times?\s+)?or\s+less\b.*$", "lte"),
        (r"^(.+?)\s+(?:is|was)\s+more\s+than\s+(-?\d+)\b.*$", "gt"),
        (r"^(.+?)\s+(?:is|was)\s+less\s+than\s+(-?\d+)\b.*$", "lt"),
    ):
        m = re.match(pat, s, flags=re.I)
        if m:
            return {"fact": _identify_fact(m.group(1)), "op": op, "value": int(m.group(2))}

    # neq (greedy subject so internal "is" in "whether the payee is new" stays in subject)
    m = re.match(r"^(.+)\s+(?:is\s+not\s+equal\s+to|does\s+not\s+equal|is\s+something\s+other\s+than)\s+(.+)$", s, flags=re.I)
    if m:
        return {"fact": _identify_fact(m.group(1)), "op": "neq", "value": _resolve_scalar(m.group(2), quotes)}

    # eq: prefer explicit "equals" / "is equal to" over bare "is", using greedy subject
    for eq_pat in (r"^(.+)\s+(?:equals|is\s+equal\s+to)\s+(.+)$", r"^(.+)\s+is\s+(.+)$"):
        m = re.match(eq_pat, s, flags=re.I)
        if m:
            return {"fact": _identify_fact(m.group(1)), "op": "eq", "value": _resolve_scalar(m.group(2), quotes)}

    raise ValueError(f"fallback parser could not parse leaf: {s!r}")


def _bound_op(prefix: str | None, suffix: str | None) -> str:
    p = (prefix or "").lower().strip()
    sf = (suffix or "").lower().strip()
    if "at least" in p or "or more" in sf:
        return "gte"
    if "no more than" in p or "or less" in sf:
        return "lte"
    if "more than" in p:
        return "gt"
    if "less than" in p:
        return "lt"
    return "eq"


def compile_batch_deterministic(items: list[dict]) -> dict[str, Any]:
    """Compile [{id, text}] deterministically into {"rules": [...]} JSON shape."""
    rules_out = []
    for it in items:
        rid = it["id"]
        text = it["text"]
        qtext, quotes = _protect_quotes(text)
        cond_span = _extract_condition_span(qtext)
        when = _parse_condition(cond_span, quotes)
        # Placeholder outcome values; _apply_deterministic_overrides sets the exact outcome from text
        rules_out.append({
            "id": rid,
            "when": when,
            "then": {"decision": "APPROVE", "reason": "NONE", "freeze": False},
            "stop": False,
        })
    return {"rules": rules_out}
