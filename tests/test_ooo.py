"""Out-of-order waves, dropped events, gap timeouts, STALE_SEQ, and pending duplicates."""
from __future__ import annotations

import asyncio

from tests.conftest import make_login, make_session_start, make_transfer, register_rule, ts_at


async def test_ooo_wave_reordered_within_gap(client):
    rule = register_rule(
        "R-FAIL",
        {"fact": "f.failed_logins_30m", "op": "gte", "value": 1},
        decision="HOLD",
        reason="ACCOUNT_TAKEOVER",
        priority=10,
    )
    await client.post("/decide", json=make_session_start(sid="S-OOO", rules=[rule], gap_timeout_ms=300))

    # Send seq 3 (TRANSFER) 40ms BEFORE seq 2 (failed LOGIN)
    ev3 = make_transfer(sid="S-OOO", seq=3, ts=ts_at(10), amount=1000)
    ev2 = make_login(sid="S-OOO", seq=2, ts=ts_at(5), success=False)

    async def send_later():
        await asyncio.sleep(0.04)
        return await client.post("/decide", json=ev2)

    r3, r2 = await asyncio.gather(
        client.post("/decide", json=ev3),
        send_later(),
    )
    assert r2.status_code == 200 and r2.json()["decision"] == "ACK"
    assert r3.status_code == 200
    body3 = r3.json()
    # seq 2 MUST have executed before seq 3!
    assert body3["decision"] == "HOLD"
    assert body3["facts"] == {"f.failed_logins_30m": 1}


async def test_dropped_seq_gap_timeout_and_stale_seq(client):
    await client.post("/decide", json=make_session_start(sid="S-DROP", gap_timeout_ms=150))

    # Skip seq 2, send seq 3
    r3 = await client.post("/decide", json=make_transfer(sid="S-DROP", seq=3, ts=ts_at(3), amount=1000))
    assert r3.status_code == 200
    assert r3.json()["decision"] == "APPROVE"
    assert r3.json()["balance_after"] == 99000

    # Late arrival of dropped seq 2 -> 409 STALE_SEQ
    r2_late = await client.post("/decide", json=make_transfer(sid="S-DROP", seq=2, ts=ts_at(2), amount=500))
    assert r2_late.status_code == 409
    assert r2_late.json() == {"error": "STALE_SEQ"}


async def test_consecutive_dropped_seqs(client):
    await client.post("/decide", json=make_session_start(sid="S-DROP2", gap_timeout_ms=150))

    # Drop seqs 2, 3, 4; send seq 5
    r5 = await client.post("/decide", json=make_transfer(sid="S-DROP2", seq=5, ts=ts_at(5), amount=2000))
    assert r5.status_code == 200
    assert r5.json()["balance_after"] == 98000

    # Late copies of 2, 3, 4 all get 409 STALE_SEQ
    for dropped in (2, 3, 4):
        r = await client.post("/decide", json=make_transfer(sid="S-DROP2", seq=dropped, ts=ts_at(dropped), amount=100))
        assert r.status_code == 409
        assert r.json() == {"error": "STALE_SEQ"}


async def test_concurrent_duplicate_while_pending(client):
    await client.post("/decide", json=make_session_start(sid="S-PDUP", gap_timeout_ms=200))

    ev3 = make_transfer(sid="S-PDUP", seq=3, ts=ts_at(3), amount=4000)
    ev3_dup = dict(ev3)
    ev2 = make_login(sid="S-PDUP", seq=2, ts=ts_at(2), success=True)

    async def send_dup():
        await asyncio.sleep(0.02)
        return await client.post("/decide", json=ev3_dup)

    async def send_seq2():
        await asyncio.sleep(0.05)
        return await client.post("/decide", json=ev2)

    r3a, r3b, r2 = await asyncio.gather(
        client.post("/decide", json=ev3),
        send_dup(),
        send_seq2(),
    )
    assert r2.status_code == 200
    assert r3a.status_code == 200 and r3b.status_code == 200
    assert r3a.json() == r3b.json()
    assert r3a.json()["balance_after"] == 96000
