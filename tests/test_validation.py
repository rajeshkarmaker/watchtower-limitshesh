"""Validation (every 400 error code), idempotency (409), and 422 compilation failure."""
from __future__ import annotations

from app import compiler
from tests.conftest import make_session_start, make_transfer, register_rule, ts_at


async def test_all_400_codes_and_400_does_not_consume_seq(client):
    # 1. MALFORMED_JSON
    r = await client.post("/decide", content=b"{not json", headers={"content-type": "application/json"})
    assert r.status_code == 400 and r.json() == {"error": "MALFORMED_JSON"}
    r = await client.post("/decide", content=b"[1, 2, 3]", headers={"content-type": "application/json"})
    assert r.status_code == 400 and r.json() == {"error": "MALFORMED_JSON"}

    # 2. Envelope MISSING_FIELD
    r = await client.post("/decide", json={"session_id": "S-V", "seq": 1, "type": "SESSION_START"})
    assert r.status_code == 400 and r.json() == {"error": "MISSING_FIELD"}

    # 3. Envelope INVALID_FIELD (bool seq, bad ts, empty session_id)
    bad_bool_seq = make_session_start(sid="S-V")
    bad_bool_seq["seq"] = True
    r = await client.post("/decide", json=bad_bool_seq)
    assert r.status_code == 400 and r.json() == {"error": "INVALID_FIELD"}

    bad_ts = make_session_start(sid="S-V")
    bad_ts["ts"] = "2026-12-10T22:00:00Z"  # wrong timezone offset
    r = await client.post("/decide", json=bad_ts)
    assert r.status_code == 400 and r.json() == {"error": "INVALID_FIELD"}

    # 4. UNKNOWN_TYPE
    bad_type = make_session_start(sid="S-V")
    bad_type["type"] = "WIRE_TRANSFER"
    r = await client.post("/decide", json=bad_type)
    assert r.status_code == 400 and r.json() == {"error": "UNKNOWN_TYPE"}

    # 5. UNKNOWN_SESSION
    r = await client.post("/decide", json=make_transfer(sid="NO-SUCH", seq=2))
    assert r.status_code == 400 and r.json() == {"error": "UNKNOWN_SESSION"}

    # SESSION_START with seq != 1 -> INVALID_FIELD
    ss2 = make_session_start(sid="S-V")
    ss2["seq"] = 2
    r = await client.post("/decide", json=ss2)
    assert r.status_code == 400 and r.json() == {"error": "INVALID_FIELD"}

    # SESSION_START missing config -> MISSING_FIELD
    ss_nocfg = make_session_start(sid="S-V")
    del ss_nocfg["config"]
    r = await client.post("/decide", json=ss_nocfg)
    assert r.status_code == 400 and r.json() == {"error": "MISSING_FIELD"}

    # Start valid session S-V
    r = await client.post("/decide", json=make_session_start(sid="S-V"))
    assert r.status_code == 200

    # 6. Type-specific MISSING_FIELD: counterparty.first_seen KEY missing on TRANSFER
    tr_nofs = make_transfer(sid="S-V", seq=2)
    del tr_nofs["counterparty"]["first_seen"]
    r = await client.post("/decide", json=tr_nofs)
    assert r.status_code == 400 and r.json() == {"error": "MISSING_FIELD"}

    # 7. Type-specific INVALID_FIELD: bool amount, non-positive amount, unknown rail
    tr_bool = make_transfer(sid="S-V", seq=2, amount=True)  # type: ignore[arg-type]
    r = await client.post("/decide", json=tr_bool)
    assert r.status_code == 400 and r.json() == {"error": "INVALID_FIELD"}

    tr_zero = make_transfer(sid="S-V", seq=2, amount=0)
    r = await client.post("/decide", json=tr_zero)
    assert r.status_code == 400 and r.json() == {"error": "INVALID_FIELD"}

    tr_rail = make_transfer(sid="S-V", seq=2, rail="SWIFT")
    r = await client.post("/decide", json=tr_rail)
    assert r.status_code == 400 and r.json() == {"error": "INVALID_FIELD"}

    # 8. UNKNOWN_ACCOUNT (sender and INTERNAL counterparty)
    tr_unk_sender = make_transfer(sid="S-V", seq=2, account_id="A-999")
    r = await client.post("/decide", json=tr_unk_sender)
    assert r.status_code == 400 and r.json() == {"error": "UNKNOWN_ACCOUNT"}

    tr_unk_int = make_transfer(sid="S-V", seq=2, rail="INTERNAL", cp_account="A-999")
    r = await client.post("/decide", json=tr_unk_int)
    assert r.status_code == 400 and r.json() == {"error": "UNKNOWN_ACCOUNT"}

    # NOW send a VALID event with seq=2 -> MUST succeed (none of the 400s consumed seq=2!)
    r = await client.post("/decide", json=make_transfer(sid="S-V", seq=2, amount=1000))
    assert r.status_code == 200
    assert r.json()["decision"] == "APPROVE"
    assert r.json()["balance_after"] == 99000


