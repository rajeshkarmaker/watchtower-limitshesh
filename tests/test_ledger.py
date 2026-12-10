"""Ledger mechanics: money-in, freeze, holds, analyst capacity, verdicts, INTERNAL transfers."""
from __future__ import annotations

from tests.conftest import make_customer, make_session_start, make_transfer, register_rule, ts_at


async def test_hold_capacity_and_verdicts_and_internal_transfers(client):
    rule_hold = register_rule(
        "R-HOLD",
        {"fact": "event.amount", "op": "gte", "value": 5000},
        decision="HOLD",
        reason="MULE_ACTIVITY",
        priority=10,
    )
    rule_confirmed = register_rule(
        "R-CONF",
        {"fact": "counterparty.confirmed_fraud", "op": "eq", "value": True},
        decision="DECLINE",
        reason="SOCIAL_ENGINEERING_SCAM",
        freeze=False,
        stop=True,
        priority=5,
    )
    await client.post(
        "/decide",
        json=make_session_start(
            sid="S-LED",
            accounts=[
                {"account_id": "A-1", "customer_id": "C-1", "balance": 50000},
                {"account_id": "A-2", "customer_id": "C-2", "balance": 10000},
            ],
            rules=[rule_confirmed, rule_hold],
            hold_capacity_per_hour=2,
        ),
    )

    # seq 2: INTERNAL transfer 10000 A-1 -> A-2 -> HOLD (uses capacity 1/2)
    # A-1 reserved (40000), A-2 NOT credited yet (still 10000)
    r2 = await client.post(
        "/decide",
        json=make_transfer(sid="S-LED", seq=2, ts=ts_at(5), account_id="A-1", amount=10000, rail="INTERNAL", cp_account="A-2"),
    )
    assert r2.json()["decision"] == "HOLD"
    assert r2.json()["balance_after"] == 40000

    # seq 3: external transfer 6000 -> HOLD (uses capacity 2/2)
    r3 = await client.post(
        "/decide",
        json=make_transfer(sid="S-LED", seq=3, ts=ts_at(6), account_id="A-1", amount=6000, rail="NPSB", cp_account="X-1"),
    )
    assert r3.json()["decision"] == "HOLD"
    assert r3.json()["balance_after"] == 34000

    # seq 4: ANALYST_VERDICT FRAUD on seq 3 -> releases 6000 back to A-1 (40000), capacity NOT returned!
    r4 = await client.post(
        "/decide",
        json={
            "session_id": "S-LED", "seq": 4, "type": "ANALYST_VERDICT",
            "ts": ts_at(7), "received_at": ts_at(7), "ref_seq": 3, "verdict": "FRAUD",
        },
    )
    assert r4.json()["decision"] == "ACK"

    # seq 5: same hour (22:xx), amount 5000 -> rules say HOLD, capacity used up -> APPROVE with HOLD_CAPACITY_EXCEEDED
    # matched_rules MUST remain ["R-HOLD"]!
    r5 = await client.post(
        "/decide",
        json=make_transfer(sid="S-LED", seq=5, ts=ts_at(8), account_id="A-1", amount=5000, rail="NPSB", cp_account="X-2"),
    )
    b5 = r5.json()
    assert b5["decision"] == "APPROVE"
    assert b5["reason_codes"] == ["HOLD_CAPACITY_EXCEEDED"]
    assert b5["matched_rules"] == ["R-HOLD"]
    assert b5["balance_after"] == 35000  # 40000 - 5000

    # seq 6: ANALYST_VERDICT LEGIT on seq 2 (INTERNAL HOLD) -> A-2 credited +10000 (now 20000)
    await client.post(
        "/decide",
        json={
            "session_id": "S-LED", "seq": 6, "type": "ANALYST_VERDICT",
            "ts": ts_at(9), "received_at": ts_at(9), "ref_seq": 2, "verdict": "LEGIT",
        },
    )
    # Verify A-2 balance by doing a 1000 transfer from A-2
    r7 = await client.post(
        "/decide",
        json=make_transfer(
            sid="S-LED", seq=7, ts=ts_at(10), account_id="A-2", amount=1000,
            rail="NPSB", cp_account="X-OK", customer=make_customer("C-2"),
        ),
    )
    assert r7.json()["decision"] == "APPROVE"
    assert r7.json()["balance_after"] == 19000  # 10000 + 10000 - 1000

    # seq 8: FRAUD verdict on seq 5 (which was APPROVED!) -> no balance refund,
    #        BUT marks X-2 as confirmed_fraud!
    await client.post(
        "/decide",
        json={
            "session_id": "S-LED", "seq": 8, "type": "ANALYST_VERDICT",
            "ts": ts_at(11), "received_at": ts_at(11), "ref_seq": 5, "verdict": "FRAUD",
        },
    )
    # seq 9: transfer to X-2 sees counterparty.confirmed_fraud == True -> DECLINE, balance unchanged (35000)
    r9 = await client.post(
        "/decide",
        json=make_transfer(sid="S-LED", seq=9, ts=ts_at(12), account_id="A-1", amount=1000, rail="NPSB", cp_account="X-2"),
    )
    assert r9.json()["decision"] == "DECLINE"
    assert r9.json()["matched_rules"] == ["R-CONF"]
    assert r9.json()["facts"]["counterparty.confirmed_fraud"] is True
    assert r9.json()["balance_after"] == 35000

    # seq 10: Next hour (23:05) -> fresh hold capacity!
    r10 = await client.post(
        "/decide",
        json=make_transfer(sid="S-LED", seq=10, ts=ts_at(65), account_id="A-1", amount=5000, rail="NPSB", cp_account="X-3"),
    )
    assert r10.json()["decision"] == "HOLD"
    assert r10.json()["balance_after"] == 30000


