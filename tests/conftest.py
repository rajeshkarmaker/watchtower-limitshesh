"""Shared fixtures and event builders for WatchTower LimitShesh tests."""
from __future__ import annotations

import json
import os
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest

from app import compiler
from app.main import app
from app.session import SESSIONS

ROOT = Path(__file__).resolve().parent.parent
NIGHT_0_PATH = ROOT / "Night_Watch_Night_0.json"

# Exact compiled ASTs from Night_Watch_Rule_Language.pdf §1.7 (Night 0, P-03)
NIGHT_0_R_ATO_02_AST = {
    "when": {
        "all": [
            {"fact": "f.mins_since_sim_swap", "op": "lte", "value": 60},
            {"fact": "counterparty.is_new", "op": "eq", "value": True},
            {
                "any": [
                    {"fact": "event.amount", "op": "gte", "value": 50000},
                    {"fact": "f.out_count_10m", "op": "gte", "value": 1},
                ]
            },
        ]
    },
    "then": {"decision": "DECLINE", "reason": "ACCOUNT_TAKEOVER", "freeze": True},
    "stop": True,
}

NIGHT_0_R_ATO_03_AST = {
    "when": {
        "all": [
            {"fact": "f.failed_logins_45m", "op": "gte", "value": 2},
            {"fact": "f.mins_since_sim_swap", "op": "lte", "value": 60},
        ]
    },
    "then": {"decision": "HOLD", "reason": "ACCOUNT_TAKEOVER", "freeze": False},
    "stop": False,
}


def load_dotenv_file(path: Path = ROOT / ".env") -> None:
    if not path.exists():
        return
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        k, v = k.strip(), v.strip().strip('"').strip("'")
        if k and k not in os.environ:
            os.environ[k] = v


def seed_night_0_cache() -> None:
    data = json.loads(NIGHT_0_PATH.read_text(encoding="utf-8"))
    for d in data["deliveries"]:
        ev = d["event"]
        if ev["type"] == "SESSION_START":
            for r in ev["config"]["rules"]["rules"]:
                if r["id"] == "R-ATO-02":
                    compiler.seed_cache(r["text"], NIGHT_0_R_ATO_02_AST)
        elif ev["type"] == "RULES_UPDATE":
            for r in ev["rules"]["rules"]:
                if r["id"] == "R-ATO-02":
                    compiler.seed_cache(r["text"], NIGHT_0_R_ATO_02_AST)
                elif r["id"] == "R-ATO-03":
                    compiler.seed_cache(r["text"], NIGHT_0_R_ATO_03_AST)


@pytest.fixture(autouse=True)
async def reset_state():
    """Ensure every test starts with clean sessions and cancels background sequencer tasks."""
    SESSIONS.clear()
    if os.environ.get("LIVE_GROQ") != "1" and os.environ.get("LIVE_GEMINI") != "1":
        seed_night_0_cache()
    yield
    for s in list(SESSIONS.values()):
        if s.task is not None and not s.task.done():
            s.task.cancel()
    SESSIONS.clear()


@pytest.fixture
async def client():
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://t") as ac:
        yield ac


# ---------------------------------------------------------------------------
# Event factory helpers
# ---------------------------------------------------------------------------
BASE_DT = datetime.fromisoformat("2026-12-10T22:00:00+06:00")


def ts_at(minutes: int = 0, seconds: int = 0) -> str:
    dt = BASE_DT + timedelta(minutes=minutes, seconds=seconds)
    return dt.isoformat(timespec="seconds")


def make_customer(
    cid: str = "C-1",
    segment: str = "SALARIED",
    age_band: str = "26-35",
    account_age_days: int = 365,
    last_active_days: int = 1,
    avg_monthly_out: int = 30000,
    home_geo: str = "Dhaka",
) -> dict:
    return {
        "id": cid,
        "segment": segment,
        "age_band": age_band,
        "account_age_days": account_age_days,
        "last_active_days": last_active_days,
        "avg_monthly_out": avg_monthly_out,
        "home_geo": home_geo,
    }


def make_session_start(
    sid: str = "S-1",
    accounts: list[dict] | None = None,
    rules: list[dict] | None = None,
    default: dict | None = None,
    hold_capacity_per_hour: int = 5,
    gap_timeout_ms: int = 200,
    ts: str | None = None,
) -> dict:
    t = ts or ts_at(0)
    return {
        "session_id": sid,
        "seq": 1,
        "type": "SESSION_START",
        "ts": t,
        "received_at": t,
        "config": {
            "night_start": ts_at(0),
            "night_end": ts_at(360),
            "hold_capacity_per_hour": hold_capacity_per_hour,
            "gap_timeout_ms": gap_timeout_ms,
            "accounts": accounts or [{"account_id": "A-1", "customer_id": "C-1", "balance": 100000}],
            "rules": {
                "version": "R-1",
                "default": default or {"decision": "APPROVE", "reason": "NONE"},
                "rules": rules or [],
            },
        },
    }