async def test_idempotency_after_rules_update_and_payload_mismatch(client):
    rule_decline = register_rule(
        "R-DEC", {"fact": "event.amount", "op": "gte", "value": 100},
        decision="DECLINE", reason="ACCOUNT_TAKEOVER", priority=10,
    )
    await client.post("/decide", json=make_session_start(sid="S-IDEM"))

    ev2 = make_transfer(sid="S-IDEM", seq=2, ts=ts_at(2), amount=500, memo="ok")
    r2 = await client.post("/decide", json=ev2)
    assert r2.status_code == 200 and r2.json()["decision"] == "APPROVE"

    # Update rules so >= 100 would now DECLINE
    ru = {
        "session_id": "S-IDEM", "seq": 3, "type": "RULES_UPDATE",
        "ts": ts_at(3), "received_at": ts_at(3),
        "rules": {"version": "R-2", "default": {"decision": "APPROVE", "reason": "NONE"}, "rules": [rule_decline]},
    }
    assert (await client.post("/decide", json=ru)).status_code == 200

    # Duplicate seq 2 MUST return original APPROVE even though rules changed since!
    ev2_dup = dict(ev2)
    r2_dup = await client.post("/decide", json=ev2_dup)
    assert r2_dup.status_code == 200
    assert r2_dup.json() == r2.json()

    # Any altered field (including received_at or amount) -> 409 PAYLOAD_MISMATCH
    r2_ts_mod = await client.post("/decide", json=dict(ev2, received_at=ts_at(10)))
    assert r2_ts_mod.status_code == 409 and r2_ts_mod.json() == {"error": "PAYLOAD_MISMATCH"}

    # Modified seq 2 -> 409 PAYLOAD_MISMATCH
    ev2_mod = dict(ev2, amount=501)
    r2_mod = await client.post("/decide", json=ev2_mod)
    assert r2_mod.status_code == 409 and r2_mod.json() == {"error": "PAYLOAD_MISMATCH"}

    # Distinguish 1 vs true in extra field for PAYLOAD_MISMATCH
    ev4 = make_transfer(sid="S-IDEM", seq=4, ts=ts_at(4), amount=500)
    ev4["flag"] = 1
    assert (await client.post("/decide", json=ev4)).status_code == 200
    ev4_bool = dict(ev4, flag=True)
    r4_mis = await client.post("/decide", json=ev4_bool)
    assert r4_mis.status_code == 409 and r4_mis.json() == {"error": "PAYLOAD_MISMATCH"}


async def test_422_compilation_failed_consumes_seq(client, monkeypatch):
    async def fail_compile(_rs):
        raise compiler.CompilationError("boom")

    monkeypatch.setattr(compiler, "compile_ruleset", fail_compile)

    # Failed SESSION_START -> 422, takes seq 1, session exists with default
    ss = make_session_start(
        sid="S-422",
        default={"decision": "HOLD", "reason": "MULE_ACTIVITY"},
        rules=[{"id": "R-1", "priority": 10, "enabled": True, "text": "broken rule"}],
    )
    r1 = await client.post("/decide", json=ss)
    assert r1.status_code == 422 and r1.json() == {"error": "COMPILATION_FAILED"}

    # Duplicate of failed SESSION_START returns the same 422
    r1_dup = await client.post("/decide", json=ss)
    assert r1_dup.status_code == 422 and r1_dup.json() == {"error": "COMPILATION_FAILED"}

    # Subsequent transfer uses the session's default (HOLD / MULE_ACTIVITY)
    r2 = await client.post("/decide", json=make_transfer(sid="S-422", seq=2, ts=ts_at(2), amount=1000))
    assert r2.status_code == 200
    assert r2.json()["decision"] == "HOLD"
    assert r2.json()["reason_codes"] == ["MULE_ACTIVITY"]
    assert r2.json()["matched_rules"] == []

    # Failed RULES_UPDATE -> 422, takes seq 3, keeps previous ruleset
    ru = {
        "session_id": "S-422", "seq": 3, "type": "RULES_UPDATE",
        "ts": ts_at(3), "received_at": ts_at(3),
        "rules": {
            "version": "R-2",
            "default": {"decision": "DECLINE", "reason": "CARD_TESTING"},
            "rules": [{"id": "R-2", "priority": 10, "enabled": True, "text": "still broken"}],
        },
    }
    r3 = await client.post("/decide", json=ru)
    assert r3.status_code == 422 and r3.json() == {"error": "COMPILATION_FAILED"}
    assert (await client.post("/decide", json=ru)).status_code == 422

    # seq 4 STILL uses the previous ruleset's default (HOLD / MULE_ACTIVITY)
    r4 = await client.post("/decide", json=make_transfer(sid="S-422", seq=4, ts=ts_at(4), amount=1000))
    assert r4.status_code == 200
    assert r4.json()["decision"] == "HOLD"
    assert r4.json()["reason_codes"] == ["MULE_ACTIVITY"]
