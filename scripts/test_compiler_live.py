"""Live compiler stress test: 12 tricky, paraphrased rules (not from Night 0)."""
from __future__ import annotations

import asyncio
import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app import compiler


CASES = [
    {
        "id": "T-01-TYPE-MISMATCH",
        "text": "If whether the payee is new equals the number 1, decline it as an account takeover, and keep checking the rest.",
        "expected": {
            "when": {"fact": "counterparty.is_new", "op": "eq", "value": 1},
            "then": {"decision": "DECLINE", "reason": "ACCOUNT_TAKEOVER", "freeze": False},
            "stop": False,
        },
    },
    {
        "id": "T-02-UNK-WINDOW",
        "text": "If the number of outgoing payments (transfers, MFS cash-outs, card payments or bill payments) from the same account in the 45 minutes before this one is 3 or more, hold it for the analysts as mule activity, and keep checking the rest.",
        "expected": {
            "when_fact_prefix": "f.unknown_",
            "when_op": "gte",
            "when_value": 3,
            "then": {"decision": "HOLD", "reason": "MULE_ACTIVITY", "freeze": False},
            "stop": False,
        },
    },
    {
        "id": "T-03-UNK-METRIC",
        "text": "If the customer's risk score is 80 or more, hold it for the analysts as mule activity, and keep checking the rest.",
        "expected": {
            "when_fact_prefix": "f.unknown_",
            "when_op": "gte",
            "when_value": 80,
            "then": {"decision": "HOLD", "reason": "MULE_ACTIVITY", "freeze": False},
            "stop": False,
        },
    },
    {
        "id": "T-04-SINGLE-NOT-IN",
        "text": 'If the merchant\'s country is none of these: "BD", hold it for the analysts as card testing, and keep checking the rest.',
        "expected": {
            "when": {"fact": "event.merchant.country", "op": "not_in", "value": ["BD"]},
            "then": {"decision": "HOLD", "reason": "CARD_TESTING", "freeze": False},
            "stop": False,
        },
    },
    {
        "id": "T-05-NEQ",
        "text": 'If the transfer rail is something other than "NPSB", approve it with no fraud reason, and keep checking the rest.',
        "expected": {
            "when": {"fact": "event.rail", "op": "neq", "value": "NPSB"},
            "then": {"decision": "APPROVE", "reason": "NONE", "freeze": False},
            "stop": False,
        },
    },
    {
        "id": "T-06-BANGLA-CONTAINS",
        "text": 'If the memo contains any of these, ignoring case: "বিকাশ", "bkash korun", decline it as a social engineering scam, freeze the account, and don\'t check any further rules.',
        "expected": {
            "when": {"fact": "event.memo", "op": "contains_any", "value": ["বিকাশ", "bkash korun"]},
            "then": {"decision": "DECLINE", "reason": "SOCIAL_ENGINEERING_SCAM", "freeze": True},
            "stop": True,
        },
    },
    {
        "id": "T-07-OUT-SUM-INC",
        "text": "If the total amount of outgoing payments (transfers, MFS cash-outs, card payments or bill payments) from the same account in the 30 minutes before this one, including this one, is more than 100000 Taka, decline it as mule activity, and don't check any further rules.",
        "expected": {
            "when": {"fact": "f.out_sum_30m_inc", "op": "gt", "value": 100000},
            "then": {"decision": "DECLINE", "reason": "MULE_ACTIVITY", "freeze": False},
            "stop": True,
        },
    },
    {
        "id": "T-08-OUT-SUM-EXC",
        "text": "If the total amount of outgoing payments (transfers, MFS cash-outs, card payments or bill payments) from the same account in the 30 minutes before this one, not counting this one, is 50000 Taka or more, hold it for the analysts as mule activity, and keep checking the rest.",
        "expected": {
            "when": {"fact": "f.out_sum_30m", "op": "gte", "value": 50000},
            "then": {"decision": "HOLD", "reason": "MULE_ACTIVITY", "freeze": False},
            "stop": False,
        },
    },
    {
        "id": "T-09-SENDERS-PAIR",
        "text": "If both the number of different accounts that sent transfers to this same payee in the 60 minutes before this one, including this one, is 4 or more and the number of different accounts that sent transfers to this same payee in the 60 minutes before this one, not counting this one, is 3 or more, decline it as mule activity, and don't check any further rules.",
        "expected": {
            "when": {
                "all": [
                    {"fact": "f.senders_to_cp_60m", "op": "gte", "value": 4},
                    {"fact": "f.payers_60m", "op": "gte", "value": 3},
                ]
            },
            "then": {"decision": "DECLINE", "reason": "MULE_ACTIVITY", "freeze": False},
            "stop": True,
        },
    },
    {
        "id": "T-10-EMPTY-ALL-IN",
        "text": "If both all of an empty list of conditions are met, which is always true, and the transfer rail is one of an empty list of values, which is never true, approve it with no fraud reason, and keep checking the rest.",
        "expected": {
            "when": {
                "all": [
                    {"all": []},
                    {"fact": "event.rail", "op": "in", "value": []},
                ]
            },
            "then": {"decision": "APPROVE", "reason": "NONE", "freeze": False},
            "stop": False,
        },
    },
    {
        "id": "T-11-OUTCOME-FIRST",
        "text": "Approve it with no fraud reason when both the customer is in the salaried segment and the event was made in the customer's usual city, and don't check any further rules.",
        "expected": {
            "when": {
                "all": [
                    {"fact": "event.customer.segment", "op": "eq", "value": "SALARIED"},
                    {"fact": "txn.geo_is_home", "op": "eq", "value": True},
                ]
            },
            "then": {"decision": "APPROVE", "reason": "NONE", "freeze": False},
            "stop": True,
        },
    },
    {
        "id": "T-12-NESTED-NOT-ANY-ALL",
        "text": 'If it is not the case that either the amount is less than 5000 Taka or both the customer\'s age band is "60+" and the memo is missing or null, then hold it for the analysts as a social engineering scam, and keep checking the rest.',
        "expected": {
            "when": {
                "not": {
                    "any": [
                        {"fact": "event.amount", "op": "lt", "value": 5000},
                        {
                            "all": [
                                {"fact": "event.customer.age_band", "op": "eq", "value": "60+"},
                                {"fact": "event.memo", "op": "is_missing", "value": None},
                            ]
                        },
                    ]
                }
            },
            "then": {"decision": "HOLD", "reason": "SOCIAL_ENGINEERING_SCAM", "freeze": False},
            "stop": False,
        },
    },
]


