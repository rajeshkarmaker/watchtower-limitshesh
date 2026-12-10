"""Rule engine semantics: priority, tie-break, stop, precedence, operators, Unicode."""
from __future__ import annotations

import unicodedata

from app.engine import eval_cond, eval_leaf
from tests.conftest import make_session_start, make_transfer, register_rule


def test_operator_strict_types_and_missing():
    # Missing fact: only is_missing is True; neq and not_in MUST be False
    assert eval_leaf(None, "is_missing", None) is True
    assert eval_leaf(None, "is_missing", "ignored") is True
    for op, val in [
        ("eq", 1), ("neq", 1), ("gt", 0), ("gte", 0), ("lt", 10), ("lte", 10),
        ("in", [1]), ("not_in", [1]), ("not_in", []), ("contains_any", ["a"]),
    ]:
        assert eval_leaf(None, op, val) is False, f"None {op} {val} should be False"

    # Surrounding not turns False into True
    assert eval_cond({"not": {"fact": "f.unknown", "op": "neq", "value": 1}}, lambda _: None) is True

    # bool != int
    assert eval_leaf(True, "eq", 1) is False
    assert eval_leaf(True, "neq", 1) is False
    assert eval_leaf(True, "gt", 0) is False
    assert eval_leaf(True, "in", [1, "true"]) is False
    assert eval_leaf(True, "not_in", [1, "true"]) is True
    assert eval_leaf(True, "eq", True) is True

    # Exact string comparison (case-sensitive, no trimming)
    assert eval_leaf("Dhaka", "eq", "dhaka") is False
    assert eval_leaf("Dhaka", "eq", "Dhaka ") is False
    assert eval_leaf("Dhaka", "neq", "dhaka") is True

    # >32-bit integers
    big = 10**18
    assert eval_leaf(big + 1, "gt", big) is True

    # Empty lists & groups
    assert eval_leaf("BD", "in", []) is False
    assert eval_leaf("BD", "not_in", []) is True
    assert eval_leaf("hello", "contains_any", []) is False
    assert eval_leaf("hello", "contains_any", [""]) is True
    assert eval_leaf("", "contains_any", [""]) is True
    assert eval_leaf(123, "contains_any", ["1"]) is False
    assert eval_cond({"all": []}, lambda _: None) is True
    assert eval_cond({"any": []}, lambda _: None) is False


def test_contains_any_unicode_nfc_and_bangla():
    # Decomposed vs precomposed Unicode (e + combining acute vs é)
    hay_nfd = unicodedata.normalize("NFD", "Café বিকাশ Urgent")
    needle_nfc = unicodedata.normalize("NFC", "café")
    assert eval_leaf(hay_nfd, "contains_any", [needle_nfc]) is True
    assert eval_leaf(hay_nfd, "contains_any", ["বিকাশ"]) is True
    assert eval_leaf(hay_nfd, "contains_any", ["URGENT"]) is True
    assert eval_leaf(hay_nfd, "contains_any", ["nagad"]) is False


async def test_priority_tiebreak_stop_precedence_and_reasons(client):
    # Priority 10 ties: "R-A" evaluated before "R-B" (Unicode code-point order)
    # R-A: HOLD, MULE_ACTIVITY, stop=False
    # R-B: DECLINE, ACCOUNT_TAKEOVER, stop=False
    # R-C (prio 20): HOLD, MULE_ACTIVITY (dup reason), stop=True
    # R-D (prio 30): DECLINE, CARD_TESTING, freeze=True (MUST NOT run due to R-C stop=True,
    #                but its fact f.out_count_10m MUST STILL appear in response facts!)
    # R-DIS (disabled): reads f.bills_20m (MUST NOT appear in facts!)
    rules = [
        register_rule("R-B", {"all": []}, decision="DECLINE", reason="ACCOUNT_TAKEOVER", stop=False, priority=10),
        register_rule("R-A", {"all": []}, decision="HOLD", reason="MULE_ACTIVITY", stop=False, priority=10),
        register_rule("R-C", {"all": []}, decision="HOLD", reason="MULE_ACTIVITY", stop=True, priority=20),
        register_rule(
            "R-D",
            {"fact": "f.out_count_10m", "op": "gte", "value": 0},
            decision="DECLINE",
            reason="CARD_TESTING",
            freeze=True,
            stop=False,
            priority=30,
        ),
        register_rule(
            "R-DIS",
            {"fact": "f.bills_20m", "op": "gte", "value": 0},
            decision="DECLINE",
            reason="CARD_TESTING",
            priority=1,
            enabled=False,
        ),
    ]
    r1 = await client.post("/decide", json=make_session_start(rules=rules))
    assert r1.status_code == 200

    r2 = await client.post("/decide", json=make_transfer(seq=2, amount=1000))
    assert r2.status_code == 200
    body = r2.json()
    assert body["decision"] == "DECLINE"
    assert body["matched_rules"] == ["R-A", "R-B", "R-C"]
    # Deduped in evaluation order, NONE skipped
    assert body["reason_codes"] == ["MULE_ACTIVITY", "ACCOUNT_TAKEOVER"]
    # R-D did not match because R-C stopped -> no freeze
    assert body["actions"] == []
    # Facts include enabled rule after stop (f.out_count_10m), exclude disabled rule (f.bills_20m)
    assert body["facts"] == {"f.out_count_10m": 0}


async def test_none_reason_dedup_and_unknown_fact(client):
    rules = [
        register_rule(
            "R-NONE",
            {"all": []},
            decision="APPROVE",
            reason="NONE",
            stop=False,
            priority=10,
        ),
        register_rule(
            "R-UNK",
            {"fact": "f.unknown_risk_score", "op": "gte", "value": 50},
            decision="DECLINE",
            reason="MULE_ACTIVITY",
            stop=False,
            priority=20,
        ),
    ]
    await client.post("/decide", json=make_session_start(rules=rules))
    r2 = await client.post("/decide", json=make_transfer(seq=2, amount=500))
    body = r2.json()
    assert body["decision"] == "APPROVE"
    assert body["matched_rules"] == ["R-NONE"]
    assert body["reason_codes"] == ["NONE"]
    # Unknown fact is not in keyword table -> omitted from facts
    assert body["facts"] == {}
