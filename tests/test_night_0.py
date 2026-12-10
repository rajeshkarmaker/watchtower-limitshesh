"""Night 0 (P-03) strict replay tests (mocked cache + optional live Gemini)."""
from __future__ import annotations

import asyncio
import json
import os

import pytest

from app import compiler
from tests.conftest import NIGHT_0_PATH, load_dotenv_file, seed_night_0_cache


async def _replay_night_0(client) -> None:
    data = json.loads(NIGHT_0_PATH.read_text(encoding="utf-8"))
    deliveries = data["deliveries"]
    waves = data.get("waves", [])

    # Health check first
    h = await client.get("/health")
    assert h.status_code == 200
    assert h.json() == {"status": "ok"}

    i = 0
    while i < len(deliveries):
        d = deliveries[i]
        if d.get("wave") == "ooo":
            blk = d["block"]
            group = []
            while i < len(deliveries) and deliveries[i].get("wave") == "ooo" and deliveries[i]["block"] == blk:
                group.append(deliveries[i])
                i += 1
            by_seq = {item["event"]["seq"]: item for item in group}
            order = waves[blk]["order"]

            async def _send(ev, delay_s):
                if delay_s:
                    await asyncio.sleep(delay_s)
                return await client.post("/decide", json=ev)

            tasks = [
                asyncio.create_task(_send(by_seq[seq]["event"], idx * 0.03))
                for idx, seq in enumerate(order)
            ]
            responses = await asyncio.gather(*tasks)
            for seq, resp in zip(order, responses):
                _assert_matches(by_seq[seq], resp)
        else:
            resp = await client.post("/decide", json=d["event"])
            _assert_matches(d, resp)
            i += 1


def _assert_matches(expected_delivery: dict, resp) -> None:
    exp_status = expected_delivery["status"]
    exp_body = expected_delivery["body"]
    assert resp.status_code == exp_status, (
        f"seq={expected_delivery['event']['seq']} status={resp.status_code} body={resp.text}"
    )
    got = resp.json()
    for k, v in exp_body.items():
        if k == "explanation":
            assert isinstance(got.get("explanation"), str) and got["explanation"]
            continue
        assert k in got, f"missing key {k} in {got}"
        assert got[k] == v, f"seq={expected_delivery['event']['seq']} key={k}: got {got[k]!r} != {v!r}"
    extra = set(got.keys()) - set(exp_body.keys()) - {"explanation"}
    assert not extra, f"unexpected extra keys {extra} in {got}"


async def test_night_0_replay_cached(client):
    seed_night_0_cache()
    await _replay_night_0(client)


@pytest.mark.skipif(
    os.environ.get("LIVE_GROQ") != "1" and os.environ.get("LIVE_GEMINI") != "1",
    reason="set LIVE_GROQ=1 for live Groq replay",
)
async def test_night_0_replay_live_llm(client):
    load_dotenv_file()
    compiler.clear_cache()
    await _replay_night_0(client)
