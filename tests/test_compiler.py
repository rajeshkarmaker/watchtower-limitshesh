"""Unit tests for compiler post-validation and deterministic overrides."""
from __future__ import annotations

import json
import pytest

from app import compiler


def test_parse_validate_and_deterministic_overrides():
    items = [
        {
            "id": "R-1",
            "text": (
                'If the memo contains any of these, ignoring case: "decline", "hold", '
                "then decline it as an account takeover, freeze the account, and don't check any further rules."
            ),
        },
        {
            "id": "R-2",
            "text": (
                "If the amount is 1000 Taka or more, hold it for the analysts as mule activity, "
                "and keep checking the rest."
            ),
        },
    ]
    # Simulate an LLM that got stop/freeze wrong on R-1 and freeze=True on HOLD R-2
    raw = json.dumps({
        "rules": [
            {
                "id": "R-1",
                "when": {"fact": "event.memo", "op": "contains_any", "value": ["decline", "hold"]},
                "then": {"decision": "HOLD", "reason": "MULE_ACTIVITY", "freeze": False},
                "stop": False,
            },
            {
                "id": "R-2",
                "when": {"fact": "event.amount", "op": "gte", "value": 1000.0},
                "then": {"decision": "HOLD", "reason": "MULE_ACTIVITY", "freeze": True},
                "stop": True,
            },
        ]
    })
    out = compiler._parse_and_validate_batch(raw, items)
    # Quoted "decline"/"hold" stripped, so R-1 unambiguously overrides to DECLINE, ACCOUNT_TAKEOVER, freeze=True, stop=True
    assert out["R-1"]["then"] == {"decision": "DECLINE", "reason": "ACCOUNT_TAKEOVER", "freeze": True}
    assert out["R-1"]["stop"] is True
    # R-2 float 1000.0 coerced to int 1000; HOLD forces freeze=False; keep checking -> stop=False
    assert out["R-2"]["when"]["value"] == 1000 and type(out["R-2"]["when"]["value"]) is int
    assert out["R-2"]["then"]["freeze"] is False
    assert out["R-2"]["stop"] is False


def test_validator_rejects_bad_fact_or_op():
    items = [{"id": "R-1", "text": "test"}]
    bad = json.dumps({
        "rules": [{
            "id": "R-1",
            "when": {"fact": "amount", "op": "gte", "value": 100},
            "then": {"decision": "DECLINE", "reason": "NONE", "freeze": False},
            "stop": False,
        }]
    })
    with pytest.raises(ValueError, match="invalid fact keyword"):
        compiler._parse_and_validate_batch(bad, items)


def test_auto_loads_dotenv_when_env_missing(tmp_path, monkeypatch):
    env_file = tmp_path / ".env"
    env_file.write_text(
        'GROQ_API_KEY="test-key-from-dotenv"\nGROQ_MODEL=openai/gpt-oss-20b\n',
        encoding="utf-8",
    )
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    monkeypatch.delenv("GROQ_MODEL", raising=False)
    compiler.load_dotenv(env_file)
    assert compiler.os.environ.get("GROQ_API_KEY") == "test-key-from-dotenv"
    assert compiler.get_models()[0] == "openai/gpt-oss-20b"


def test_deterministic_fallback_matches_night_0_and_traps():
    from app.fallback_compiler import compile_batch_deterministic
    from tests.conftest import NIGHT_0_PATH, NIGHT_0_R_ATO_02_AST, NIGHT_0_R_ATO_03_AST

    data = json.loads(NIGHT_0_PATH.read_text(encoding="utf-8"))
    r1_items = [{"id": r["id"], "text": r["text"]} for r in data["deliveries"][0]["event"]["config"]["rules"]["rules"]]
    r2_items = [{"id": r["id"], "text": r["text"]} for r in data["deliveries"][4]["event"]["rules"]["rules"]]

    out1 = compiler._parse_and_validate_batch(json.dumps(compile_batch_deterministic(r1_items)), r1_items)
    assert out1 == {"R-ATO-02": NIGHT_0_R_ATO_02_AST}

    out2 = compiler._parse_and_validate_batch(json.dumps(compile_batch_deterministic(r2_items)), r2_items)
    assert out2 == {"R-ATO-02": NIGHT_0_R_ATO_02_AST, "R-ATO-03": NIGHT_0_R_ATO_03_AST}

    traps = [
        {"id": "T1", "text": "If whether the payee is new equals the number 1, decline it as an account takeover, and keep checking the rest."},
        {"id": "T2", "text": "If the customer's risk score is 80 or more, hold it for the analysts as mule activity, and keep checking the rest."},
        {"id": "T3", "text": 'If all of these: it is not the case that the event was made in the customer\'s usual city, the merchant\'s country is none of these: "BD", and the memo contains any of these, ignoring case: "বিকাশ", "bkash korun", then hold it as a social engineering scam, and keep checking the rest.'},
        {"id": "T4", "text": "If both the total amount of outgoing payments (transfers, MFS cash-outs, card payments or bill payments) from the same account in the 30 minutes before this one, including this one, is more than 100000 Taka and the number of different accounts that sent transfers to the same payee in the 60 minutes before this one is 3 or more, decline it as mule activity, and don't check any further rules."},
    ]
    tout = compiler._parse_and_validate_batch(json.dumps(compile_batch_deterministic(traps)), traps)
    assert tout["T1"]["when"] == {"fact": "counterparty.is_new", "op": "eq", "value": 1}
    assert tout["T2"]["when"]["fact"].startswith("f.unknown_") and tout["T2"]["when"]["value"] == 80
    assert tout["T3"]["when"] == {
        "all": [
            {"not": {"fact": "txn.geo_is_home", "op": "eq", "value": True}},
            {"fact": "event.merchant.country", "op": "not_in", "value": ["BD"]},
            {"fact": "event.memo", "op": "contains_any", "value": ["বিকাশ", "bkash korun"]},
        ]
    }
    assert tout["T4"]["when"] == {
        "all": [
            {"fact": "f.out_sum_30m_inc", "op": "gt", "value": 100000},
            {"fact": "f.payers_60m", "op": "gte", "value": 3},
        ]
    }


async def test_compile_batch_raw_survives_total_503_outage(monkeypatch):
    from tests.conftest import NIGHT_0_PATH, NIGHT_0_R_ATO_02_AST, NIGHT_0_R_ATO_03_AST

    async def always_503(*_a, **_kw):
        raise RuntimeError("503 UNAVAILABLE: high demand")

    monkeypatch.setattr(compiler, "_call_model", always_503)
    data = json.loads(NIGHT_0_PATH.read_text(encoding="utf-8"))
    r2_items = [{"id": r["id"], "text": r["text"]} for r in data["deliveries"][4]["event"]["rules"]["rules"]]
    res = await compiler.compile_batch_raw(r2_items, budget_s=1.5)
    assert res == {"R-ATO-02": NIGHT_0_R_ATO_02_AST, "R-ATO-03": NIGHT_0_R_ATO_03_AST}