def _check_case(case: dict, got: dict) -> tuple[bool, str]:
    exp = case["expected"]
    if got.get("then") != exp["then"]:
        return False, f"then mismatch: got {got.get('then')} != {exp['then']}"
    if got.get("stop") != exp["stop"]:
        return False, f"stop mismatch: got {got.get('stop')} != {exp['stop']}"
    if "when_fact_prefix" in exp:
        w = got.get("when", {})
        ok = (
            isinstance(w, dict)
            and isinstance(w.get("fact"), str)
            and w["fact"].startswith(exp["when_fact_prefix"])
            and w.get("op") == exp["when_op"]
            and w.get("value") == exp["when_value"]
        )
        if not ok:
            return False, f"when mismatch: got {w} (expected prefix {exp['when_fact_prefix']})"
        return True, "OK"
    if got.get("when") != exp["when"]:
        return False, f"when mismatch:\n  GOT: {json.dumps(got.get('when'), ensure_ascii=False)}\n  EXP: {json.dumps(exp['when'], ensure_ascii=False)}"
    return True, "OK"


async def main() -> int:
    compiler.load_dotenv()
    passed = 0
    t0 = time.monotonic()
    res = await compiler.compile_batch_raw(
        [{"id": c["id"], "text": c["text"]} for c in CASES],
        budget_s=5.8,
        allow_deterministic_fallback=False,
    )
    dt = time.monotonic() - t0
    print(f"Batch ({len(CASES)} rules) compiled in {dt:.2f}s")
    for c in CASES:
        got = res[c["id"]]
        ok, msg = _check_case(c, got)
        if ok and dt < 4.0:
            passed += 1
            print(f"  PASS {c['id']:24s}")
        else:
            print(f"  FAIL {c['id']:24s} -> {msg}")
    print(f"\nResult: {passed}/{len(CASES)} passed in {dt:.2f}s (limit < 4.0s)")
    return 0 if passed == len(CASES) else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