def make_transfer(
    sid: str = "S-1",
    seq: int = 2,
    ts: str | None = None,
    account_id: str = "A-1",
    amount: int = 1000,
    rail: str = "NPSB",
    device_id: str = "D-1",
    geo: str = "Dhaka",
    cp_account: str = "X-1",
    cp_bank: str = "Other Bank",
    cp_name: str = "Payee",
    first_seen: str | None = None,
    memo: Any = "rent",
    customer: dict | None = None,
    omit_memo: bool = False,
) -> dict:
    t = ts or ts_at(seq)
    ev: dict[str, Any] = {
        "session_id": sid,
        "seq": seq,
        "type": "TRANSFER",
        "ts": t,
        "received_at": t,
        "customer": customer or make_customer(),
        "account_id": account_id,
        "amount": amount,
        "rail": rail,
        "device_id": device_id,
        "geo": geo,
        "counterparty": {
            "account_id": cp_account,
            "bank": cp_bank,
            "name": cp_name,
            "first_seen": first_seen,
        },
    }
    if not omit_memo:
        ev["memo"] = memo
    return ev


def make_login(
    sid: str = "S-1",
    seq: int = 2,
    ts: str | None = None,
    device_id: str = "D-1",
    geo: str = "Dhaka",
    success: bool = False,
    customer: dict | None = None,
) -> dict:
    t = ts or ts_at(seq)
    return {
        "session_id": sid,
        "seq": seq,
        "type": "LOGIN",
        "ts": t,
        "received_at": t,
        "customer": customer or make_customer(),
        "device_id": device_id,
        "geo": geo,
        "success": success,
    }


def make_card(
    sid: str = "S-1",
    seq: int = 2,
    ts: str | None = None,
    account_id: str = "A-1",
    amount: int = 500,
    card_id: str = "CARD-1",
    merchant_id: str = "M-1",
    category: str = "GROCERY",
    country: str = "BD",
    entry_mode: str = "ONLINE",
    customer: dict | None = None,
) -> dict:
    t = ts or ts_at(seq)
    return {
        "session_id": sid,
        "seq": seq,
        "type": "CARD_TXN",
        "ts": t,
        "received_at": t,
        "customer": customer or make_customer(),
        "account_id": account_id,
        "amount": amount,
        "card_id": card_id,
        "merchant": {"id": merchant_id, "category": category, "country": country},
        "entry_mode": entry_mode,
    }


def make_cashout(
    sid: str = "S-1",
    seq: int = 2,
    ts: str | None = None,
    account_id: str = "A-1",
    amount: int = 2000,
    agent_id: str = "AG-1",
    geo: str = "Dhaka",
    memo: Any = None,
    customer: dict | None = None,
) -> dict:
    t = ts or ts_at(seq)
    ev: dict[str, Any] = {
        "session_id": sid,
        "seq": seq,
        "type": "MFS_CASHOUT",
        "ts": t,
        "received_at": t,
        "customer": customer or make_customer(),
        "account_id": account_id,
        "amount": amount,
        "agent_id": agent_id,
        "geo": geo,
    }
    if memo is not None:
        ev["memo"] = memo
    return ev


def make_bill(
    sid: str = "S-1",
    seq: int = 2,
    ts: str | None = None,
    account_id: str = "A-1",
    amount: int = 1200,
    biller_category: str = "ELECTRICITY",
    customer: dict | None = None,
) -> dict:
    t = ts or ts_at(seq)
    return {
        "session_id": sid,
        "seq": seq,
        "type": "BILL_PAY",
        "ts": t,
        "received_at": t,
        "customer": customer or make_customer(),
        "account_id": account_id,
        "amount": amount,
        "biller_category": biller_category,
    }


def register_rule(
    rule_id: str,
    when: dict,
    decision: str = "DECLINE",
    reason: str = "ACCOUNT_TAKEOVER",
    freeze: bool = False,
    stop: bool = False,
    priority: int = 10,
    enabled: bool = True,
    text: str | None = None,
) -> dict:
    """Seed compiler cache for a synthetic rule and return its JSON wire dict."""
    t = text or f"synthetic rule {rule_id} {json.dumps(when, sort_keys=True)} {decision} {reason} {freeze} {stop}"
    compiler.seed_cache(
        t,
        {
            "when": when,
            "then": {"decision": decision, "reason": reason, "freeze": freeze},
            "stop": stop,
        },
    )
    return {"id": rule_id, "priority": priority, "enabled": enabled, "text": t}
