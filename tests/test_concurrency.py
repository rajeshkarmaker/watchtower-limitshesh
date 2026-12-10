"""Concurrency (rush hour) and cross-session isolation tests."""
from __future__ import annotations

import asyncio
import random

from tests.conftest import make_session_start, make_transfer, register_rule, ts_at


async def test_rush_hour_30_concurrent_withdrawals(client):
    """30 concurrent withdrawals on one account with funds for exactly 20."""
    await client.post(
        "/decide",
        json=make_session_start(
            sid="S-RUSH",
            accounts=[{"account_id": "A-1", "customer_id": "C-1", "balance": 20000}],
            gap_timeout_ms=500,
        ),
    )
    seqs = list(range(2, 32))  # 30 events: seq 2..31
    rng = random.Random(42)
    shuffled = seqs[:]
    rng.shuffle(shuffled)

    async def _send(seq: int):
        ev = make_transfer(sid="S-RUSH", seq=seq, ts=ts_at(seq), amount=1000)
        resp = await client.post("/decide", json=ev)
        return seq, resp

    results = dict(await asyncio.gather(*(_send(s) for s in shuffled)))
    for seq in seqs:
        resp = results[seq]
        assert resp.status_code == 200
        body = resp.json()
        if seq <= 21:
            assert body["decision"] == "APPROVE", f"seq={seq}: {body}"
            assert body["balance_after"] == 20000 - (seq - 1) * 1000
        else:
            assert body["decision"] == "DECLINE", f"seq={seq}: {body}"
            assert body["reason_codes"] == ["INSUFFICIENT_FUNDS"]
            assert body["balance_after"] == 0


async def test_5_concurrent_sessions_isolated(client):
    """5 sessions share identical account_id / customer_id with zero cross-talk."""
    rule_freeze = register_rule(
        "R-FRZ",
        {"fact": "event.amount", "op": "gte", "value": 50000},
        decision="DECLINE",
        reason="ACCOUNT_TAKEOVER",
        freeze=True,
        stop=True,
        priority=10,
    )

    async def run_session(idx: int):
        sid = f"S-ISO-{idx}"
        opening = 60000 + idx * 1000
        r1 = await client.post(
            "/decide",
            json=make_session_start(
                sid=sid,
                accounts=[{"account_id": "A-1", "customer_id": "C-1", "balance": opening}],
                rules=[rule_freeze],
            ),
        )
        assert r1.status_code == 200

        # Only even sessions freeze their A-1 account; odd sessions spend 1000
        if idx % 2 == 0:
            r2 = await client.post("/decide", json=make_transfer(sid=sid, seq=2, ts=ts_at(2), amount=50000))
            assert r2.json()["decision"] == "DECLINE"
            assert r2.json()["actions"] == [{"type": "FREEZE", "account_id": "A-1"}]
            r3 = await client.post("/decide", json=make_transfer(sid=sid, seq=3, ts=ts_at(3), amount=100))
            assert r3.json()["decision"] == "DECLINE"
            assert r3.json()["reason_codes"] == ["ACCOUNT_FROZEN"]
            assert r3.json()["balance_after"] == opening
        else:
            r2 = await client.post("/decide", json=make_transfer(sid=sid, seq=2, ts=ts_at(2), amount=1000))
            assert r2.json()["decision"] == "APPROVE"
            assert r2.json()["balance_after"] == opening - 1000
            r3 = await client.post("/decide", json=make_transfer(sid=sid, seq=3, ts=ts_at(3), amount=2000))
            assert r3.json()["decision"] == "APPROVE"
            assert r3.json()["balance_after"] == opening - 3000

    await asyncio.gather(*(run_session(i) for i in range(5)))