async def test_money_in_credits_even_frozen_account_and_permanent_freeze(client):
    rule_freeze = register_rule(
        "R-FRZ",
        {"fact": "event.amount", "op": "gte", "value": 10000},
        decision="DECLINE",
        reason="ACCOUNT_TAKEOVER",
        freeze=True,
        stop=True,
        priority=10,
    )
    await client.post(
        "/decide",
        json=make_session_start(
            sid="S-FRZ",
            accounts=[{"account_id": "A-1", "customer_id": "C-1", "balance": 20000}],
            rules=[rule_freeze],
        ),
    )

    # seq 2: triggers freeze
    r2 = await client.post("/decide", json=make_transfer(sid="S-FRZ", seq=2, ts=ts_at(2), amount=10000))
    assert r2.json()["decision"] == "DECLINE"
    assert r2.json()["actions"] == [{"type": "FREEZE", "account_id": "A-1"}]
    assert r2.json()["balance_after"] == 20000

    # seq 3: SALARY_CREDIT into frozen account MUST still credit!
    r3 = await client.post(
        "/decide",
        json={
            "session_id": "S-FRZ", "seq": 3, "type": "SALARY_CREDIT",
            "ts": ts_at(3), "received_at": ts_at(3),
            "customer": make_customer(), "account_id": "A-1", "amount": 5000, "source": "ACME",
        },
    )
    b3 = r3.json()
    assert b3["decision"] == "APPROVE"
    assert b3["reason_codes"] == ["NONE"]
    assert b3["matched_rules"] == []
    assert b3["actions"] == []
    assert b3["balance_after"] == 25000
    assert "facts" not in b3

    # seq 4: subsequent money-out declined at step 2 with ACCOUNT_FROZEN (no facts, balance=25000)
    r4 = await client.post("/decide", json=make_transfer(sid="S-FRZ", seq=4, ts=ts_at(4), amount=100))
    b4 = r4.json()
    assert b4["decision"] == "DECLINE"
    assert b4["reason_codes"] == ["ACCOUNT_FROZEN"]
    assert b4["matched_rules"] == []
    assert b4["actions"] == []
    assert b4["balance_after"] == 25000
    assert "facts" not in b4
